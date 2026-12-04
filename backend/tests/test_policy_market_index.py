"""Unit tests for the persistent per-file policy/market index."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from backend.app import config
from backend.app.services import policy_market_index as pm_index


@pytest.fixture
def index_env(tmp_path: Path):
    settings = config.AppSettings(
        gcam_root=str(tmp_path / "model"),
        data_dir=str(tmp_path / "data-a"),
    )
    old = dict(vars(config.PATHS))
    config.PATHS.__init__(settings)
    config.PATHS.ensure()
    pm_index.clear_memory_cache()
    pm_index.reset_stats()
    try:
        yield tmp_path
    finally:
        pm_index.clear_memory_cache()
        vars(config.PATHS).clear()
        vars(config.PATHS).update(old)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_section_persists_across_process_restart(index_env: Path):
    source = _write(index_env / "model" / "a.xml", "<scenario>one</scenario>")
    calls: list[str] = []

    def compute(path: Path):
        calls.append(str(path))
        return {"text": path.read_text(encoding="utf-8")}

    assert pm_index.get_section(source, "demo", compute) == {"text": "<scenario>one</scenario>"}
    assert pm_index.get_section(source, "demo", compute) == {"text": "<scenario>one</scenario>"}
    assert len(calls) == 1

    # Simulated new process: no in-memory state, the disk record remains.
    pm_index.clear_memory_cache()
    assert pm_index.get_section(source, "demo", compute) == {"text": "<scenario>one</scenario>"}
    assert len(calls) == 1

    record = json.loads(pm_index.index_file(source).read_text(encoding="utf-8"))
    assert record["version"] == pm_index.FORMAT_VERSION
    assert record["path"] == pm_index.canonical_path(source)
    stat = source.stat()
    assert record["size"] == stat.st_size
    assert record["mtime_ns"] == stat.st_mtime_ns
    assert record["sections"]["demo"] == {"text": "<scenario>one</scenario>"}
    assert pm_index.stats()["disk_hits"] > 0


def test_changed_file_gets_a_new_key_and_record(index_env: Path):
    source = _write(index_env / "model" / "b.xml", "<scenario>one</scenario>")
    calls: list[str] = []

    def compute(path: Path):
        calls.append(str(path))
        return {"text": path.read_text(encoding="utf-8")}

    assert pm_index.get_section(source, "demo", compute)["text"].endswith("one</scenario>")
    stat = source.stat()
    _write(source, "<scenario>two</scenario>")
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    pm_index.clear_memory_cache()

    assert pm_index.get_section(source, "demo", compute)["text"].endswith("two</scenario>")
    assert len(calls) == 2
    record = json.loads(pm_index.index_file(source).read_text(encoding="utf-8"))
    assert record["size"] == source.stat().st_size
    assert record["mtime_ns"] == source.stat().st_mtime_ns


def test_corrupt_record_is_rebuilt(index_env: Path):
    source = _write(index_env / "model" / "c.xml", "<scenario>value</scenario>")
    calls: list[int] = []

    def compute(_path: Path):
        calls.append(1)
        return {"ok": True}

    pm_index.get_section(source, "demo", compute)
    record_path = pm_index.index_file(source)
    record_path.write_text("{not json", encoding="utf-8")
    pm_index.clear_memory_cache()

    assert pm_index.get_section(source, "demo", compute) == {"ok": True}
    assert len(calls) == 2
    repaired = json.loads(record_path.read_text(encoding="utf-8"))
    assert repaired["version"] == pm_index.FORMAT_VERSION
    assert repaired["sections"]["demo"] == {"ok": True}


def test_future_version_record_is_ignored(index_env: Path):
    source = _write(index_env / "model" / "d.xml", "<scenario>value</scenario>")
    calls: list[int] = []

    def compute(_path: Path):
        calls.append(1)
        return {"fresh": True}

    pm_index.get_section(source, "demo", compute)
    record_path = pm_index.index_file(source)
    payload = json.loads(record_path.read_text(encoding="utf-8"))
    payload["version"] = pm_index.FORMAT_VERSION + 1
    payload["sections"]["demo"] = {"poisoned": True}
    record_path.write_text(json.dumps(payload), encoding="utf-8")
    pm_index.clear_memory_cache()

    assert pm_index.get_section(source, "demo", compute) == {"fresh": True}
    assert len(calls) == 2
    repaired = json.loads(record_path.read_text(encoding="utf-8"))
    assert repaired["version"] == pm_index.FORMAT_VERSION
    assert repaired["sections"]["demo"] == {"fresh": True}


def test_write_failure_degrades_to_memory(index_env: Path):
    source = _write(index_env / "model" / "e.xml", "<scenario>value</scenario>")
    blocker = config.PATHS.data / "cache" / "policy-market-index"
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("not a directory", encoding="utf-8")
    pm_index.clear_memory_cache()
    pm_index.reset_stats()
    calls: list[int] = []

    def compute(_path: Path):
        calls.append(1)
        return {"degraded": True}

    assert pm_index.get_section(source, "demo", compute) == {"degraded": True}
    assert pm_index.stats()["write_errors"] > 0
    # The in-process cache still serves the same request path.
    assert pm_index.get_section(source, "demo", compute) == {"degraded": True}
    assert len(calls) == 1


def test_data_directories_are_isolated(index_env: Path):
    source = _write(index_env / "model" / "f.xml", "<scenario>value</scenario>")
    root = config.PATHS.root
    calls: list[int] = []

    def compute(_path: Path):
        calls.append(1)
        return {"count": len(calls)}

    first_root = config.PATHS.data
    assert pm_index.get_section(source, "demo", compute) == {"count": 1}

    config.PATHS.__init__(config.AppSettings(gcam_root=str(root), data_dir=str(index_env / "data-b")))
    config.PATHS.ensure()
    pm_index.clear_memory_cache()
    assert pm_index.get_section(source, "demo", compute) == {"count": 2}
    assert pm_index.index_file(source).is_relative_to(config.PATHS.data)

    config.PATHS.__init__(config.AppSettings(gcam_root=str(root), data_dir=str(first_root)))
    config.PATHS.ensure()
    pm_index.clear_memory_cache()
    assert pm_index.get_section(source, "demo", compute) == {"count": 1}
    assert len(calls) == 2


def test_section_reuses_only_compatible_facts(index_env: Path):
    source = _write(index_env / "model" / "union.xml", "<scenario>value</scenario>")
    calls: list[str] = []

    def get(coverage):
        def compute(_source):
            calls.append(coverage)
            return {"coverage": coverage}
        return pm_index.get_section(source, "demo", compute, accept=lambda value: value["coverage"] == coverage)

    assert get("a") == {"coverage": "a"}
    pm_index.clear_memory_cache()
    assert get("a") == {"coverage": "a"}
    assert get("b") == {"coverage": "b"}
    pm_index.clear_memory_cache()
    assert get("b") == {"coverage": "b"}
    assert calls == ["a", "b"]


def test_concurrent_same_section_computes_once(index_env: Path):
    source = _write(index_env / "model" / "h.xml", "<scenario>value</scenario>")
    calls: list[int] = []
    gate = threading.Lock()

    def compute(_path: Path):
        with gate:
            calls.append(1)
        time.sleep(0.05)
        return {"shared": True}

    results: list[dict] = []

    def worker() -> None:
        results.append(pm_index.get_section(source, "demo", compute))

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert results == [{"shared": True}] * 6
    assert len(calls) == 1


def test_model_running_only_pauses_after_actual_scans(index_env: Path, monkeypatch):
    monkeypatch.setattr(pm_index, "model_running", lambda: True)
    pm_index.reset_stats()
    source = _write(index_env / "model" / "i.xml", "<scenario>value</scenario>")
    pm_index.get_section(source, "demo", lambda _path: {"ok": True})
    assert pm_index.stats()["model_yields"] == 1

    monkeypatch.setattr(pm_index, "model_running", lambda: False)
    second = _write(index_env / "model" / "j.xml", "<scenario>value</scenario>")
    pm_index.get_section(second, "demo", lambda _path: {"ok": True})
    assert pm_index.stats()["model_yields"] == 1


def test_writes_leave_no_temporary_files(index_env: Path):
    source = _write(index_env / "model" / "k.xml", "<scenario>value</scenario>")
    pm_index.get_section(source, "demo", lambda _path: {"ok": True})
    assert not list(config.PATHS.data.rglob("*.tmp"))


def test_damaged_section_shape_is_rebuilt_and_others_are_kept(index_env: Path):
    source = _write(index_env / "model" / "shape.xml", "<scenario>value</scenario>")
    calls: list[str] = []

    def compute_catalogue(_path: Path):
        calls.append("catalogue")
        return {
            "root": "scenario", "type": "other", "regions": [], "markets": [],
            "series": [], "declarations": [], "links": [], "years": [],
            "first_tax_year": None, "target_market": "", "target_type": "",
        }

    assert pm_index.get_section(source, "catalogue", compute_catalogue)["root"] == "scenario"
    probe = {"present": True, "standards": []}
    assert pm_index.get_section(source, "policy_probe", lambda _path: probe) == probe

    record_path = pm_index.index_file(source)
    payload = json.loads(record_path.read_text(encoding="utf-8"))
    # The header stays valid; only the catalogue section is the wrong type.
    assert payload["version"] == pm_index.FORMAT_VERSION
    assert payload["sections"]["catalogue"]["root"] == "scenario"
    payload["sections"]["catalogue"] = []
    record_path.write_text(json.dumps(payload), encoding="utf-8")
    pm_index.clear_memory_cache()

    repaired = pm_index.get_section(source, "catalogue", compute_catalogue)
    assert repaired["root"] == "scenario"
    assert calls == ["catalogue", "catalogue"]
    stored = json.loads(record_path.read_text(encoding="utf-8"))
    assert stored["sections"]["catalogue"]["root"] == "scenario"
    # Repairing one damaged section must not discard the sibling result.
    assert stored["sections"]["policy_probe"] == probe


@pytest.mark.parametrize("broken", [
    [], {"CO2": [["R", [], [["scenario", "", ""]]]]},
    {"CO2": [["R", "CO2", []]]},
])
def test_damaged_market_witness_is_rebuilt(index_env: Path, broken):
    source = _write(index_env / "model" / "facts.xml", "<scenario>value</scenario>")
    expected = {"markets": ["CO2"], "witnesses": {}, "blocked": [], "deletes": [], "standards": []}
    calls = []

    def compute(path):
        calls.append(path)
        return expected

    assert pm_index.get_section(source, "market_facts", compute) == expected
    record = pm_index.index_file(source)
    value = json.loads(record.read_text(encoding="utf-8"))
    value["sections"]["market_facts"]["witnesses"] = broken
    record.write_text(json.dumps(value), encoding="utf-8")
    pm_index.clear_memory_cache()
    assert pm_index.get_section(source, "market_facts", compute) == expected
    assert calls == [source, source]
