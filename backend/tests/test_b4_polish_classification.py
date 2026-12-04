"""B4-polish: boundary-aware sector rules and real transport XML granularity."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import config, db
from backend.app.services import parameter_editor, parameter_series, profiles, sector_tree

PASS_SRC = "input/gcamdata/xml/trn_pass.xml"
FREIGHT_SRC = "input/gcamdata/xml/trn_freight.xml"

TRANSPORT_A = """<?xml version="1.0" encoding="UTF-8"?>
<scenario><world><region name="SC">
  <supplysector name="trn_pass_road">
    <tranSubsector name="Bus">
      <technology name="BusTech">
        <period year="2025"><efficiency>0.41</efficiency></period>
      </technology>
    </tranSubsector>
    <subsector name="Car">
      <technology name="CarTech">
        <period year="2025"><efficiency>0.31</efficiency></period>
      </technology>
    </subsector>
  </supplysector>
  <supplysector name="trn_freight_road">
    <tranSubsector name="Truck">
      <technology name="BusTech">
        <period year="2025"><efficiency>0.51</efficiency></period>
      </technology>
    </tranSubsector>
  </supplysector>
</region></world></scenario>
"""

TRANSPORT_B = """<?xml version="1.0" encoding="UTF-8"?>
<scenario><world><region name="CQ">
  <supplysector name="trn_pass_road">
    <tranSubsector name="Bus">
      <technology name="BusTech">
        <period year="2025"><efficiency>0.42</efficiency></period>
      </technology>
    </tranSubsector>
  </supplysector>
