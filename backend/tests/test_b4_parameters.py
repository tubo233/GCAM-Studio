from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import api, config, db
from backend.app.services import parameter_editor, parameter_index, parameter_series, profiles

SRC = "input/gcamdata/xml/sample.xml"

SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<scenario>
  <world>
    <region name="SC">
      <supplysector name="electricity">
        <subsector name="coal">
          <technology name="coal_pp">
            <period year="2015">
              <capital-overnight unit="1975$/kW">696</capital-overnight>
              <capital-overnight unit="2020$/kW">700</capital-overnight>
              <OM-fixed>25</OM-fixed>
              <OM-var>3</OM-var>
              <input-cost name="coal">2.1</input-cost>
              <efficiency>0.35</efficiency>
              <coefficient>1</coefficient>
              <share-weight>0.4</share-weight>
              <lifetime>30</lifetime>
              <income-elasticity>0.5</income-elasticity>
              <price-elasticity>-0.2</price-elasticity>
            </period>
            <period year="2025">
              <capital-overnight unit="1975$/kW">650</capital-overnight>
              <OM-fixed>24</OM-fixed>
              <OM-var>3</OM-var>
              <input-cost>2.2</input-cost>
              <efficiency>0.36</efficiency>
              <coefficient>1</coefficient>
              <share-weight>0.5</share-weight>
              <lifetime>30</lifetime>
              <income-elasticity>0.5</income-elasticity>
              <price-elasticity>-0.2</price-elasticity>
            </period>
          </technology>
        </subsector>
      </supplysector>
      <supplysector name="industry">
        <subsector name="cement">
          <technology name="cement_tech">
            <period year="2015">
              <efficiency>0.31</efficiency>
              <efficiency>0.32</efficiency>
            </period>
          </technology>
        </subsector>
      </supplysector>
    </region>
    <region name="CQ">
      <supplysector name="electricity">
        <subsector name="coal">
          <technology name="coal_pp">
            <period year="2015">
              <capital-overnight unit="1975$/kW">696</capital-overnight>
              <efficiency>0.35</efficiency>
            </period>
          </technology>
        </subsector>
      </supplysector>
    </region>
  </world>
</scenario>
"""


NUCLEAR_SRC = "input/gcamdata/xml/electricity_nuclear_CHINA.xml"
SEGMENTS_SRC = "input/gcamdata/xml/elec_segments_CHINA.xml"

NUCLEAR = """<?xml version="1.0" encoding="UTF-8"?>
<scenario><world>
  <region name="AH">
    <supplysector name="base load generation">
      <subsector name="nuclear">
        <stub-technology name="nuc_base_Gen II">
          <period year="2025"><fixedOutput>0</fixedOutput><share-weight>0.1</share-weight></period>
          <period year="2030"><fixedOutput>0</fixedOutput><share-weight>0.2</share-weight></period>
        </stub-technology>
        <share-weight year="2025">0</share-weight>
        <share-weight year="2030">0</share-weight>
      </subsector>
    </supplysector>
  </region>
  <region name="BJ">
    <supplysector name="base load generation">
      <subsector name="nuclear">
        <stub-technology name="nuc_base_Gen II">
          <period year="2025"><share-weight>0.3</share-weight></period>
        </stub-technology>
      </subsector>
    </supplysector>
  </region>
