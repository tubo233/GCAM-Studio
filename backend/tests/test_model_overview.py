"""B3 acceptance: GET /api/model/overview for baseline and profiles."""
from __future__ import annotations

import copy
import gzip
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import api, config, db
from backend.app.services import catalog as catalog_svc
from backend.app.services import csv_engine, model_modules, model_overview, profiles

MODELTIME = """<scenario><modeltime>
  <start-year time-step="15">1975</start-year>
  <final-calibration-year>2021</final-calibration-year>
  <end-year>2100</end-year>
  <inter-year time-step="5">2005</inter-year>
  <inter-year time-step="6">2015</inter-year>
  <inter-year time-step="4">2021</inter-year>
  <inter-year time-step="5">2025</inter-year>
</modeltime></scenario>"""

CONSTANT_MODELTIME = """<scenario><modeltime>
  <start-year time-step="5">2015</start-year>
  <final-calibration-year>2021</final-calibration-year>
  <end-year>2100</end-year>
</modeltime></scenario>"""

PROVINCES = [
    "AH", "BJ", "CQ", "FJ", "GD", "GS", "GX", "GZ", "HA", "HB", "HE", "HI", "HL",
    "HN", "JL", "JS", "JX", "LN", "NM", "NX", "QH", "SC", "SD", "SH", "SN", "SX",
    "TJ", "XJ", "XZ", "YN", "ZJ",
]
GRIDS = [
    "East China Grid", "North China Grid", "Central China Grid",
    "China Southern Power Grid", "Northeast China Grid", "Northwest China Grid",
]
BASINS = [f"basin-{index:02d}" for index in range(22)]

XML_FILES = [
    "hector.xml",
    "socioeconomics_CORE.xml",
    "resources.xml",
    "elec_segments_CHINA.xml",
    "industry_CHINA.xml",
    "building_CHINA.xml",
    "transportation_CHINA.xml",
    "hydrogen_CHINA.xml",
    "land_input_1.xml",
    "water_demand_industry.xml",
    "all_energy_emissions.xml",
    "Cstorage_CHINA.xml",
    "coal_vintage_CHINA.xml",
]

BASELINE_COMPONENTS = [
    ("climate", "../input/gcamdata/xml/hector.xml"),
    ("socioeconomics", "../input/gcamdata/xml/socioeconomics_CORE.xml"),
    ("resources", "../input/gcamdata/xml/resources.xml"),
    ("elec", "../input/gcamdata/xml/elec_segments_CHINA.xml"),
    ("solver", "../input/solution/cal_broyden_config.xml"),
]
PROFILE_COMPONENTS = BASELINE_COMPONENTS + [
    ("industry", "../input/gcamdata/xml/industry_CHINA.xml"),
    ("carbon_tax", "../input/policy/carbon_tax_10_5.xml"),
]


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _config(
    components,
    *,
    stop_year: int = -1,
    stop_period: int = -1,
    modeltime: str = "modeltime.xml",
    find_path: str = "0",
) -> str:
    values = "\n".join(
        f'<Value name="{name}">{value}</Value>' for name, value in components
    )
    return f"""<Configuration>
  <Files><Value name="xmlInputFileName">../input/gcamdata/xml/{modeltime}</Value></Files>
  <ScenarioComponents>
    {values}
    <!--Value name="disabled_building">../input/gcamdata/xml/building_CHINA.xml</Value-->
  </ScenarioComponents>
  <Bools><Value name="find-path">{find_path}</Value></Bools>
  <Ints>
    <Value name="stop-year">{stop_year}</Value>
    <Value name="stop-period">{stop_period}</Value>
  </Ints>
</Configuration>"""


