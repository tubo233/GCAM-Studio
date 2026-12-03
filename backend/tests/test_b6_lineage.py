from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import api, config
from backend.app.services import model_lineage

SOURCE = """\
module_elec_segments_xml <- function(command, ...) {
  if(command == driver.DECLARE_INPUTS) {
    return(c("L1.foo", "L2.bar", "L3.loop"))
  } else if(command == driver.DECLARE_OUTPUTS) {
    return(c(XML = "elec_segments_CHINA.xml", XML = "elec_segments_CHINA_nointerp.xml"))
  } else if(command == driver.MAKE) {
  }
}

module_L1.foo <- function(command, ...) {
  if(command == driver.DECLARE_INPUTS) {
    return(c(FILE = "gcam-china/a"))
  } else if(command == driver.DECLARE_OUTPUTS) {
    return(c("L1.foo"))
  }
}

module_L2.bar <- function(command, ...) {
  if(command == driver.DECLARE_INPUTS) {
    return(c(FILE = "gcam-china/b", "L1.foo"))
  } else if(command == driver.DECLARE_OUTPUTS) {
    return(c("L2.bar"))
  }
}

module_L3.loop <- function(command, ...) {
  if(command == driver.DECLARE_INPUTS) {
    return(c("L4.loop"))
  } else if(command == driver.DECLARE_OUTPUTS) {
    return(c("L3.loop"))
  }
}

module_L4.loop <- function(command, ...) {
  if(command == driver.DECLARE_INPUTS) {
    return(c(FILE = "gcam-china/c", "L3.loop"))
  } else if(command == driver.DECLARE_OUTPUTS) {
    return(c("L4.loop"))
  }
}
"""

MISSING_SOURCE = """\
module_missing_xml <- function(command, ...) {
  if(command == driver.DECLARE_INPUTS) {
    return(c("L99.nowhere"))
  } else if(command == driver.DECLARE_OUTPUTS) {
    return(c(XML = "missing.xml"))
  }
}
"""

LATER_SOURCE = """\
module_later_xml <- function(command, ...) {
  if(command == driver.DECLARE_INPUTS) {
    return(c("L8.later_table"))
  } else if(command == driver.DECLARE_OUTPUTS) {
    return(c(XML = "later.xml"))
  }
}

module_L8.later_table <- function(command, ...) {
  if(command == driver.DECLARE_INPUTS) {
    return(c(FILE = "gcam-china/later"))
  } else if(command == driver.DECLARE_OUTPUTS) {
    return(c("L8.later_table"))
  }
}
"""

PARTIAL_SOURCE = """\
module_partial_xml <- function(command, ...) {
  if(command == driver.DECLARE_INPUTS) {
    return(c("L9.partial_table"))
  } else if(command == driver.DECLARE_OUTPUTS) {
    return(c(XML = "partial.xml"))
  }
}

module_L9.partial_table <- function(command, ...) {
  if(command == driver.DECLARE_INPUTS) {
    return(c(FILE = "gcam-china/a", FILE = "gcam-china/later"))
  } else if(command == driver.DECLARE_OUTPUTS) {
    return(c("L9.partial_table"))
  }
}
"""

CATALOG_TYPES_SOURCE = """\
module_catalog_types_xml <- function(command, ...) {
  if(command == driver.DECLARE_INPUTS) {
    return(c("L7.catalog_table"))
  } else if(command == driver.DECLARE_OUTPUTS) {
    return(c(XML = "catalog_types.xml"))
  }
}

module_L7.catalog_table <- function(command, ...) {
  if(command == driver.DECLARE_INPUTS) {
    return(c(FILE = "gcam-china/notes.txt", FILE = "gcam-china/table",
             FILE = "gcam-china/zipped.csv.gz",
             FILE = "input/gcamdata/xml/catalog_note.xml"))
  } else if(command == driver.DECLARE_OUTPUTS) {
    return(c("L7.catalog_table"))
  }
}
"""


