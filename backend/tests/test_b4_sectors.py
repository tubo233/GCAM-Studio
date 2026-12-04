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
from backend.app.services import profiles, sector_summary, sector_tree

SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<scenario><world><region name="SC">
  <supplysector name="electricity">
    <subsector name="coal">
      <technology name="coal_pp"><period year="2015">
        <capital-overnight>696</capital-overnight>
        <OM-fixed>25</OM-fixed>
      </period></technology>
    </subsector>
    <subsector name="gas">
      <technology name="ngcc"><period year="2015">
        <capital-overnight>500</capital-overnight>
      </period></technology>
    </subsector>
  </supplysector>
</region></world></scenario>
"""

INDUSTRY = """<?xml version="1.0" encoding="UTF-8"?>
<scenario><world><region name="SC">
  <supplysector name="industry">
    <subsector name="cement">
      <technology name="cement_tech"><period year="2015">
        <efficiency>0.31</efficiency>
        <lifetime>30</lifetime>
      </period></technology>
    </subsector>
  </supplysector>
</region></world></scenario>
"""

UNUSED = """<?xml version="1.0" encoding="UTF-8"?>
<scenario><world><region name="SC">
  <supplysector name="water supply">
    <technology name="water_tech"><period year="2015">
      <efficiency>0.9</efficiency>
    </period></technology>
  </supplysector>