def _region_csvs(root: Path) -> None:
    extdata = root / "input" / "gcamdata" / "inst" / "extdata"
    province_lines = ["province,subregion,province.name,GB.Code,climate.region,grid.region"]
    for index, code in enumerate(PROVINCES):
        province_lines.append(f"{code},Subregion,{code},0,C,{GRIDS[index % len(GRIDS)]}")
    province_lines.append("HK,Hong Kong & Macau,Hong Kong,81,HSWW,China Southern Power Grid")
    province_lines.append("MC,Hong Kong & Macau,Macau,82,HSWW,China Southern Power Grid")
    _write(extdata / "gcam-china" / "province_names_mappings.csv", "\n".join(province_lines) + "\n")

    basin_lines = ["GCAM_basin_ID,basin_name,state_abbr"]
    for index in range(30):
        basin = BASINS[index % len(BASINS)]
        basin_lines.append(f"{index % len(BASINS) + 1},{basin},{PROVINCES[index % len(PROVINCES)]}")
    _write(extdata / "gcam-china" / "province_and_basin.csv", "\n".join(basin_lines) + "\n")

    region_lines = ["GCAM_region_ID,region"]
    for index in range(32):
        region_lines.append(f"{index + 1},Region_{index + 1}")
    _write(extdata / "common" / "GCAM_region_names.csv", "\n".join(region_lines) + "\n")

    # Actual catalog files: four mapped, one empty-m, one unmapped, two excluded.
    for relative in (
        "gcam-china/A10.renewable_resource_delete.csv",
        "gcam-china/A23.elecS_subsector_shrwt.csv",
        "gcam-china/A32.IncomeElasticity_ind_China.csv",
        "gcam-china/A28.sector.csv",
        "gcam-china/A999.StubTechInterpOverwrite.csv",
        "common/not_in_table.csv",
        "gcam-usa/foo.csv",
        "tests/foo.csv",
    ):
        _write(extdata / relative, "a,b\n1,2\n3,4\n")
    # A spreadsheet is part of the catalog but not a gcamdata CSV source row.
    _write(extdata / "gcam-china" / "notes.xlsx", "not a real workbook")


@pytest.fixture
def model_env(tmp_path: Path):
    settings = config.AppSettings(gcam_root=str(tmp_path / "model"), data_dir=str(tmp_path / "data"))
    config.PATHS.__init__(settings)
    config.PATHS.ensure()
    db.init_db()
    model_overview._OVERVIEW_CACHE.clear()
    model_overview._MODELTIME_CACHE.clear()

    root = config.PATHS.root
    (root / "exe").mkdir(parents=True, exist_ok=True)
    (root / "exe" / "gcam.exe").write_bytes(b"fake executable, never launched")
    config.PATHS.baseline_xml.mkdir(parents=True, exist_ok=True)
    for name in XML_FILES:
        _write(config.PATHS.baseline_xml / name, "<scenario/>")
    _write(config.PATHS.baseline_xml / "modeltime.xml", MODELTIME)
    _write(config.PATHS.baseline_xml / "modeltime_constant.xml", CONSTANT_MODELTIME)
    _write(root / "exe" / "configuration_china.xml", _config(BASELINE_COMPONENTS))
    _region_csvs(root)
    _write(config.PATHS.policy_dir / "carbon_tax_10_5.xml", "<scenario><world/></scenario>")
    _write(config.PATHS.policy_dir / "forcing_target_4p5.xml", "<scenario><world/></scenario>")
    _write(root / "output" / "queries" / "Main_queries.xml",
           '<queries><queryGroup name="Group"><query title="Q1"/></queryGroup></queries>')
    catalog_svc.build_catalog(force=True)
    model_overview._OVERVIEW_CACHE.clear()
    return {"root": root, "data": tmp_path / "data"}


def _create_profile(name: str, config_text: str) -> str:
    meta = profiles.create_profile(name, config_bytes=config_text.encode("utf-8"))
    model_overview._OVERVIEW_CACHE.clear()
    return meta["id"]


def _ok(client: TestClient, url: str) -> dict:
    response = client.get(url)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    return body["data"]