def _reset_paths(root: Path, data: Path) -> None:
    settings = config.AppSettings(gcam_root=str(root), data_dir=str(data))
    config.PATHS.__init__(settings)
    config.PATHS.ensure()


@pytest.fixture
def model(tmp_path):
    old = dict(vars(config.PATHS))
    root = tmp_path / "model"
    _reset_paths(root, tmp_path / "data")
    rdir = config.PATHS.gcamdata / "R"
    rdir.mkdir(parents=True)
    extdata = config.PATHS.extdata / "gcam-china"
    extdata.mkdir(parents=True)
    (rdir / "chunks.R").write_text(SOURCE, encoding="utf-8")
    (extdata / "a.csv").write_text("year,value\n2025,1\n", encoding="utf-8")
    (extdata / "b.csv").write_text("year,value\n2025,2\n", encoding="utf-8")
    (extdata / "c.csv").write_text("year,value\n2025,3\n", encoding="utf-8")
    try:
        yield root
    finally:
        vars(config.PATHS).clear()
        vars(config.PATHS).update(old)


def _get(xml: str, host: str = "127.0.0.1") -> dict:
    client = TestClient(api.app, base_url="http://127.0.0.1", client=(host, 50000))
    response = client.get("/api/model/lineage", params={"xml": xml})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_lineage_resolves_transitive_inputs_and_deduplicates(model):
    data = _get("elec_segments_CHINA.xml")
    assert data["available"] is True
    assert data["chunk"] == "module_elec_segments_xml"
    assert data["inputs"] == [
        {"path": "gcam-china/a.csv", "in_catalog": True},
        {"path": "gcam-china/b.csv", "in_catalog": True},
        {"path": "gcam-china/c.csv", "in_catalog": True},
    ]


def test_lineage_is_lan_readable(model):
    assert _get("elec_segments_CHINA.xml", host="203.0.113.10")["available"] is True


def test_lineage_reports_missing_mapping_instead_of_500(model):
    (config.PATHS.gcamdata / "R" / "missing.R").write_text(MISSING_SOURCE, encoding="utf-8")
    data = _get("missing.xml")
    assert data["available"] is False
    assert "缺失中间数据映射" in data["reason"]
    assert "L99.nowhere" in data["reason"]


def test_lineage_reports_missing_r_sources(tmp_path):
    old = dict(vars(config.PATHS))
    _reset_paths(tmp_path / "empty-model", tmp_path / "empty-data")
    try:
        data = _get("anything.xml")
        assert data["available"] is False
        assert "R 源码目录" in data["reason"]
    finally:
        vars(config.PATHS).clear()
        vars(config.PATHS).update(old)


def test_lineage_invalid_xml_argument_is_a_normal_response(model):
    assert _get("")["available"] is False
    assert _get("../not-an-xml.txt")["available"] is False


def test_cache_is_written_and_r_source_change_invalidates_it(model):
    first = _get("elec_segments_CHINA.xml")
    assert first["available"] is True
    cache = config.PATHS.cache / "lineage"
    assert (cache / "_index.json").is_file()
    assert list(cache.glob("*.json"))

    rdir = config.PATHS.gcamdata / "R"
    (config.PATHS.extdata / "gcam-china" / "a2.csv").write_text("year,value\n2025,9\n", encoding="utf-8")
    text = (rdir / "chunks.R").read_text(encoding="utf-8")
    text = text.replace('FILE = "gcam-china/a"', 'FILE = "gcam-china/a2"')
    (rdir / "chunks.R").write_text(text, encoding="utf-8")

    second = _get("elec_segments_CHINA.xml")
    paths = [item["path"] for item in second["inputs"]]
    assert "gcam-china/a2.csv" in paths
    assert "gcam-china/a.csv" not in paths


def test_corrupt_cache_is_rebuilt(model):
    assert _get("elec_segments_CHINA.xml")["available"] is True
    cache = config.PATHS.cache / "lineage"
    for path in cache.glob("*.json"):
        path.write_text("{", encoding="utf-8")
    model_lineage._INDEX_MEMO.clear()
    data = _get("elec_segments_CHINA.xml")
    assert data["available"] is True
    for path in cache.glob("*.json"):
        json.loads(path.read_text(encoding="utf-8"))