</world></scenario>
"""

SEGMENTS = """<?xml version="1.0" encoding="UTF-8"?>
<scenario><world>
  <region name="AH">
    <pass-through-sector name="base load generation">
      <subsector name="coal">
        <stub-technology name="coal_base_conv pul">
          <period year="2025">
            <minicam-energy-input name="regional coal">
              <market-name>Market A</market-name>
              <efficiency>0.2641</efficiency>
            </minicam-energy-input>
            <share-weight>1</share-weight>
          </period>
          <period year="2030">
            <minicam-energy-input name="regional coal">
              <efficiency>0.30</efficiency>
              <market-name>Market B</market-name>
            </minicam-energy-input>
            <share-weight>1</share-weight>
          </period>
          <period year="2035">
            <minicam-energy-input name="regional coal">
              <market-name>Market A</market-name>
              <efficiency>0.32</efficiency>
            </minicam-energy-input>
            <share-weight>1</share-weight>
          </period>
        </stub-technology>
      </subsector>
    </pass-through-sector>
    <supplysector name="coal">
      <subsector name="coal">
        <technology name="coal_supply">
          <period year="2025"><efficiency>0.9</efficiency></period>
        </technology>
      </subsector>
    </supplysector>
  </region>
  <region name="CQ">
    <pass-through-sector name="base load generation">
      <subsector name="coal">
        <stub-technology name="coal_base_conv pul">
          <period year="2025">
            <minicam-energy-input name="regional coal">
              <market-name>Market A</market-name>
              <efficiency>0.99</efficiency>
            </minicam-energy-input>
          </period>
        </stub-technology>
      </subsector>
    </pass-through-sector>
  </region>