def test_baseline_overview_counts_actual_files(model_env) -> None:
    data = _ok(TestClient(api.app), "/api/model/overview")

    assert data["regions"] == {
        "provinces": 31, "grids": 6, "basins_china": 22, "global_regions": 32,
    }
    assert data["time"]["base_year"] == 1975
    assert data["time"]["final_calibration_year"] == 2021
    assert data["time"]["base_year"] != data["time"]["final_calibration_year"]
    assert data["time"]["final_year"] == 2100
    assert data["time"]["periods"] == len(data["time"]["period_years"]) == 22
    assert data["time"]["step"] is None
    assert "estimated" not in data["time"]

    components = data["components"]
    assert components["total"] == 5
    assert components["disabled"] == 1
    assert {"group": "climate", "count": 1} not in components["by_group"]
    assert {"group": "气候", "count": 1} in components["by_group"]
    assert {"group": "其他", "count": 1} in components["by_group"]

    assert data["xml"]["total"] == len(XML_FILES) + 2
    assert data["xml"]["bytes"] > 0
    assert data["policy_files"] == 2
    assert data["queries"] == 1

    source = data["source_data"]
    assert source["files"] == 9
    assert source["rows"] == 107
    assert source["classification"] == {
        "keys": 920, "matched": 4, "empty": 4, "excluded": 2, "unmapped": 1,
    }
    by_module = {entry["module"]: entry for entry in source["by_module"]}
    assert by_module["gcam-china"]["label"] == "中国省级"
    assert by_module["gcam-china"]["files"] == 7
    assert by_module["gcam-china"]["rows"] == 73
    assert by_module["common"]["files"] == 2
    assert by_module["common"]["rows"] == 34
    assert "gcam-usa" not in by_module
    assert "tests" not in by_module
    assert sum(entry["files"] for entry in source["by_module"]) == source["files"]
    assert sum(entry["rows"] for entry in source["by_module"]) == source["rows"]
    assert [module["id"] for module in data["modules"]] == list(model_modules.MODULE_IDS)
    by_id = {module["id"]: module for module in data["modules"]}
    assert by_id["resources"]["files"] == 1
    assert by_id["resources"]["rows"] == 2
    assert by_id["electricity"]["files"] == 1
    assert by_id["industry"]["files"] == 1
    assert by_id["aglu"]["files"] == 1
    assert by_id["climate"]["files"] == 0 and by_id["climate"]["xml"] == 1
    assert by_id["policy"]["xml"] == 2


def test_profile_overview_uses_stop_year_overlay_and_disabled_components(model_env) -> None:
    pid = _create_profile("scenario-2050", _config(PROFILE_COMPONENTS, stop_year=2050))
    overlay_dir = profiles.overlay_path(pid, "xml", "hector.xml")
    _write(overlay_dir, "<scenario>" + ("<overlay/>" * 50) + "</scenario>")
    _write(profiles.overlay_path(pid, "data", "gcam-china/province_names_mappings.csv"),
           "province,subregion,grid.region\nAH,A,East China Grid\nBJ,B,North China Grid\n"
           "HK,Hong Kong & Macau,China Southern Power Grid\n")
    _write(profiles.overlay_path(pid, "policy", "local_tax.xml"), "<scenario><world/></scenario>")
    model_overview._OVERVIEW_CACHE.clear()

    client = TestClient(api.app)
    baseline = _ok(client, "/api/model/overview")
    data = _ok(client, f"/api/model/overview?profile_id={pid}")

    assert data["regions"]["provinces"] == 2
    assert data["time"]["periods"] == 12
    assert data["time"]["period_years"][-1] == 2050
    assert data["time"]["final_year"] == 2100
    assert data["time"]["base_year"] == 1975
    assert data["time"]["step"] is None

    assert data["components"]["total"] == 7
    assert data["components"]["disabled"] == 1
    assert {"group": "工业", "count": 1} in data["components"]["by_group"]
    assert {"group": "政策与市场", "count": 1} in data["components"]["by_group"]

    assert data["xml"]["total"] == baseline["xml"]["total"]
    assert data["xml"]["bytes"] > baseline["xml"]["bytes"]
    assert data["policy_files"] == 3


def test_constant_step_modeltime_reports_its_actual_years(model_env) -> None:
    pid = _create_profile("constant-step", _config(PROFILE_COMPONENTS, modeltime="modeltime_constant.xml"))
    data = _ok(TestClient(api.app), f"/api/model/overview?profile_id={pid}")

    assert data["time"]["base_year"] == 2015
    assert data["time"]["final_calibration_year"] == 2021
    assert data["time"]["final_year"] == 2100
    assert data["time"]["step"] == 5
    assert data["time"]["periods"] == 18
    assert data["time"]["period_years"][0] == 2015
    assert data["time"]["period_years"][-1] == 2100