def test_extdata_change_invalidates_query_entry(model):
    assert _get("elec_segments_CHINA.xml")["available"] is True
    cache = config.PATHS.cache / "lineage"
    entry = next(path for path in cache.glob("*.json") if path.name != "_index.json")
    before = json.loads(entry.read_text(encoding="utf-8"))
    csv = config.PATHS.extdata / "gcam-china" / "a.csv"
    csv.write_text("year,value\n2025,1\n2026,2\n", encoding="utf-8")
    assert _get("elec_segments_CHINA.xml")["available"] is True
    after = json.loads(entry.read_text(encoding="utf-8"))
    old = next(item for item in before["sources"] if item["path"].endswith("a.csv"))
    new = next(item for item in after["sources"] if item["path"].endswith("a.csv"))
    assert (new["mtime_ns"], new["size"]) != (old["mtime_ns"], old["size"])


def test_model_switch_does_not_reuse_other_roots_cache(tmp_path, model):
    assert _get("elec_segments_CHINA.xml")["available"] is True
    other_root = tmp_path / "other-model"
    _reset_paths(other_root, tmp_path / "other-data")
    rdir = config.PATHS.gcamdata / "R"
    rdir.mkdir(parents=True)
    extdata = config.PATHS.extdata / "gcam-china"
    extdata.mkdir(parents=True)
    (rdir / "chunks.R").write_text(SOURCE.replace("gcam-china/a", "gcam-china/other"), encoding="utf-8")
    (extdata / "other.csv").write_text("year,value\n2025,4\n", encoding="utf-8")
    (extdata / "b.csv").write_text("year,value\n2025,2\n", encoding="utf-8")
    (extdata / "c.csv").write_text("year,value\n2025,3\n", encoding="utf-8")
    data = _get("elec_segments_CHINA.xml")
    assert "gcam-china/other.csv" in [item["path"] for item in data["inputs"]]


def test_concurrent_requests_leave_valid_cache_files(model):
    def run(_index: int) -> dict:
        return _get("elec_segments_CHINA.xml")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(run, range(16)))
    assert all(item["available"] is True for item in results)
    for path in (config.PATHS.cache / "lineage").glob("*.json"):
        json.loads(path.read_text(encoding="utf-8"))


def _add_source(name: str, text: str) -> None:
    (config.PATHS.gcamdata / "R" / name).write_text(text, encoding="utf-8")


def _extdata(name: str, text: str = "year,value\n2025,1\n") -> None:
    (config.PATHS.extdata / "gcam-china" / name).write_text(text, encoding="utf-8")


def test_declared_file_created_after_the_first_miss_invalidates_cache(model):
    _add_source("later.R", LATER_SOURCE)
    first = _get("later.xml")
    assert first["available"] is False
    assert "缺失源文件" in first["reason"]
    assert "gcam-china/later" in first["reason"]

    # Restart-like: drop in-memory state only; the R sources are unchanged.
    model_lineage._INDEX_MEMO.clear()
    assert _get("later.xml")["available"] is False

    _extdata("later.csv")
    model_lineage._INDEX_MEMO.clear()
    second = _get("later.xml")
    assert second["available"] is True
    assert second["inputs"] == [{"path": "gcam-china/later.csv", "in_catalog": True}]

    entry = next(path for path in (config.PATHS.cache / "lineage").glob("*.json") if path.name != "_index.json")
    assert json.loads(entry.read_text(encoding="utf-8"))["missing"] == []