</world></scenario>
"""


@pytest.fixture
def china_model(tmp_path):
    old = dict(vars(config.PATHS))
    settings = config.AppSettings(
        gcam_root=str(tmp_path / "model"), data_dir=str(tmp_path / "data")
    )
    config.PATHS.__init__(settings)
    config.PATHS.ensure()
    root = config.PATHS.root
    (root / "exe").mkdir(parents=True)
    (root / "exe" / "gcam.exe").write_bytes(b"fake executable, never launched")
    (root / "exe" / "log_conf.xml").write_text(
        "<LoggerFactory><Logger><FileName>logs/main_log.txt</FileName></Logger></LoggerFactory>"
    )
    config.PATHS.baseline_xml.mkdir(parents=True)
    (config.PATHS.baseline_xml / "modeltime.xml").write_text("<scenario/>")
    (config.PATHS.baseline_xml / "electricity_nuclear_CHINA.xml").write_text(
        NUCLEAR, encoding="utf-8"
    )
    (config.PATHS.baseline_xml / "elec_segments_CHINA.xml").write_text(
        SEGMENTS, encoding="utf-8"
    )
    (root / "input" / "solution").mkdir()
    (root / "input" / "solution" / "cal_broyden_config.xml").write_text(
        "<scenario><max-model-calcs>15000</max-model-calcs></scenario>"
    )
    (root / "exe" / "configuration_china.xml").write_text(
        """<Configuration><Files>
      <Value name="xmlInputFileName">../input/gcamdata/xml/modeltime.xml</Value>
      <Value name="xmldb-location">database_basexdb</Value></Files><ScenarioComponents>
      <Value name="nuclear">../input/gcamdata/xml/electricity_nuclear_CHINA.xml</Value>
      <Value name="segments">../input/gcamdata/xml/elec_segments_CHINA.xml</Value>
      <Value name="solver">../input/solution/cal_broyden_config.xml</Value>
      </ScenarioComponents><Strings/><Ints/><Bools/></Configuration>"""
    )
    db.init_db()
    parameter_editor.clear_row_cache()
    parameter_series.clear_series_cache()
    pid = profiles.create_profile("b4-china-shapes")["id"]
    yield pid
    parameter_editor.clear_row_cache()
    parameter_series.clear_series_cache()
    vars(config.PATHS).clear()
    vars(config.PATHS).update(old)


@pytest.fixture
def model(tmp_path):
    old = dict(vars(config.PATHS))
    settings = config.AppSettings(
        gcam_root=str(tmp_path / "model"), data_dir=str(tmp_path / "data")
    )
    config.PATHS.__init__(settings)
    config.PATHS.ensure()
    root = config.PATHS.root
    (root / "exe").mkdir(parents=True)
    (root / "exe" / "gcam.exe").write_bytes(b"fake executable, never launched")
    (root / "exe" / "log_conf.xml").write_text(
        "<LoggerFactory><Logger><FileName>logs/main_log.txt</FileName></Logger></LoggerFactory>"
    )
    config.PATHS.baseline_xml.mkdir(parents=True)
    (config.PATHS.baseline_xml / "modeltime.xml").write_text("<scenario/>")
    (config.PATHS.baseline_xml / "sample.xml").write_text(SAMPLE, encoding="utf-8")
    (root / "input" / "solution").mkdir()
    (root / "input" / "solution" / "cal_broyden_config.xml").write_text(
        "<scenario><max-model-calcs>15000</max-model-calcs></scenario>"
    )
    (root / "exe" / "configuration_china.xml").write_text(
        """<Configuration><Files>
      <Value name="xmlInputFileName">../input/gcamdata/xml/modeltime.xml</Value>
      <Value name="xmldb-location">database_basexdb</Value></Files><ScenarioComponents>
      <Value name="data">../input/gcamdata/xml/sample.xml</Value>
      <Value name="solver">../input/solution/cal_broyden_config.xml</Value>
      </ScenarioComponents><Strings/><Ints/><Bools/></Configuration>"""
    )
    db.init_db()
    pid = profiles.create_profile("b4-parameters")["id"]
    yield pid
    vars(config.PATHS).clear()
    vars(config.PATHS).update(old)


def _all_rows(pid: str) -> list[dict]:
    return parameter_editor.search_rows(pid, SRC, limit=250)["rows"]


def test_rows_have_dimensions_year_and_unit(model):
    rows = _all_rows(model)
    target = next(
        row
        for row in rows
        if row["field"] == "capital-overnight"
        and row.get("region") == "SC"
        and row.get("year") == "2015"
    )
    assert target["supplysector"] == "electricity"
    assert target["subsector"] == "coal"
    assert target["technology"] == "coal_pp"
    assert target["unit"] == "1975$/kW"
    assert target["id"]

    no_unit = next(
        row
        for row in rows
        if row["field"] == "OM-fixed"
        and row.get("region") == "SC"
        and row.get("year") == "2015"
    )
    assert no_unit["unit"] is None

    input_row = next(
        row
        for row in rows
        if row["field"] == "input-cost"
        and row.get("region") == "SC"
        and row.get("year") == "2015"
    )
    assert input_row["input"] == "coal"


def test_exact_dimension_filters_run_before_pagination(model):
    all_rows = _all_rows(model)
    page = parameter_editor.search_rows(
        model,
        SRC,
        fields="efficiency",
        limit=1,
        region="SC",
        supplysector="electricity",
        technology="coal_pp",
    )
    assert [row["field"] for row in page["rows"]] == ["efficiency"]
    assert page["rows"][0]["year"] == "2015"
    assert page["more"] is True

    second = parameter_editor.search_rows(
        model,
        SRC,
        fields="efficiency",
        offset=1,
        limit=1,
        region="SC",
        supplysector="electricity",
        technology="coal_pp",
    )
    assert [row["year"] for row in second["rows"]] == ["2025"]
    assert second["more"] is False

    # Exact, not substring: "coal" must not select technology "coal_pp".
    assert (
        parameter_editor.search_rows(model, SRC, technology="coal")["rows"] == []
    )
    assert all(
        row["subsector"] == "coal"
        for row in parameter_editor.search_rows(model, SRC, subsector="coal")["rows"]
    )
    assert parameter_editor.search_rows(model, SRC, subsector="gas")["rows"] == []
    # The legacy unfiltered pagination order is unchanged.
    legacy = parameter_editor.search_rows(model, SRC, limit=3)
    assert legacy["rows"] == all_rows[:3]
    assert legacy["more"] is True


def test_every_parameter_field_is_readable_and_writable(model):
    for field in parameter_editor.PARAMETER_FIELDS:
        assert SRC in parameter_editor.list_sources(model, field)
    original_ids = {
        (row["field"], row.get("region"), row.get("year")): row["id"]
        for row in _all_rows(model)
    }
    for field in parameter_editor.PARAMETER_FIELDS:
        row = next(
            row
            for row in parameter_editor.search_rows(
                model, SRC, fields=field, limit=250
            )["rows"]
            if row.get("region") == "SC" and row.get("year") == "2015"
        )
        before = row["value"]
        parameter_editor.save_rows(
            model, SRC, [{"id": row["id"], "before": before, "value": before + "1"}]
        )
        updated = next(
            item
            for item in parameter_editor.search_rows(
                model, SRC, fields=field, limit=250
            )["rows"]
            if item["id"] == row["id"]
        )
        assert updated["value"] == before + "1"
        assert updated["original"] == before
        assert updated["specified"] is True

        parameter_editor.save_rows(
            model, SRC, [{"id": row["id"], "before": updated["value"], "value": None}]
        )
        cleared = next(
            item
            for item in parameter_editor.search_rows(
                model, SRC, fields=field, limit=250
            )["rows"]
            if item["id"] == row["id"]
        )
        assert cleared["value"] == before
        assert cleared["specified"] is False

    assert original_ids == {
        (row["field"], row.get("region"), row.get("year")): row["id"]
        for row in _all_rows(model)
    }


def test_series_groups_only_exact_non_year_dimensions(model):
    target = next(
        row
        for row in _all_rows(model)
        if row["field"] == "capital-overnight"
        and row.get("region") == "SC"
        and row.get("year") == "2015"
    )
    data = parameter_series.series(model, SRC, target["id"])
    assert data["field"] == "capital-overnight"
    assert data["label"] == "隔夜投资成本"
    assert data["unit"] == "1975$/kW"
    assert data["dims"] == {
        "region": "SC",
        "supplysector": "electricity",
        "subsector": "coal",
        "technology": "coal_pp",
    }
    assert [point["year"] for point in data["points"]] == [2015, 2025]
    assert data["points"][0]["original"] == 696
    assert data["points"][0]["value"] == 696
    assert data["points"][0]["specified"] is False
    # The CQ row has identical technology names and values but must not merge.
    assert [point["value"] for point in data["points"]] == [696, 650]

    other_currency = next(
        row
        for row in _all_rows(model)
        if row["field"] == "capital-overnight"
        and row.get("region") == "SC"
        and row.get("year") == "2015"
        and row.get("unit") == "2020$/kW"
    )
    other_series = parameter_series.series(model, SRC, other_currency["id"])
    assert other_series["unit"] == "2020$/kW"
    assert other_series["points"] == [
        {"year": 2015, "value": 700, "original": 700, "specified": False}
    ]

    input_series = parameter_series.series(
        model,
        SRC,
        next(
            row["id"]
            for row in _all_rows(model)
            if row["field"] == "input-cost" and row.get("region") == "SC"
        ),
    )
    assert input_series["dims"]["input"] == "coal"

    later = next(
        row
        for row in _all_rows(model)
        if row["field"] == "capital-overnight"
        and row.get("region") == "SC"
        and row.get("year") == "2025"
    )
    parameter_editor.save_rows(
        model, SRC, [{"id": later["id"], "before": "650", "value": "640"}]
    )
    edited = parameter_series.series(model, SRC, target["id"])
    assert edited["points"][1] == {
        "year": 2025,
        "value": 640,
        "original": 650,
        "specified": True,
    }

    without_unit = parameter_series.series(
        model,
        SRC,
        next(
            row["id"]
            for row in _all_rows(model)
            if row["field"] == "OM-fixed" and row.get("region") == "SC"
        ),
    )
    assert without_unit["unit"] is None


def test_duplicate_sibling_values_form_separate_series(model):
    rows = [
        row
        for row in _all_rows(model)
        if row["field"] == "efficiency"
        and row.get("supplysector") == "industry"
        and row.get("technology") == "cement_tech"
    ]
    assert len(rows) == 2
    first = parameter_series.series(model, SRC, rows[0]["id"])
    second = parameter_series.series(model, SRC, rows[1]["id"])
    assert first["points"] == [
        {"year": 2015, "value": 0.31, "original": 0.31, "specified": False}
    ]
    assert second["points"] == [
        {"year": 2015, "value": 0.32, "original": 0.32, "specified": False}
    ]


def test_series_reports_a_stale_row_safely(model):
    with pytest.raises(ValueError, match="参数行不存在"):
        parameter_series.series(model, SRC, "not-a-real-row")


def test_new_read_routes_are_available_to_lan_clients(model):
    target = next(
        row
        for row in _all_rows(model)
        if row["field"] == "capital-overnight" and row.get("region") == "SC"
    )
    client = TestClient(api.app, client=("192.168.10.20", 50000))
    rows = client.get(
        f"/api/profiles/{model}/parameter-rows",
        params={"source": SRC, "region": "SC", "technology": "coal_pp"},
    )
    assert rows.status_code == 200
    payload = rows.json()["data"]
    assert payload["rows"]
    assert all(row["region"] == "SC" for row in payload["rows"])

    series = client.get(
        f"/api/profiles/{model}/parameter-series",
        params={"source": SRC, "row_id": target["id"]},
    )
    assert series.status_code == 200
    assert [point["year"] for point in series.json()["data"]["points"]] == [
        2015,
        2025,
    ]


def test_real_gcam_generation_sector_names_flow_to_rows_and_series(china_model):
    rows = parameter_editor.search_rows(
        china_model, NUCLEAR_SRC, fields="share-weight", limit=250
    )["rows"]
    row = next(
        item
        for item in rows
        if item.get("region") == "AH"
        and item.get("year") == "2025"
        and item.get("technology")
    )
    assert row["supplysector"] == "base load generation"
    assert row["subsector"] == "nuclear"
    assert row["technology"] == "nuc_base_Gen II"

    filtered = parameter_editor.search_rows(
        china_model,
        NUCLEAR_SRC,
        fields="share-weight",
        region="AH",
        supplysector="base load generation",
        subsector="nuclear",
        technology="nuc_base_Gen II",
    )["rows"]
    assert [item["year"] for item in filtered] == ["2025", "2030"]
    assert all(
        item["supplysector"] == "base load generation" for item in filtered
    )

    data = parameter_series.series(china_model, NUCLEAR_SRC, row["id"])
    assert data["dims"] == {
        "region": "AH",
        "supplysector": "base load generation",
        "subsector": "nuclear",
        "technology": "nuc_base_Gen II",
    }
    assert [point["year"] for point in data["points"]] == [2025, 2030]
    # BJ repeats the same technology name; it must stay out of the AH series.
    assert [point["value"] for point in data["points"]] == [0.1, 0.2]


def test_pass_through_sector_and_market_series_split(china_model):
    rows = parameter_editor.search_rows(
        china_model,
        SEGMENTS_SRC,
        fields="efficiency",
        region="AH",
        supplysector="base load generation",
        limit=250,
    )["rows"]
    assert [item["year"] for item in rows] == ["2025", "2030", "2035"]
    assert all(item["supplysector"] == "base load generation" for item in rows)
    assert [item["market"] for item in rows] == ["Market A", "Market B", "Market A"]
    assert all(item["input"] == "regional coal" for item in rows)
    assert all(item["unit"] is None for item in rows)

    # A sector literally named "coal" is not generation and keeps its own name.
    plain = parameter_editor.search_rows(
        china_model, SEGMENTS_SRC, fields="efficiency", supplysector="coal"
    )["rows"]
    assert plain and all(item["supplysector"] == "coal" for item in plain)

    first = rows[0]
    series_a = parameter_series.series(china_model, SEGMENTS_SRC, first["id"])
    assert series_a["dims"]["market"] == "Market A"
    assert [point["year"] for point in series_a["points"]] == [2025, 2035]
    assert [point["value"] for point in series_a["points"]] == [0.2641, 0.32]

    # The market name came after the value in 2030 and must still split it.
    middle = rows[1]
    series_b = parameter_series.series(china_model, SEGMENTS_SRC, middle["id"])
    assert series_b["dims"]["market"] == "Market B"
    assert series_b["points"] == [
        {"year": 2030, "value": 0.30, "original": 0.30, "specified": False}
    ]

    # A same-value row in another region stays out of both series.
    assert all(point["value"] != 0.99 for point in series_a["points"])

    parameter_editor.save_rows(
        china_model,
        SEGMENTS_SRC,
        [{"id": first["id"], "before": "0.2641", "value": "0.27"}],
    )
    updated = parameter_series.series(china_model, SEGMENTS_SRC, first["id"])
    assert updated["points"][0] == {
        "year": 2025,
        "value": 0.27,
        "original": 0.2641,
        "specified": True,
    }
    assert updated["points"][1]["value"] == 0.32
    assert updated["points"][1]["specified"] is False


def _count_scanned_elements(monkeypatch):
    scanned = []
    row_context = parameter_editor._row_context

    def record(node, *args, **kwargs):
        scanned.append((node.tag, node.get("name")))
        return row_context(node, *args, **kwargs)

    monkeypatch.setattr(parameter_editor, "_row_context", record)
    return scanned


@pytest.mark.parametrize("streaming", [False, True])
def test_parse_and_series_caches_reuse_then_follow_file_changes(china_model, monkeypatch, streaming):
    if streaming:
        monkeypatch.setattr(parameter_editor, "_TREE_MAX_BYTES", 0)
    scanned = _count_scanned_elements(monkeypatch)

    def page():
        return parameter_editor.search_rows(china_model, SEGMENTS_SRC, fields="efficiency", limit=250)

    rows = page()["rows"]
    target = next(item for item in rows if item.get("year") == "2025")
    series = parameter_series.series(china_model, SEGMENTS_SRC, target["id"])
    assert series["points"][0]["value"] == 0.2641
    first_count = len(scanned)

    path = config.PATHS.baseline_xml / "elec_segments_CHINA.xml"
    twin = config.PATHS.baseline_xml / "electricity_nuclear_CHINA.xml"
    twin.write_bytes(path.read_bytes().replace(b"0.2641", b"0.2941"))
    previous = path.stat()
    os.utime(twin, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    assert twin.stat().st_size == previous.st_size
    assert twin.stat().st_mtime_ns == previous.st_mtime_ns
    other = parameter_editor.search_rows(china_model, NUCLEAR_SRC, fields="efficiency", limit=250)
    assert other["rows"][0]["id"] == target["id"]
    assert other["rows"][0]["value"] == "0.2941"
    other_series = parameter_series.series(china_model, NUCLEAR_SRC, target["id"])
    assert other_series["points"][0]["value"] == 0.2941
    assert len(scanned) > first_count
    scanned.clear()
    assert parameter_editor.search_rows(china_model, NUCLEAR_SRC, fields="efficiency", limit=250) == other
    assert parameter_series.series(china_model, NUCLEAR_SRC, target["id"]) == other_series
    assert page()["rows"] == rows
    assert parameter_series.series(china_model, SEGMENTS_SRC, target["id"]) == series
    assert scanned == []

    previous = path.stat()
    path.write_bytes(path.read_bytes().replace(b"0.2641", b"0.2741"))
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1_000_000))
    assert path.stat().st_size == previous.st_size
    changed = next(item for item in page()["rows"] if item.get("year") == "2025")
    assert scanned
    assert changed["id"] == target["id"]
    assert changed["value"] == "0.2741"
    assert parameter_series.series(china_model, SEGMENTS_SRC, changed["id"])["points"][0]["value"] == 0.2741

    previous = path.stat()
    path.write_bytes(path.read_bytes().replace(b"0.2741", b"0.28741"))
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    assert path.stat().st_mtime_ns == previous.st_mtime_ns
    assert page()["rows"][0]["value"] == "0.28741"
    assert parameter_series.series(china_model, SEGMENTS_SRC, target["id"])["points"][0]["value"] == 0.28741


def test_large_page_and_save_stop_before_unrelated_tail(china_model, monkeypatch):
    path = config.PATHS.baseline_xml / "elec_segments_CHINA.xml"
    lead = """<scenario><world><region name="SC"><technology name="first">
    <period year="2025"><efficiency>0.35</efficiency></period>
    <period year="2030"><efficiency>0.36</efficiency></period>
    </technology></region>"""
    tail = '<region name="unused"><efficiency>9</efficiency></region>' * 3000
    path.write_text(lead + tail + "</world></scenario>", encoding="utf-8")
    monkeypatch.setattr(parameter_editor, "_TREE_MAX_BYTES", 512)

    def fail_tree(source):
        pytest.fail(f"Loaded a full XML tree for {source.name}")

    monkeypatch.setattr(parameter_editor, "read_tree", fail_tree)
    scanned = _count_scanned_elements(monkeypatch)

    def page(**kwargs):
        return parameter_editor.search_rows(china_model, SEGMENTS_SRC, limit=1, **kwargs)

    first = page()
    target = first["rows"][0]
    assert first["more"] and target["value"] == "0.35"
    assert first["total"] == 3002
    # The first request builds the shared persistent index for an exact total,
    # so it streams the whole source once. Later pages and the save path below
    # still stop before the unrelated tail.
    assert ("region", "unused") in scanned
    scanned.clear()
    assert page() == first and scanned == []

    parameter_editor.save_rows(
        china_model, SEGMENTS_SRC, [{"id": target["id"], "before": "0.35", "value": "0.351"}]
    )
    assert len(scanned) == 6 and ("region", "unused") not in scanned
    scanned.clear()
    cached = page()["rows"][0]
    assert cached["original"] == "0.35" and cached["value"] == "0.351" and cached["specified"]
    assert scanned == []
    # Both the original and override are searchable, including a new override
    # that would invalidate a previously cached empty or non-matching page.
    matched = page(query="0.351", fields="efficiency", region="SC")["rows"]
    assert [row["id"] for row in matched] == [target["id"]]
    parameter_editor.save_rows(china_model, SEGMENTS_SRC, [], clear=True)
    assert page(query="0.351", fields="efficiency", region="SC")["rows"] == []
    assert page(fields="efficiency", offset=1)["rows"][0]["value"] == "0.36"


def test_pages_and_series_share_budget_and_oversize_series_is_not_retained(china_model, monkeypatch):
    path = config.PATHS.baseline_xml / "elec_segments_CHINA.xml"
    tail = "".join(
        f'<technology name="unused{i}"><efficiency>9</efficiency></technology>'
        for i in range(50)
    )
    path.write_text(SEGMENTS.replace("</world>", tail + "</world>"), encoding="utf-8")
    monkeypatch.setattr(parameter_editor, "_TREE_MAX_BYTES", 0)
    monkeypatch.setattr(parameter_editor, "_ROW_CACHE_ENTRY_ROWS", 3)
    monkeypatch.setattr(parameter_editor, "_ROW_CACHE_TOTAL_ROWS", 4)
    scanned = _count_scanned_elements(monkeypatch)
    first = parameter_editor.search_rows(china_model, SEGMENTS_SRC, fields="efficiency", limit=1)
    row_id = first["rows"][0]["id"]
    scanned.clear()
    series = parameter_series.series(china_model, SEGMENTS_SRC, row_id)
    assert series["dims"]["market"] == "Market A"
    assert [point["value"] for point in series["points"]] == [0.2641, 0.32]
    # The whole file was indexed by the first page request; series reads it
    # without walking the XML tail again.
    assert scanned == []
    assert [(key[3], weight) for key, (weight, _) in parameter_editor._ROW_CACHE.items()] == [
        ("page", 1), ("series", 3),
    ]

    parameter_editor.search_rows(china_model, NUCLEAR_SRC, fields="share-weight", limit=1)
    assert [key[3] for key in parameter_editor._ROW_CACHE] == ["series", "page"]
    assert parameter_editor._ROW_CACHE_TOTAL == 4
    scanned.clear()
    assert parameter_series.series(china_model, SEGMENTS_SRC, row_id) == series
    assert scanned == []
    parameter_editor.save_rows(china_model, SEGMENTS_SRC, [{"id": row_id, "before": "0.2641", "value": "0.28"}])
    scanned.clear()
    assert parameter_series.series(china_model, SEGMENTS_SRC, row_id)["points"][0]["value"] == 0.28
    assert scanned == []
    assert parameter_editor.search_rows(china_model, SEGMENTS_SRC, fields="efficiency", limit=1)["rows"][0]["id"] == row_id
    assert scanned == []  # The evicted page is served from the persistent index.

    parameter_series.clear_series_cache()
    monkeypatch.setattr(parameter_editor, "_ROW_CACHE_ENTRY_ROWS", 2)
    for _ in range(2):
        scanned.clear()
        result = parameter_series.series(china_model, SEGMENTS_SRC, row_id)
        assert [point["value"] for point in result["points"]] == [0.28, 0.32]
        assert scanned == []
        assert all(key[3] == "page" for key in parameter_editor._ROW_CACHE)


def test_stream_spills_late_market_rows_and_wide_siblings_without_changing_ids(tmp_path, monkeypatch):
    path = tmp_path / "wide-input.xml"
    path.write_text(
        '<!-- comment before the root --><scenario><minicam-energy-input name="fuel">'
        '<efficiency year="2025">0.35</efficiency><efficiency year="2030">0.36</efficiency>'
        '<efficiency year="2030">0.37</efficiency><market-name>Market A</market-name>'
        '</minicam-energy-input></scenario>', encoding="utf-8",
    )
    expected = [(key, row) for key, _, row in parameter_editor.file_rows(path, {"efficiency"})]
    assert len({key for key, _ in expected}) == 3
    assert [row["market"] for _, row in expected] == ["Market A"] * 3
    monkeypatch.setattr(parameter_editor, "_TREE_MAX_BYTES", 0)
    monkeypatch.setattr(parameter_editor, "_CHILD_LANDMARK_LIMIT", 1)
    monkeypatch.setattr(parameter_editor, "_PENDING_INPUT_ROWS", 1)
    scratch = []
    tempfile = parameter_editor.TemporaryFile

    def in_fixture(*args, **kwargs):
        handle = tempfile(*args, dir=tmp_path, **kwargs)
        scratch.append(handle)
        return handle

    monkeypatch.setattr(parameter_editor, "TemporaryFile", in_fixture)
    actual = [(key, row) for key, _, row in parameter_editor.file_rows(path, {"efficiency"})]
    assert actual == expected
    assert scratch and all(handle.closed for handle in scratch)


def test_series_rejects_a_change_between_scans(china_model, monkeypatch):
    path = config.PATHS.baseline_xml / "elec_segments_CHINA.xml"
    page = parameter_editor.search_rows(china_model, SEGMENTS_SRC, fields="efficiency", limit=1)
    row_id = page["rows"][0]["id"]
    collection = parameter_index.collection

    def change_after_lookup(source, requested):
        result = collection(source, requested)
        path.write_bytes(path.read_bytes().replace(b"0.2641", b"0.28641"))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(parameter_index, "collection", change_after_lookup)
        with pytest.raises(ValueError, match="文件已变化"):
            parameter_series.series(china_model, SEGMENTS_SRC, row_id)
    assert all(key[3] == "page" for key in parameter_editor._ROW_CACHE)
    points = parameter_series.series(china_model, SEGMENTS_SRC, row_id)["points"]
    assert [point["value"] for point in points] == [0.28641, 0.32]