def test_missing_inputs_fall_back_and_are_marked_estimated(tmp_path: Path) -> None:
    settings = config.AppSettings(gcam_root=str(tmp_path / "empty-model"), data_dir=str(tmp_path / "empty-data"))
    config.PATHS.__init__(settings)
    config.PATHS.ensure()
    db.init_db()
    model_overview._OVERVIEW_CACHE.clear()
    model_overview._MODELTIME_CACHE.clear()

    data = _ok(TestClient(api.app), "/api/model/overview")

    assert data["regions"]["estimated"] is True
    assert data["regions"]["provinces"] == 31
    assert data["regions"]["grids"] == 6
    assert data["regions"]["basins_china"] == 22
    assert data["regions"]["global_regions"] == 32
    assert data["time"]["estimated"] is True
    assert data["time"]["base_year"] == 1975
    assert data["time"]["final_calibration_year"] == 2021
    assert data["time"]["periods"] == 22
    assert data["components"]["total"] == 0
    assert data["xml"] == {"total": 0, "bytes": 0}
    assert data["policy_files"] == 0
    assert data["source_data"]["files"] == 0
    assert all(module["files"] == 0 and module["rows"] == 0 for module in data["modules"])


def test_module_cards_match_catalog_classification(model_env) -> None:
    catalog = catalog_svc.build_catalog()
    data = _ok(TestClient(api.app), "/api/model/overview")

    for module in data["modules"]:
        expected = [
            item for item in catalog["files"]
            if model_modules.classify_source_file(str(item.get("path") or "")) == module["id"]
        ]
        assert module["files"] == len(expected), module["id"]
        assert module["rows"] == sum(int(item.get("rows") or 0) for item in expected), module["id"]

    matched = sum(module["files"] for module in data["modules"])
    assert matched == data["source_data"]["classification"]["matched"] == 4
    assert data["source_data"]["classification"]["keys"] == 920

    china_files = [
        item for item in _csv_files(catalog)
        if model_modules.source_classification(str(item.get("path") or ""))[0] != "excluded"
    ]
    assert data["source_data"]["files"] == len(china_files)
    assert data["source_data"]["rows"] == sum(int(item.get("rows") or 0) for item in china_files)
    assert sum(entry["files"] for entry in data["source_data"]["by_module"]) == len(china_files)

    for item in catalog["files"]:
        if str(item.get("path") or "").startswith(("gcam-usa/", "tests/")):
            assert item.get("module_id") is None
        if item.get("module_id"):
            assert item["module_id"] == model_modules.classify_source_file(item["path"])


def test_compressed_csv_source_is_counted_and_classified(model_env) -> None:
    client = TestClient(api.app)
    target = config.PATHS.extdata / "aglu" / "FAO" / "GCAMFAOSTAT_AnimalStock.csv.gz"
    target.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(target, "wt", encoding="utf-8", newline="") as handle:
        handle.write(
            "# Title: FAO animal stock\n"
            "# Units: Head\n"
            "# -------------\n"
            "area,item,year,value\n"
            "CN,meat,2020,10\n"
            "CN,milk,2021,20\n"
        )

    catalog = _ok(client, "/api/catalog")
    item = next(
        entry for entry in catalog["files"]
        if entry["path"] == "aglu/FAO/GCAMFAOSTAT_AnimalStock.csv.gz"
    )
    assert item["file_type"] == "csv"
    assert item["module_id"] == "aglu"
    assert item["rows"] == 2
    assert item["long_format"] is True

    data = _ok(client, "/api/model/overview")
    assert data["source_data"]["files"] == 10
    assert data["source_data"]["rows"] == 109
    aglu = next(module for module in data["modules"] if module["id"] == "aglu")
    assert aglu["files"] == 2 and aglu["rows"] == 4


def test_similar_first_segment_is_not_excluded(model_env) -> None:
    extdata = config.PATHS.extdata
    for relative in ("gcam-usage/foo.csv", "tests_data/foo.csv"):
        _write(extdata / relative, "a,b\n1,2\n3,4\n")

    client = TestClient(api.app)
    catalog = _ok(client, "/api/catalog")
    for relative in ("gcam-usage/foo.csv", "tests_data/foo.csv"):
        item = next(entry for entry in catalog["files"] if entry["path"] == relative)
        assert item["module_id"] is None

    data = _ok(client, "/api/model/overview")
    assert data["source_data"]["files"] == 11
    assert data["source_data"]["rows"] == 111
    assert data["source_data"]["classification"]["excluded"] == 2
    by_module = {entry["module"]: entry for entry in data["source_data"]["by_module"]}
    assert by_module["gcam-usage"]["files"] == 1
    assert by_module["tests_data"]["files"] == 1