</region></world></scenario>
"""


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
    (config.PATHS.baseline_xml / "industry.xml").write_text(
        INDUSTRY, encoding="utf-8"
    )
    (config.PATHS.baseline_xml / "unused.xml").write_text(UNUSED, encoding="utf-8")
    (root / "input" / "solution").mkdir()
    (root / "input" / "solution" / "cal_broyden_config.xml").write_text(
        "<scenario><max-model-calcs>15000</max-model-calcs></scenario>"
    )
    (root / "exe" / "configuration_china.xml").write_text(
        """<Configuration><Files>
      <Value name="xmlInputFileName">../input/gcamdata/xml/modeltime.xml</Value>
      <Value name="xmldb-location">database_basexdb</Value></Files><ScenarioComponents>
      <Value name="data">../input/gcamdata/xml/sample.xml</Value>
      <Value name="industry">../input/gcamdata/xml/industry.xml</Value>
      <Value name="solver">../input/solution/cal_broyden_config.xml</Value>
      </ScenarioComponents><Strings/><Ints/><Bools/></Configuration>"""
    )
    db.init_db()
    pid = profiles.create_profile("b4-sectors")["id"]
    yield pid
    vars(config.PATHS).clear()
    vars(config.PATHS).update(old)


def _tree(pid):
    return {node["id"]: node for node in sector_tree.sectors(pid)}


def _leaf(tree, node_id):
    group, leaf = node_id.split("/", 1)
    return next(
        child for child in tree[group]["children"] if child["id"] == node_id
    )


def test_tree_covers_every_agreed_group_with_chinese_labels(model):
    tree = _tree(model)
    expected = {
        "electricity": "电力",
        "buildings": "建筑",
        "transport": "交通",
        "industry": "工业",
        "hydrogen": "氢能",
        "liquid_fuels": "液体燃料与炼油",
        "gas": "燃气",
        "heat": "热力",
        "primary_energy": "一次能源资源",
        "ccs": "碳捕集与封存",
        "agriculture_land": "农业与土地",
        "water": "水资源",
        "nonco2_emissions": "非 CO2 排放",
    }
    assert {key: tree[key]["label"] for key in expected} == expected
    labels = {
        child["label"]
        for key in ("electricity", "buildings", "transport", "industry", "primary_energy")
        for child in tree[key]["children"]
    }
    assert {
        "煤电",
        "气电",
        "油电",
        "核电",
        "水电",
        "风电",
        "光伏",
        "光热",
        "生物质",
        "地热",
        "储能与输配",
        "住宅",
        "商业",
        "采暖",
        "制冷",
        "热水炊事",
        "照明",
        "电器",
        "轻型车",
        "大巴",
        "铁路",
        "航空",
        "三轮",
        "卡车",
        "船舶",
        "客运",
        "货运",
        "钢铁",
        "水泥",
        "化工",
        "铝",
        "造纸",
        "食品加工",
        "化肥",
        "其他工业",
        "非道路",
        "煤",
        "油",
        "气",
        "铀",
        "风",
        "光",
        "水",
    } <= labels


def test_only_effective_sources_and_present_fields_are_reported(model):
    tree = _tree(model)
    coal = _leaf(tree, "electricity/coal")
    assert coal["sources"] == ["input/gcamdata/xml/sample.xml"]
    assert coal["supplysectors"] == ["electricity"]
    assert coal["subsectors"] == ["coal"]
    assert coal["fields"] == ["capital-overnight", "OM-fixed"]
    assert coal["technologies"] == 1
    assert coal["rows"] == 2

    gas = _leaf(tree, "electricity/gas")
    assert gas["sources"] == ["input/gcamdata/xml/sample.xml"]
    assert gas["fields"] == ["capital-overnight"]
    assert gas["technologies"] == 1

    cement = _leaf(tree, "industry/cement")
    assert cement["sources"] == ["input/gcamdata/xml/industry.xml"]
    assert cement["fields"] == ["efficiency", "lifetime"]
    assert cement["rows"] == 2

    # A generic industry record must not be counted as "other industry" when
    # it has a known sub-category.
    other = _leaf(tree, "industry/other_industry")
    assert other["rows"] == 0
    assert other["sources"] == []

    # The configured sources do not include water at all, so nothing is made up.
    water = _leaf(tree, "water/water")
    assert water["sources"] == []
    assert water["technologies"] == 0
    assert water["rows"] == 0
    assert water["fields"] == []

    all_sources = {
        source
        for node in tree.values()
        for child in node["children"]
        for source in child["sources"]
    }
    assert all_sources == {
        "input/gcamdata/xml/sample.xml",
        "input/gcamdata/xml/industry.xml",
    }
    assert "input/gcamdata/xml/unused.xml" not in all_sources


def test_overlay_is_the_effective_source(model):
    overlay = profiles.overlay_path(model, "xml", "sample.xml")
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text(
        SAMPLE.replace(
            "</subsector>\n  </supplysector>",
            "<technology name=\"ngcc2\"><period year=\"2025\">"
            "<capital-overnight>450</capital-overnight></period></technology>\n"
            "    </subsector>\n  </supplysector>",
        ),
        encoding="utf-8",
    )
    tree = _tree(model)
    gas = _leaf(tree, "electricity/gas")
    assert gas["technologies"] == 2
    assert gas["rows"] == 2
    assert gas["sources"] == ["input/gcamdata/xml/sample.xml"]
    # The baseline text is not used once the overlay exists.
    assert _leaf(tree, "electricity/coal")["technologies"] == 1


def test_file_cache_is_reused_and_invalidated_by_size_and_mtime(model):
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    _tree(model)
    expected_sources = 2  # sample.xml and industry.xml; the solver is skipped
    expected_files = 3  # every configured component gets a stat-keyed entry
    assert sector_tree._scan.cache_info().misses == expected_sources
    first_misses = sector_tree._file_metrics.cache_info().misses
    assert first_misses == expected_files
    _tree(model)
    assert sector_tree._file_metrics.cache_info().misses == first_misses
    assert sector_tree._file_metrics.cache_info().hits > 0

    path = config.PATHS.baseline_xml / "sample.xml"
    path.write_text(
        SAMPLE.replace(
            "</subsector>\n  </supplysector>",
            "<technology name=\"ngcc2\"><period year=\"2025\">"
            "<capital-overnight>450</capital-overnight></period></technology>\n"
            "    </subsector>\n  </supplysector>",
        ),
        encoding="utf-8",
    )
    gas = _leaf(_tree(model), "electricity/gas")
    assert gas["technologies"] == 2

    # Force only the timestamp to change while keeping the size.
    misses_before = sector_tree._file_metrics.cache_info().misses
    previous = path.stat().st_mtime_ns
    os.utime(path, ns=(previous + 1_000_000, previous + 1_000_000))
    path.write_text(path.read_text(encoding="utf-8").replace("ngcc2", "ngcc3"), encoding="utf-8")
    os.utime(path, ns=(previous + 2_000_000, previous + 2_000_000))
    assert _leaf(_tree(model), "electricity/gas")["technologies"] == 2
    assert sector_tree._file_metrics.cache_info().misses > misses_before


@pytest.mark.parametrize("variant", ["mixed-case-namespace", "utf16", "late-structure"])
def test_solver_path_is_reclassified_from_content_after_stat_change(
    model, monkeypatch, variant
):
    key = "input/solution/cal_broyden_config.xml"
    path = config.PATHS.root / key
    sector_tree._file_metrics.cache_clear()
    sector_tree._scan.cache_clear()
    sector_summary.clear_caches()
    scanned = []
    scan_source = sector_summary._scan_source

    def track_scan(source):
        scanned.append(source)
        return scan_source(source)

    monkeypatch.setattr(sector_summary, "_scan_source", track_scan)
    custom_xml = (
        '<custom:CustomSupplySector name="electricity">'
        '<custom:SubSector name="oil">'
        '<technology name="oil_tech"><efficiency>0.4</efficiency></technology>'
        '</custom:SubSector></custom:CustomSupplySector>'
    )
    # For a large file, put the first structural tag past the probe limit.
    padding = " " * 70000 if variant == "late-structure" else ""
    custom_data = (
        f'<scenario xmlns:custom="urn:b4">{padding}{custom_xml}</scenario>'
    ).encode("utf-16" if variant == "utf16" else "ascii")
    if variant != "late-structure":
        path.write_bytes(path.read_bytes().ljust(len(custom_data)))

    assert _leaf(_tree(model), "electricity/oil")["sources"] == []
    assert {source.name for source in scanned} == {"sample.xml", "industry.xml"}
    assert len(scanned) == 2

    # The empty result also survives a cold process cache.
    builds = sector_summary.stats()["builds"]
    sector_tree._file_metrics.cache_clear()
    sector_tree._scan.cache_clear()
    sector_summary.clear_caches()
    assert _leaf(_tree(model), "electricity/oil")["sources"] == []
    assert len(scanned) == 2
    assert sector_summary.stats()["builds"] == builds

    previous = path.stat()
    path.write_bytes(custom_data)
    if variant == "late-structure":
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        assert path.stat().st_mtime_ns == previous.st_mtime_ns
        assert path.stat().st_size != previous.st_size
    else:
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000))
        assert path.stat().st_size == previous.st_size
        assert path.stat().st_mtime_ns != previous.st_mtime_ns

    oil = _leaf(_tree(model), "electricity/oil")
    assert oil["sources"] == [key]
    assert oil["fields"] == ["efficiency"]
    assert oil["rows"] == 1
    assert scanned[2:] == [path.resolve()]


def test_stale_snapshot_cannot_publish_metrics_for_a_new_version(model):
    assert _leaf(_tree(model), "electricity/oil")["sources"] == []
    path = (config.PATHS.baseline_xml / "sample.xml").resolve()
    previous = path.stat()
    # Leave the old contexts in memory after evicting the per-leaf metrics.
    sector_tree._file_metrics.cache_clear()
    path.write_text(SAMPLE.replace('name="gas"', 'name="oil"'), encoding="utf-8")
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000))

    with pytest.raises(OSError):
        sector_tree._file_metrics(str(path), previous.st_size, previous.st_mtime_ns)

    oil = _leaf(_tree(model), "electricity/oil")
    assert oil["sources"] == ["input/gcamdata/xml/sample.xml"]
    assert oil["rows"] == 1


def test_sectors_route_is_readable_from_lan(model):
    client = TestClient(api.app, client=("192.168.10.30", 50000))
    response = client.get(f"/api/profiles/{model}/sectors")
    assert response.status_code == 200
    nodes = response.json()["data"]["nodes"]
    assert any(node["id"] == "electricity" for node in nodes)


NUCLEAR = """<?xml version="1.0" encoding="UTF-8"?>
<scenario><world>
  <region name="AH">
    <supplysector name="base load generation">
      <subsector name="nuclear">
        <stub-technology name="nuc_base_Gen II">
          <period year="2025"><fixedOutput>0</fixedOutput><share-weight>0</share-weight></period>
          <period year="2030"><fixedOutput>0</fixedOutput><share-weight>0</share-weight></period>
        </stub-technology>
        <share-weight year="2025">0</share-weight>
        <share-weight year="2030">0</share-weight>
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
          <period year="1975">
            <minicam-energy-input name="regional coal">
              <market-name>China</market-name>
              <efficiency>0.264112550235341</efficiency>
            </minicam-energy-input>
            <share-weight>1</share-weight>
          </period>
          <period year="2025">
            <minicam-energy-input name="regional coal">
              <market-name>China</market-name>
              <efficiency>0.35</efficiency>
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
    <supplysector delete="1" name="elec_coal (conv pul)"/>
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
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    pid = profiles.create_profile("b4-china-sectors")["id"]
    yield pid
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    vars(config.PATHS).clear()
    vars(config.PATHS).update(old)


def test_real_gcam_load_segment_sectors_are_electricity(china_model):
    tree = _tree(china_model)

    nuclear = _leaf(tree, "electricity/nuclear")
    assert nuclear["sources"] == [
        "input/gcamdata/xml/electricity_nuclear_CHINA.xml"
    ]
    assert nuclear["supplysectors"] == ["base load generation"]
    assert nuclear["subsectors"] == ["nuclear"]
    assert "share-weight" in nuclear["fields"]
    assert nuclear["technologies"] == 1
    assert nuclear["rows"] > 0

    coal = _leaf(tree, "electricity/coal")
    assert coal["sources"] == ["input/gcamdata/xml/elec_segments_CHINA.xml"]
    assert coal["supplysectors"] == ["base load generation"]
    assert coal["subsectors"] == ["coal"]
    assert "efficiency" in coal["fields"]
    assert coal["technologies"] == 1
    assert coal["rows"] > 0

    # A supplysector literally named "coal" is a fuel sector, not coal power.
    assert coal["supplysectors"] == ["base load generation"]
    # A delete marker with no parameter rows is not an effective source.
    assert "elec_coal (conv pul)" not in coal["supplysectors"]
    assert _leaf(tree, "electricity/gas")["sources"] == []