def test_partially_resolved_inputs_include_a_file_added_later(model):
    _add_source("partial.R", PARTIAL_SOURCE)
    first = _get("partial.xml")
    assert first["available"] is True
    assert [item["path"] for item in first["inputs"]] == ["gcam-china/a.csv"]

    _extdata("later.csv")
    model_lineage._INDEX_MEMO.clear()
    second = _get("partial.xml")
    assert {item["path"] for item in second["inputs"]} == {
        "gcam-china/a.csv", "gcam-china/later.csv",
    }
    assert all(item["in_catalog"] is True for item in second["inputs"])


def test_in_catalog_matches_the_catalog_supported_file_types(model):
    _add_source("catalog_types.R", CATALOG_TYPES_SOURCE)
    _extdata("notes.txt", "not a catalog file\n")
    _extdata("table.csv")
    _extdata("zipped.csv.gz", "compressed\n")
    config.PATHS.baseline_xml.mkdir(parents=True, exist_ok=True)
    (config.PATHS.baseline_xml / "catalog_note.xml").write_text("<scenario/>", encoding="utf-8")

    data = _get("catalog_types.xml")
    assert data["available"] is True
    by_path = {item["path"]: item["in_catalog"] for item in data["inputs"]}
    assert by_path == {
        "gcam-china/notes.txt": False,
        "gcam-china/table.csv": True,
        "gcam-china/zipped.csv.gz": True,
        "input/gcamdata/xml/catalog_note.xml": True,
    }


def test_wrong_shaped_index_is_rebuilt_instead_of_500(model):
    assert _get("elec_segments_CHINA.xml")["available"] is True
    index_path = config.PATHS.cache / "lineage" / "_index.json"

    index_path.write_text("[]", encoding="utf-8")
    model_lineage._INDEX_MEMO.clear()
    data = _get("elec_segments_CHINA.xml")
    assert data["available"] is True
    rebuilt = json.loads(index_path.read_text(encoding="utf-8"))
    assert isinstance(rebuilt, dict)
    assert rebuilt["version"] == model_lineage.INDEX_VERSION

    index_path.write_text("null", encoding="utf-8")
    model_lineage._INDEX_MEMO.clear()
    assert _get("elec_segments_CHINA.xml")["available"] is True
    assert isinstance(json.loads(index_path.read_text(encoding="utf-8")), dict)

    rebuilt = json.loads(index_path.read_text(encoding="utf-8"))
    rebuilt["chunks"] = []
    index_path.write_text(json.dumps(rebuilt), encoding="utf-8")
    model_lineage._INDEX_MEMO.clear()
    assert _get("elec_segments_CHINA.xml")["available"] is True
    assert isinstance(json.loads(index_path.read_text(encoding="utf-8"))["chunks"], dict)

    stale = json.loads(index_path.read_text(encoding="utf-8"))
    stale["version"] = model_lineage.INDEX_VERSION - 1
    index_path.write_text(json.dumps(stale), encoding="utf-8")
    model_lineage._INDEX_MEMO.clear()
    assert _get("elec_segments_CHINA.xml")["available"] is True
    assert json.loads(index_path.read_text(encoding="utf-8"))["version"] == model_lineage.INDEX_VERSION


def test_normal_cache_hit_does_not_reanalyse(model, monkeypatch):
    first = _get("elec_segments_CHINA.xml")
    assert first["available"] is True

    def fail(*_args, **_kwargs):
        raise AssertionError("a valid normal cache entry should be reused")

    monkeypatch.setattr(model_lineage, "_analyse", fail)
    assert _get("elec_segments_CHINA.xml") == first


def test_wrong_shaped_result_entry_is_rebuilt(model):
    assert _get("elec_segments_CHINA.xml")["available"] is True
    entry = next(path for path in (config.PATHS.cache / "lineage").glob("*.json") if path.name != "_index.json")
    payload = json.loads(entry.read_text(encoding="utf-8"))
    payload["result"] = []
    entry.write_text(json.dumps(payload), encoding="utf-8")

    data = _get("elec_segments_CHINA.xml")
    assert data["available"] is True
    rebuilt = json.loads(entry.read_text(encoding="utf-8"))
    assert isinstance(rebuilt["result"], dict)
    assert rebuilt["result"]["available"] is True