def test_excluded_directory_rows_are_diagnosed_not_summed(model_env) -> None:
    catalog = _ok(TestClient(api.app), "/api/catalog")
    excluded = [
        item for item in _csv_files(catalog)
        if str(item.get("path") or "").startswith(("gcam-usa/", "tests/"))
    ]
    assert len(excluded) == 2
    assert sum(int(item.get("rows") or 0) for item in excluded) == 4

    source = _ok(TestClient(api.app), "/api/model/overview")["source_data"]
    assert source["classification"]["excluded"] == 2
    assert source["files"] == len(_csv_files(catalog)) - 2
    assert source["rows"] == _csv_rows(catalog) - 4
    assert sum(entry["rows"] for entry in source["by_module"]) == source["rows"]


def test_old_catalog_cache_is_rebuilt_with_new_fields(model_env) -> None:
    old = {
        "gcam_root": str(config.PATHS.root),
        "files": [],
        "xml": [],
        "queries": [],
        "modules": [],
        "stats": {"files": 0, "xml": 0, "queries": 0},
    }
    (config.PATHS.cache / "catalog.json").write_text(json.dumps(old), encoding="utf-8")

    rebuilt = catalog_svc.build_catalog()

    assert rebuilt["schema"] == catalog_svc.CACHE_SCHEMA
    assert len(rebuilt["files"]) == 12
    assert any(item.get("file_type") == "xlsx" for item in rebuilt["files"])
    assert any(item.get("module_id") == "resources" for item in rebuilt["files"])


def test_cache_is_per_profile_and_invalidates_on_overlay_change(model_env) -> None:
    first = _create_profile("scenario-a", _config(PROFILE_COMPONENTS, stop_year=2050))
    second = _create_profile("scenario-b", _config(PROFILE_COMPONENTS, stop_year=-1))
    client = TestClient(api.app)

    assert _ok(client, f"/api/model/overview?profile_id={first}")["time"]["periods"] == 12
    assert _ok(client, f"/api/model/overview?profile_id={second}")["time"]["periods"] == 22
    assert _ok(client, f"/api/model/overview?profile_id={first}")["time"]["periods"] == 12

    before = _ok(client, f"/api/model/overview?profile_id={first}")["xml"]["bytes"]
    _write(profiles.overlay_path(first, "xml", "hector.xml"),
           "<scenario>" + ("<changed/>" * 200) + "</scenario>")
    after = _ok(client, f"/api/model/overview?profile_id={first}")["xml"]["bytes"]
    assert after > before


def test_api_profile_errors_and_lan_read_access(model_env) -> None:
    pid = _create_profile("readable", _config(PROFILE_COMPONENTS))
    meta = profiles.load_profile(pid)

    local = TestClient(api.app)
    assert _ok(local, f"/api/model/overview?profile_id={meta['name']}")["time"]["periods"] == 22

    unknown = local.get("/api/model/overview?profile_id=does-not-exist")
    assert unknown.status_code == 404
    assert "Profile not found" in unknown.json()["detail"]

    invalid = local.get("/api/model/overview?profile_id=bad/id")
    assert invalid.status_code == 400
    assert "Profile id" in invalid.json()["detail"]

    remote = TestClient(api.app, client=("203.0.113.10", 50000))
    assert _ok(remote, "/api/model/overview")["regions"]["provinces"] == 31


# ---------------------------------------------------------------------------
# Regressions: unreadable modeltime must still respect the profile's stop
# settings, and real extdata changes must surface without force=true.
# ---------------------------------------------------------------------------

def _break_modeltime() -> None:
    _write(config.PATHS.baseline_xml / "modeltime.xml", "this is not modeltime XML")


def _csv_files(catalog: dict) -> list[dict]:
    return [item for item in catalog["files"] if item.get("file_type") == "csv"]


def _csv_rows(catalog: dict) -> int:
    return sum(int(item.get("rows") or 0) for item in _csv_files(catalog))


def test_broken_modeltime_falls_back_to_defaults_truncated_by_stop_year(model_env) -> None:
    _break_modeltime()
    pid = _create_profile("broken-2050", _config(PROFILE_COMPONENTS, stop_year=2050))

    time = _ok(TestClient(api.app), f"/api/model/overview?profile_id={pid}")["time"]

    assert time["estimated"] is True
    assert time["periods"] == len(time["period_years"]) == 12
    assert time["period_years"][0] == 1975
    assert time["period_years"][-1] == 2050
    assert time["base_year"] == 1975
    assert time["final_calibration_year"] == 2021
    assert time["final_year"] == 2100
    assert time["step"] is None