</region></world></scenario>
"""


def _rule(node_id: str):
    group, leaf = node_id.split("/", 1)
    for group_id, _label, children in sector_tree.TREE:
        if group_id != group:
            continue
        for leaf_id, _leaf_label, rule in children:
            if leaf_id == leaf:
                return rule
    raise KeyError(node_id)


def _matches(node_id: str, **record) -> bool:
    return bool(_rule(node_id)(record))


def test_sector_rules_respect_word_boundaries_case_and_camel_case():
    assert not _matches("heat/heat", supplysector="traded wheat")
    assert _matches("heat/heat", supplysector="heat supply")
    assert not _matches("buildings/residential", supplysector="FodderHerb_Residue")
    assert _matches("buildings/residential", supplysector="resid")
    assert not _matches(
        "industry/iron_steel",
        supplysector="industry",
        technology="Gironde_desalinated water",
    )
    assert _matches(
        "industry/iron_steel", supplysector="industry", technology="Iron_Steel"
    )
    assert not _matches(
        "electricity/storage_grid",
        supplysector="base load generation",
        subsector="AdrBlkSea",
        technology="water",
    )
    assert not _matches(
        "electricity/storage_grid",
        supplysector="base load generation",
        technology="std",
    )
    assert _matches(
        "electricity/storage_grid",
        supplysector="base load generation",
        technology="grid_storage",
    )
    assert _matches(
        "industry/nonroad", supplysector="industry", technology="NonRoad_Diesel"
    )
    assert _matches(
        "transport/passenger_bus",
        supplysector="trn_pass_road",
        subsector="Bus",
    )
    assert _matches(
        "transport/freight_truck",
        supplysector="trn_freight_road",
        subsector="Truck",
    )
    assert _matches(
        "electricity/oil",
        supplysector="intermediate load generation",
        technology="oil_steam",
    )
    # A basin or a water-technology name on its own is not an industry.
    assert _matches("industry/paper", supplysector="Gironde_desalinated water") is False
    assert _matches("industry/other_industry", supplysector="AdrBlkSea") is False


def test_trade_sectors_stay_out_of_industry_hydrogen_and_water():
    trade = {
        "supplysector": "international trade",
        "subsector": "paper",
        "technology": "fertilizer_tech",
    }
    assert _matches("industry/paper", **trade) is False
    assert _matches("industry/fertilizer", **trade) is False
    assert _matches("industry/other_industry", **trade) is False
    hydrogen = {
        "supplysector": "international_trade",
        "subsector": "hydrogen",
        "technology": "h2_tech",
    }
    assert _matches("hydrogen/hydrogen", **hydrogen) is False
    assert _matches("water/water", supplysector="international trade", technology="water") is False
    assert _matches("industry/paper", supplysector="industry", subsector="paper") is True


def test_primary_energy_and_desalinated_water_keep_their_rows():
    # GCAM resources.xml names oil resources "conventional oil" and
    # "unconventional oil"; both are primary energy, not industry.
    assert _matches(
        "primary_energy/oil", resource="conventional oil", technology="crude oil"
    )
    assert _matches(
        "primary_energy/oil", resource="unconventional oil", technology="crude oil"
    )
    assert _matches("industry/iron_steel", resource="conventional oil") is False

    # desalination.xml supply sectors are named "<basin>_desalinated water".
    desal = {"supplysector": "AdrBlkSea_desalinated water", "technology": "desal"}
    assert _matches("water/water", **desal) is True
    assert _matches("industry/iron_steel", **desal) is False
    assert _matches("electricity/storage_grid", **desal) is False


def test_oil_generation_and_off_road_machinery_are_not_dropped():
    oil = {
        "supplysector": "base load generation",
        "subsector": "refined liquids",
        "technology": "refined liquids_base_steam/CT",
    }
    assert _matches("electricity/oil", **oil) is True
    assert _matches("electricity/coal", **oil) is False

    off_road = {
        "supplysector": "agricultural energy use",
        "subsector": "mobile",
        "technology": "refined liquids",
    }
    assert _matches("industry/nonroad", **off_road) is True
    assert _matches("transport/passenger", **off_road) is False


def test_all_china_load_segments_are_electricity():
    for supplysector in (
        "base load generation",
        "intermediate generation",
        "subpeak generation",
        "peak generation",
    ):
        assert _matches(
            "electricity/coal",
            supplysector=supplysector,
            subsector="coal",
            technology="coal_pp",
        )
        assert _matches(
            "electricity/oil",
            supplysector=supplysector,
            subsector="refined liquids",
            technology="oil_steam",
        )

    # Water transmission for electricity is water infrastructure, not a power
    # or grid sector, even though its name contains "elec".
    water_td = {
        "supplysector": "water_td_elec_C",
        "subsector": "basin",
        "technology": "water_td_elec",
    }
    assert _matches("electricity/storage_grid", **water_td) is False
    assert _matches("water/water", **water_td) is True


def test_agriculture_crops_residues_and_woodpulp_keep_their_rows():
    # ag_trade.xml / ag_an_demand_input.xml / an_input.xml carry these crop,
    # livestock and residue sectors; the boundary-aware match must not drop
    # the compound names that the old substring match used to catch.
    for record in (
        {"supplysector": "regional wheat"},
        {"supplysector": "traded wheat"},
        {"supplysector": "regional fibercrop"},
        {"supplysector": "regional misccrop"},
        {"supplysector": "regional oilcrop"},
        {"supplysector": "regional sugarcrop"},
        {"supplysector": "Beef"},
        {"supplysector": "Dairy"},
        {"supplysector": "Pork"},
        {"supplysector": "Poultry"},
        {"supplysector": "SheepGoat"},
        {
            "supplysector": "FodderHerb_Residue",
            "subsector": "FodderHerb",
            "technology": "FodderHerb_Residue",
        },
    ):
        assert _matches("agriculture_land/agriculture_land", **record) is True

    # "wheat" contains the letters "heat" but is not a heat sector.
    assert _matches("heat/heat", supplysector="traded wheat") is False
    assert _matches("buildings/residential", supplysector="FodderHerb_Residue") is False

    # paper.xml/ag_trade.xml name pulp sectors "woodpulp"; that is woodpulp,
    # not a trade-only string, and must stay in 造纸.
    assert _matches("industry/paper", supplysector="regional woodpulp") is True
    assert _matches("industry/paper", supplysector="woodpulp_processing") is True


def test_gironde_desalinated_water_and_adrblksea_are_water_not_industry():
    # water_td.xml defines a real supplysector named "Gironde_desalinated water".
    gironde = {
        "supplysector": "Gironde_desalinated water",
        "subsector": "Gironde_desalinated water",
        "technology": "Gironde_desalinated water",
    }
    assert _matches("water/water", **gironde) is True
    assert _matches("industry/iron_steel", **gironde) is False
    assert _matches("electricity/storage_grid", **gironde) is False

    # AdrBlkSea is a basin subsector of the industrial water transmission
    # sector water_td_ind_W (EFW_WWtrt_coefs_SSP2.xml), not a grid technology.
    basin = {
        "supplysector": "water_td_ind_W",
        "subsector": "AdrBlkSea",
        "technology": "water withdrawals",
    }
    assert _matches("water/water", **basin) is True
    assert _matches("electricity/storage_grid", **basin) is False


def _install(tmp_path: Path) -> None:
    settings = config.AppSettings(
        gcam_root=str(tmp_path / "model"), data_dir=str(tmp_path / "data")
    )
    config.PATHS.__init__(settings)
    config.PATHS.ensure()
    root = config.PATHS.root
    (root / "exe").mkdir(parents=True)
    (root / "exe" / "gcam.exe").write_bytes(b"fake executable, never launched")
    config.PATHS.baseline_xml.mkdir(parents=True)
    (config.PATHS.baseline_xml / "modeltime.xml").write_text("<scenario/>")
    (config.PATHS.baseline_xml / "trn_pass.xml").write_text(
        TRANSPORT_A, encoding="utf-8"
    )
    (config.PATHS.baseline_xml / "trn_freight.xml").write_text(
        TRANSPORT_B, encoding="utf-8"
    )
    (root / "input" / "solution").mkdir()
    (root / "input" / "solution" / "cal_broyden_config.xml").write_text(
        "<scenario><max-model-calcs>15000</max-model-calcs></scenario>"
    )
    (root / "exe" / "configuration_china.xml").write_text(
        "<Configuration><Files>"
        '<Value name="xmlInputFileName">../input/gcamdata/xml/modeltime.xml</Value>'
        '<Value name="xmldb-location">database_basexdb</Value></Files>'
        "<ScenarioComponents>"
        '<Value name="pass">../input/gcamdata/xml/trn_pass.xml</Value>'
        '<Value name="freight">../input/gcamdata/xml/trn_freight.xml</Value>'
        '<Value name="solver">../input/solution/cal_broyden_config.xml</Value>'
        "</ScenarioComponents><Strings/><Ints/><Bools/></Configuration>"
    )
    db.init_db()


@pytest.fixture
def transport_model(tmp_path):
    old = dict(vars(config.PATHS))
    _install(tmp_path)
    parameter_editor.clear_row_cache()
    parameter_series.clear_series_cache()
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    pid = profiles.create_profile("b4-transport")["id"]
    yield pid
    parameter_editor.clear_row_cache()
    parameter_series.clear_series_cache()
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    vars(config.PATHS).clear()
    vars(config.PATHS).update(old)


def test_tran_subsector_maps_to_subsector_and_rows_are_queryable(transport_model):
    rows = parameter_editor.search_rows(
        transport_model,
        PASS_SRC,
        supplysector="trn_pass_road",
        subsector="Bus",
        limit=20,
    )
    assert rows["total"] == 1
    row = rows["rows"][0]
    assert row["supplysector"] == "trn_pass_road"
    assert row["subsector"] == "Bus"
    assert row["technology"] == "BusTech"
    assert row["value"] == "0.41"

    freight = parameter_editor.search_rows(
        transport_model,
        PASS_SRC,
        supplysector="trn_freight_road",
        subsector="Truck",
    )
    assert freight["total"] == 1
    assert freight["rows"][0]["supplysector"] == "trn_freight_road"
    assert freight["rows"][0]["subsector"] == "Truck"

    multi = parameter_editor.search_rows(
        transport_model, PASS_SRC, supplysector="trn_pass_road", limit=20
    )
    assert {item["subsector"] for item in multi["rows"]} == {"Bus", "Car"}


def test_transport_files_keep_the_same_combination_separate(transport_model):
    first = parameter_editor.search_rows(
        transport_model,
        PASS_SRC,
        supplysector="trn_pass_road",
        subsector="Bus",
        technology="BusTech",
    )
    second = parameter_editor.search_rows(
        transport_model,
        FREIGHT_SRC,
        supplysector="trn_pass_road",
        subsector="Bus",
        technology="BusTech",
    )
    assert [row["value"] for row in first["rows"]] == ["0.41"]
    assert [row["value"] for row in second["rows"]] == ["0.42"]
    assert [row["region"] for row in first["rows"]] == ["SC"]
    assert [row["region"] for row in second["rows"]] == ["CQ"]

    series = parameter_series.series(transport_model, PASS_SRC, first["rows"][0]["id"])
    assert series["dims"]["supplysector"] == "trn_pass_road"
    assert series["dims"]["subsector"] == "Bus"
    assert [point["value"] for point in series["points"]] == [0.41]


def test_transport_row_id_writes_the_exact_byte(transport_model):
    from fastapi.testclient import TestClient
    from backend.app import api

    source = parameter_editor.source_for(transport_model, PASS_SRC)
    # Same value under a second branch. The PUT must identify the XML row,
    # rather than matching a value or reserializing the file.
    original = source.read_bytes().replace(b"0.51", b"0.41")
    source.write_bytes(original)
    endpoint = f"/api/profiles/{transport_model}/parameter-rows"
    local = TestClient(api.app, client=("127.0.0.1", 50000))
    lan = TestClient(api.app, client=("192.168.10.20", 50000))
    params = {"source": PASS_SRC, "supplysector": "trn_pass_road", "subsector": "Bus"}
    read = lan.get(endpoint, params=params)
    read.raise_for_status()
    row = read.json()["data"]["rows"][0]
    change = {"source": PASS_SRC, "updates": [{"id": row["id"], "before": "0.41", "value": "0.45"}]}
    assert lan.put(endpoint, json=change).status_code == 403
    local.put(endpoint, json=change).raise_for_status()
    assert local.put(endpoint, json=change).status_code == 400  # stale before
    after = local.get(endpoint, params=params).json()["data"]["rows"][0]
    assert (after["id"], after["value"]) == (row["id"], "0.45")
    effective = parameter_editor.effective_file(
        transport_model, PASS_SRC, source, parameter_editor.edits(transport_model)
    )
    assert effective.read_bytes() == original.replace(b"0.41", b"0.45", 1)
    assert source.read_bytes() == original


def test_transport_sector_rows_and_labels(transport_model):
    tree = {node["id"]: node for node in sector_tree.sectors(transport_model)}

    def leaf(node_id: str) -> dict:
        group, _ = node_id.split("/", 1)
        return next(
            child for child in tree[group]["children"] if child["id"] == node_id
        )

    bus = leaf("transport/passenger_bus")
    assert bus["rows"] == 2
    assert bus["supplysectors"] == ["trn_pass_road"]
    assert bus["subsectors"] == ["Bus"]
    assert leaf("transport/passenger_light_duty")["rows"] == 1
    assert leaf("transport/freight_truck")["rows"] == 1