def test_missing_modeltime_file_uses_the_same_truncated_default_horizon(model_env) -> None:
    (config.PATHS.baseline_xml / "modeltime.xml").unlink()
    pid = _create_profile("missing-2050", _config(PROFILE_COMPONENTS, stop_year=2050))

    time = _ok(TestClient(api.app), f"/api/model/overview?profile_id={pid}")["time"]

    assert time["estimated"] is True
    assert time["periods"] == 12
    assert time["period_years"][-1] == 2050


def test_broken_modeltime_stop_period_only_and_combined_limits(model_env) -> None:
    _break_modeltime()
    client = TestClient(api.app)

    only_period = _create_profile("stop-period", _config(PROFILE_COMPONENTS, stop_period=5))
    time = _ok(client, f"/api/model/overview?profile_id={only_period}")["time"]
    assert time["estimated"] is True
    assert time["period_years"] == [1975, 1990, 2005, 2010, 2015, 2021]
    assert time["periods"] == 6

    combined = _create_profile("stop-both", _config(PROFILE_COMPONENTS, stop_year=2040, stop_period=10))
    time = _ok(client, f"/api/model/overview?profile_id={combined}")["time"]
    assert time["estimated"] is True
    assert time["periods"] == 10
    assert time["period_years"][-1] == 2040


def test_broken_modeltime_empty_effective_window_is_not_reported_as_full(model_env) -> None:
    _break_modeltime()
    pid = _create_profile("stop-empty", _config(PROFILE_COMPONENTS, stop_year=1900))

    time = _ok(TestClient(api.app), f"/api/model/overview?profile_id={pid}")["time"]

    assert time["estimated"] is True
    assert time["periods"] == 0
    assert time["period_years"] == []
    assert time["base_year"] == 1975
    assert time["final_year"] == 2100


def test_broken_modeltime_target_search_keeps_the_full_horizon(model_env) -> None:
    _break_modeltime()
    pid = _create_profile(
        "broken-target", _config(PROFILE_COMPONENTS, stop_year=2050, find_path="1"),
    )

    time = _ok(TestClient(api.app), f"/api/model/overview?profile_id={pid}")["time"]

    assert time["estimated"] is True
    assert time["periods"] == 22
    assert time["period_years"][-1] == 2100


def test_catalog_reflects_real_csv_edits_additions_and_removals(model_env) -> None:
    client = TestClient(api.app)
    extdata = config.PATHS.extdata
    target = extdata / "gcam-china" / "A23.elecS_subsector_shrwt.csv"

    initial = _ok(client, "/api/catalog")
    assert initial["stats"]["files"] == 12
    assert len(_csv_files(initial)) == 11
    assert _csv_rows(initial) == 111

    with target.open("a", encoding="utf-8", newline="") as handle:
        handle.write("5,6\n")

    changed = _ok(client, "/api/catalog")
    assert changed["stats"]["files"] == 12
    assert len(_csv_files(changed)) == 11
    assert _csv_rows(changed) == 112
    a23 = next(item for item in changed["files"] if item["path"] == "gcam-china/A23.elecS_subsector_shrwt.csv")
    assert a23["rows"] == 3
    overview = _ok(client, "/api/model/overview")
    assert overview["source_data"]["rows"] == 108
    electricity = next(module for module in overview["modules"] if module["id"] == "electricity")
    assert electricity["files"] == 1 and electricity["rows"] == 3

    (extdata / "common" / "not_in_table.csv").unlink()
    removed = _ok(client, "/api/catalog")
    assert removed["stats"]["files"] == 11
    assert _csv_rows(removed) == 110
    assert _ok(client, "/api/model/overview")["source_data"]["files"] == 8

    _write(extdata / "gcam-china" / "A11.added_resource.csv", "a,b\n1,2\n")
    added = _ok(client, "/api/catalog")
    assert added["stats"]["files"] == 12
    assert _csv_rows(added) == 111
    by_path = {item["path"]: item for item in added["files"]}
    assert by_path["gcam-china/A11.added_resource.csv"]["module_id"] is None
    overview = _ok(client, "/api/model/overview")
    assert overview["source_data"]["files"] == 9
    assert overview["source_data"]["classification"]["unmapped"] == 1


def test_catalog_hot_reads_and_restart_reuse_the_incremental_cache(model_env, monkeypatch) -> None:
    client = TestClient(api.app)
    target = config.PATHS.extdata / "gcam-china" / "A23.elecS_subsector_shrwt.csv"
    calls: list[str] = []
    original = csv_engine.file_info

    def counting(path):
        calls.append(str(path))
        return original(path)

    monkeypatch.setattr(csv_engine, "file_info", counting)

    calls.clear()
    first = _ok(client, "/api/catalog")
    assert calls == []
    assert _ok(client, "/api/catalog")["stats"] == first["stats"]
    assert calls == []

    with target.open("a", encoding="utf-8", newline="") as handle:
        handle.write("7,8\n")
    calls.clear()
    updated = _ok(client, "/api/catalog")
    assert [Path(path).name for path in calls] == [target.name]
    assert _csv_rows(updated) == 112

    # Simulate a process restart: only the persisted cache remains.
    catalog_svc._MEMORY_CATALOG.clear()
    calls.clear()
    restarted = _ok(client, "/api/catalog")
    assert calls == []
    assert _csv_rows(restarted) == 112

    stat = target.stat()
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    catalog_svc._MEMORY_CATALOG.clear()
    calls.clear()
    touched = _ok(client, "/api/catalog")
    assert [Path(path).name for path in calls] == [target.name]
    assert _csv_rows(touched) == 112


# Before the mapping table gained 11 entries these compressed sources fell
# through to ``module_id: null`` in the on-disk catalog cache.  A schema-3
# upgrade must repair them without re-reading (or re-decompressing) the CSVs.
UPGRADE_SOURCES = (
    ("aglu/FAO/GCAMFAOSTAT_AnimalStock.csv.gz", "aglu"),
    ("aglu/FAO/GCAMFAOSTAT_BiTrade.csv.gz", "aglu"),
    ("aglu/FAO/GCAMFAOSTAT_FBSH_CB.csv.gz", "aglu"),
    ("aglu/FAO/GCAMFAOSTAT_FodderProdArea.csv.gz", "aglu"),
    ("aglu/FAO/GCAMFAOSTAT_MacroNutrientRate.csv.gz", "aglu"),
    ("aglu/FAO/GCAMFAOSTAT_NonFodderProdArea.csv.gz", "aglu"),
    ("aglu/FAO/GCAMFAOSTAT_ProdPrice.csv.gz", "aglu"),
    ("aglu/FAO/GCAMFAOSTAT_SUA.csv.gz", "aglu"),
    ("emissions/EPA/EPA_2019_MACC_raw.csv.gz", "emissions"),
    ("emissions/EPA/EPA_2019_raw.csv.gz", "emissions"),
    ("socioeconomics/SSP/SSP_database_2024.csv.gz", "socio"),
)
OLD_NON_NULL = ("gcam-china/A10.renewable_resource_delete.csv", "resources")


def _write_gz_source(relative: str) -> None:
    path = config.PATHS.extdata / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8", newline="") as handle:
        handle.write(
            "# Title: upgrade fixture\n"
            "# Units: count\n"
            "# -------------\n"
            "a,b\n"
            "1,2\n"
            "3,4\n"
        )


def _seed_previous_version_catalog() -> None:
    """Persist the real cache shape with pre-upgrade module ids, then restart."""
    stale = copy.deepcopy(catalog_svc.build_catalog(force=True))
    by_path = {item["path"]: item for item in stale["files"]}
    for relative, _ in UPGRADE_SOURCES:
        by_path[relative]["module_id"] = None
    by_path[OLD_NON_NULL[0]]["module_id"] = OLD_NON_NULL[1]
    (config.PATHS.cache / "catalog.json").write_text(
        json.dumps(stale, ensure_ascii=False), encoding="utf-8",
    )
    catalog_svc._MEMORY_CATALOG.clear()
    model_overview._OVERVIEW_CACHE.clear()


def _csv_items(items: list[dict]) -> list[dict]:
    return [item for item in items if item.get("file_type") == "csv"]


@pytest.mark.parametrize("first", ["catalog", "overview"])
def test_upgrade_repairs_stale_module_ids_without_reparsing(model_env, monkeypatch, first) -> None:
    for relative, _ in UPGRADE_SOURCES:
        _write_gz_source(relative)
    _seed_previous_version_catalog()

    calls: list[str] = []
    original = csv_engine.file_info

    def counting(path):
        calls.append(str(path))
        return original(path)

    monkeypatch.setattr(csv_engine, "file_info", counting)
    client = TestClient(api.app)

    # Either entry point must repair the cache; whichever runs first writes it.
    if first == "catalog":
        first_files = _ok(client, "/api/catalog/files")
        assert {item["path"]: item for item in first_files}[UPGRADE_SOURCES[0][0]]["module_id"] == "aglu"
    else:
        first_overview = _ok(client, "/api/model/overview")
        assert {module["id"]: module for module in first_overview["modules"]}["aglu"]["files"] >= 8

    files = _ok(client, "/api/catalog/files")
    overview = _ok(client, "/api/model/overview")

    by_path = {item["path"]: item for item in files}
    for relative, module in UPGRADE_SOURCES:
        item = by_path[relative]
        assert item["module_id"] == module, relative
        # The cached parse is reused: rows/columns survive unchanged.
        assert item["rows"] == 2, relative
        assert item["columns"] == ["a", "b"], relative
    assert by_path[OLD_NON_NULL[0]]["module_id"] == OLD_NON_NULL[1]

    cards = {module["id"]: module for module in overview["modules"]}
    csv_items = _csv_items(files)
    for module in model_modules.MODULE_IDS:
        expected = [item for item in csv_items if item.get("module_id") == module]
        assert cards[module]["files"] == len(expected), module
        assert cards[module]["rows"] == sum(int(item.get("rows") or 0) for item in expected), module

    china = [
        item for item in csv_items
        if model_modules.source_classification(str(item.get("path") or ""))[0] != "excluded"
    ]
    source = overview["source_data"]
    assert source["files"] == len(china)
    assert source["rows"] == sum(int(item.get("rows") or 0) for item in china)
    assert sum(entry["files"] for entry in source["by_module"]) == source["files"]
    assert sum(entry["rows"] for entry in source["by_module"]) == source["rows"]

    persisted = json.loads((config.PATHS.cache / "catalog.json").read_text(encoding="utf-8"))
    persisted_by_path = {item["path"]: item for item in persisted["files"]}
    for relative, module in UPGRADE_SOURCES:
        assert persisted_by_path[relative]["module_id"] == module, relative

    # Classification-only repair must never reopen the source files.
    assert calls == []

    # A second restart reads the repaired cache and stays consistent.
    catalog_svc._MEMORY_CATALOG.clear()
    calls.clear()
    restarted = {item["path"]: item for item in _ok(client, "/api/catalog/files")}
    for relative, module in UPGRADE_SOURCES:
        assert restarted[relative]["module_id"] == module, relative
    assert calls == []


def test_catalog_cache_is_keyed_by_model_root(model_env, tmp_path: Path) -> None:
    client = TestClient(api.app)
    assert _ok(client, "/api/catalog")["stats"]["files"] == 12

    other_root = tmp_path / "other-model"
    other_data = tmp_path / "other-data"
    other_root.mkdir(parents=True, exist_ok=True)
    config.PATHS.__init__(config.AppSettings(gcam_root=str(other_root), data_dir=str(other_data)))
    config.PATHS.ensure()
    try:
        assert _ok(client, "/api/catalog")["stats"]["files"] == 0
    finally:
        config.PATHS.__init__(
            config.AppSettings(gcam_root=str(model_env["root"]), data_dir=str(model_env["data"]))
        )
        config.PATHS.ensure()

    assert _ok(client, "/api/catalog")["stats"]["files"] == 12


def test_profile_overlay_does_not_leak_into_the_baseline_catalog(model_env) -> None:
    pid = _create_profile("catalog-isolation", _config(PROFILE_COMPONENTS, stop_year=2050))
    client = TestClient(api.app)
    before = _ok(client, "/api/catalog")["stats"]
    baseline_source = _ok(client, "/api/model/overview")["source_data"]["files"]

    _write(
        profiles.overlay_path(pid, "data", "gcam-china/A23.elecS_subsector_shrwt.csv"),
        "a,b\n" + "".join(f"{index},{index}\n" for index in range(50)),
    )
    model_overview._OVERVIEW_CACHE.clear()

    assert _ok(client, "/api/catalog")["stats"] == before
    profile_data = _ok(client, f"/api/model/overview?profile_id={pid}")
    assert profile_data["time"]["periods"] == 12
    assert profile_data["source_data"]["files"] == baseline_source
