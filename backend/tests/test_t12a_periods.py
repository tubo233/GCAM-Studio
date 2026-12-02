"""Dedicated A2 tests for effective modeltime period_years, live progress, and atomic manifests."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest
from lxml import etree

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.tests.test_run_pipeline import model  # noqa: F401
from backend.app import api, config
from backend.app.services import (
    gcam_run,
    jobs,
    parameter_editor,
    profiles,
    r_build,
    run_progress,
)
from backend.app.services.processes import JobCancelled

ACTUAL_MODELTIME_XML = """<?xml version="1.0" encoding="UTF-8"?><scenario>
    <modeltime>
        <start-year time-step="15">1975</start-year>
        <final-calibration-year>2021</final-calibration-year>
        <end-year>2100</end-year>
        <carbon-model-start-year>1705</carbon-model-start-year>
        <inter-year dummy-tag="1" time-step="5">2005</inter-year>
        <inter-year dummy-tag="2" time-step="6">2015</inter-year>
        <inter-year dummy-tag="3" time-step="4">2021</inter-year>
        <inter-year dummy-tag="4" time-step="5">2025</inter-year>
    </modeltime>
</scenario>
"""

ACTUAL_FULL_YEARS = [
    1975, 1990, 2005, 2010, 2015, 2021, 2025,
    2030, 2035, 2040, 2045, 2050, 2055, 2060,
    2065, 2070, 2075, 2080, 2085, 2090, 2095, 2100,
]


def _write_modeltime(path: Path, content: str = ACTUAL_MODELTIME_XML) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _make_basex(run_dir: Path) -> Path:
    db_dir = run_dir / "database_basexdb"
    db_dir.mkdir(parents=True, exist_ok=True)
    (db_dir / "tbl.basex").write_bytes(b"fixture")
    return db_dir


def _set_config_int(pid: str, name: str, value: str) -> None:
    cfg = profiles.profile_dir(pid) / "config.xml"
    tree = etree.parse(str(cfg))
    ints = tree.find("Ints")
    if ints is None:
        ints = etree.SubElement(tree.getroot(), "Ints")
    node = next((item for item in ints.findall("Value") if item.get("name") == name), None)
    if node is None:
        node = etree.SubElement(ints, "Value", name=name)
    node.text = value
    tree.write(str(cfg), encoding="UTF-8", xml_declaration=True, pretty_print=True)


def _setup_find_path(pid: str, *, stop_year: str | None = None) -> None:
    cfg = profiles.profile_dir(pid) / "config.xml"
    tree = etree.parse(str(cfg))
    policy = config.PATHS.policy_dir
    policy.mkdir(parents=True, exist_ok=True)
    target = policy / "target.xml"
    target.write_text("<policy-target-runner><tax-name>CO2_LTG</tax-name></policy-target-runner>", encoding="utf-8")
    link = policy / "link.xml"
    link.write_text(
        "<scenario><world><region name='China'>"
        "<linked-ghg-policy name='link'><linked-policy>CO2_LTG</linked-policy></linked-ghg-policy>"
        "</region></world></scenario>",
        encoding="utf-8",
    )
    bools = tree.find("Bools")
    etree.SubElement(bools, "Value", name="find-path").text = "1"
    files = tree.find("Files")
    etree.SubElement(files, "Value", name="policy-target-file").text = str(target)
    comps = tree.find("ScenarioComponents")
    etree.SubElement(comps, "Value", name="carbon-link").text = str(link)
    if stop_year is not None:
        ints = tree.find("Ints")
        etree.SubElement(ints, "Value", name="stop-year").text = stop_year
    tree.write(str(cfg), encoding="UTF-8", xml_declaration=True, pretty_print=True)


# --------------------------------------------------------------------------- period_years derivation

def test_period_years_full_run_with_variable_steps_and_zero_based_periods(model, monkeypatch):
    _write_modeltime(config.PATHS.baseline_xml / "modeltime.xml")

    def process(cmd, **kwargs):
        run_dir = kwargs["log_path"].parent
        _make_basex(run_dir)
        kwargs["log_fn"]("Model run beginning.")
        for idx, year in enumerate(ACTUAL_FULL_YEARS):
            kwargs["log_fn"](f"Period {idx}: {year}")
            if idx == 0:
                kwargs["log_fn"]("Model solved with last period's prices.")
            else:
                kwargs["log_fn"](f"Model solved normally. Iterations period {idx}: 100")
        kwargs["log_fn"]("All model periods solved correctly.")
        kwargs["log_fn"]("Starting output to XML Database.")
        return 0

    monkeypatch.setattr(gcam_run, "run_streaming", process)
    result = gcam_run.run_gcam(model)

    assert result["status"] == "success"
    assert result["stage"] == "complete"
    assert result["period_years"] == ACTUAL_FULL_YEARS
    assert len(result["period_years"]) == 22
    assert result["completed_periods"] == list(range(22))
    assert result["current_year"] is None
    assert result["progress_updated_at"] is not None

    # Verify reload from manifest on disk through list/detail service and API paths.
    listed = gcam_run.list_runs(model)[0]
    detail = gcam_run.find_run(result["run_id"])
    api_list = api.api_runs(model)["data"][0]
    api_detail = api.api_run_detail(result["run_id"])["data"]
    for view in (listed, detail, api_list, api_detail):
        assert view["period_years"] == ACTUAL_FULL_YEARS
        assert view["completed_periods"] == list(range(22))
        assert view["current_year"] is None
        assert view["progress_updated_at"] == result["progress_updated_at"]


@pytest.mark.parametrize("kwargs,expected", [
    ({}, ACTUAL_FULL_YEARS),
    ({"stop_year": 2025}, [1975, 1990, 2005, 2010, 2015, 2021, 2025]),
    ({"stop_year": 2023}, [1975, 1990, 2005, 2010, 2015, 2021]),
    ({"stop_year": 2000}, [1975, 1990]),
    ({"stop_year": 1975}, [1975]),
    ({"stop_year": 1970}, []),
    ({"stop_period": 0}, [1975]),
    ({"stop_period": 5}, [1975, 1990, 2005, 2010, 2015, 2021]),
    ({"stop_period": 6}, [1975, 1990, 2005, 2010, 2015, 2021, 2025]),
    ({"stop_period": 99}, ACTUAL_FULL_YEARS),
    ({"fast_mode": True}, [1975, 1990, 2005, 2010, 2015, 2021, 2025]),
    ({"fast_mode": True, "stop_year": 2021}, [1975, 1990, 2005, 2010, 2015, 2021]),
    ({"fast_mode": True, "stop_year": 2060}, [1975, 1990, 2005, 2010, 2015, 2021, 2025]),
])
def test_period_years_stop_year_between_periods_stop_period_and_fast_mode(model, kwargs, expected):
    _write_modeltime(config.PATHS.baseline_xml / "modeltime.xml")
    result = gcam_run.run_gcam(model, dry_run=True, **kwargs)
    assert result["period_years"] == expected
    assert result["completed_periods"] == []
    assert result["current_year"] is None

    reloaded = gcam_run.find_run(result["run_id"])
    assert reloaded["period_years"] == expected
    assert reloaded["current_year"] is None


def test_period_years_uses_this_runs_effective_modeltime_precedence_and_persists(model, monkeypatch):
    # Baseline modeltime ends at 2100.
    _write_modeltime(config.PATHS.baseline_xml / "modeltime.xml")

    # Build XML overrides modeltime to end at 2050 with uniform 5-year steps from 2010.
    build_xml_dir = profiles.profile_dir(model) / "builds" / "b-custom" / "xml"
    _write_modeltime(
        build_xml_dir / "modeltime.xml",
        "<scenario><modeltime><start-year time-step='5'>2010</start-year><end-year>2050</end-year></modeltime></scenario>",
    )
    (build_xml_dir / "sample.xml").write_text("<scenario/>", encoding="utf-8")
    build = {
        "build_id": "b-custom",
        "xml_dir": str(build_xml_dir),
        "input_signature": r_build.input_signature(model),
        "reused_baseline": False,
    }
    build_run = gcam_run.run_gcam(model, build=build, dry_run=True)
    assert build_run["period_years"] == [2010, 2015, 2020, 2025, 2030, 2035, 2040, 2045, 2050]

    # Profile overlay modeltime (out-of-order inter-year tags) overrides build XML.
    overlay = profiles.overlay_path(model, "xml", "modeltime.xml")
    _write_modeltime(
        overlay,
        "<scenario><modeltime>"
        "<inter-year time-step='5'>2005</inter-year>"
        "<end-year>2030</end-year>"
        "<start-year time-step='15'>1975</start-year>"
        "</modeltime></scenario>",
    )
    overlay_run = gcam_run.run_gcam(model, build=build, dry_run=True)
    assert overlay_run["period_years"] == [1975, 1990, 2005, 2010, 2015, 2020, 2025, 2030]

    # Parameter-editor override on modeltime.xml edits end-year to 2020 and wins over overlay.
    src_key = "input/gcamdata/xml/modeltime.xml"
    end_key = next(key for key, _node, row in parameter_editor.file_rows(overlay, {"end-year"}) if row["value"] == "2030")
    edit_path = parameter_editor.edit_file(model)
    edit_path.parent.mkdir(parents=True, exist_ok=True)
    edit_path.write_text(json.dumps({src_key: {end_key: "2020"}}), encoding="utf-8")
    edited_run = gcam_run.run_gcam(model, build=build, dry_run=True)
    assert edited_run["period_years"] == [1975, 1990, 2005, 2010, 2015, 2020]

    # Custom xmlInputFileName pointing to input/extra/custom_modeltime.xml is honoured.
    extra_mt = config.PATHS.extra_dir / "custom_modeltime.xml"
    _write_modeltime(
        extra_mt,
        "<scenario><modeltime><start-year time-step='10'>2000</start-year><end-year>2030</end-year></modeltime></scenario>",
    )
    cfg_path = profiles.profile_dir(model) / "config.xml"
    cfg_tree = etree.parse(str(cfg_path))
    cfg_tree.find("./Files/Value[@name='xmlInputFileName']").text = "../input/extra/custom_modeltime.xml"
    cfg_tree.write(str(cfg_path), encoding="UTF-8", xml_declaration=True, pretty_print=True)
    custom_run = gcam_run.run_gcam(model, build=build, dry_run=True)
    assert custom_run["period_years"] == [2000, 2010, 2020, 2030]

    # Mutating baseline/overlay modeltime AFTER the run does not alter the persisted run's period_years.
    overlay.unlink()
    _write_modeltime(
        config.PATHS.baseline_xml / "modeltime.xml",
        "<scenario><modeltime><start-year time-step='10'>2000</start-year><end-year>2020</end-year></modeltime></scenario>",
    )
    assert gcam_run.find_run(build_run["run_id"])["period_years"] == [2010, 2015, 2020, 2025, 2030, 2035, 2040, 2045, 2050]
    assert gcam_run.find_run(overlay_run["run_id"])["period_years"] == [1975, 1990, 2005, 2010, 2015, 2020, 2025, 2030]
    assert gcam_run.find_run(edited_run["run_id"])["period_years"] == [1975, 1990, 2005, 2010, 2015, 2020]


def test_period_years_respects_config_stop_period_and_invalid_modeltime(model):
    _write_modeltime(config.PATHS.baseline_xml / "modeltime.xml")
    _set_config_int(model, "stop-period", "3")
    cfg_run = gcam_run.run_gcam(model, dry_run=True)
    assert cfg_run["period_years"] == [1975, 1990, 2005, 2010]

    # Unparseable/missing-start-year modeltime returns [] instead of guessing.
    _write_modeltime(config.PATHS.baseline_xml / "modeltime.xml", "<scenario><modeltime><end-year>2100</end-year></modeltime></scenario>")
    stub_run = gcam_run.run_gcam(model, dry_run=True)
    assert stub_run["period_years"] == []


# --------------------------------------------------------------------------- throttling & trailing flush

def test_progress_throttle_and_trailing_flush_during_long_silent_solve(model, monkeypatch):
    assert run_progress.THROTTLE_SECONDS == pytest.approx(5.0)
    _write_modeltime(config.PATHS.baseline_xml / "modeltime.xml")
    monkeypatch.setattr(run_progress, "THROTTLE_SECONDS", 0.08)

    writes: list[dict] = []
    real_save = gcam_run._save_manifest

    def spy_save(run_dir: Path, meta: dict) -> None:
        writes.append({
            "stage": meta.get("stage"),
            "status": meta.get("status"),
            "current_year": meta.get("current_year"),
            "completed_periods": list(meta.get("completed_periods") or []),
            "progress_updated_at": meta.get("progress_updated_at"),
        })
        real_save(run_dir, meta)

    monkeypatch.setattr(gcam_run, "_save_manifest", spy_save)
    observations: dict = {}

    def process(cmd, **kwargs):
        run_dir = kwargs["log_path"].parent
        _make_basex(run_dir)
        log = kwargs["log_fn"]
        log("Model run beginning.")

        # Leading progress write happens immediately on Period 0.
        log("Period 0: 1975")
        observations["writes_after_p0"] = len(writes)
        observations["disk_after_p0"] = gcam_run.list_runs(model)[0]

        # Burst of periods inside the throttle window must be coalesced (no write per line).
        log("Model solved with last period's prices.")
        log("Period 1: 1990")
        log("Model solved normally. Iterations period 1: 50")
        log("Period 2: 2005")
        observations["writes_during_burst"] = len(writes)
        observations["disk_during_burst"] = gcam_run.list_runs(model)[0]

        # Long silent solve: trailing timer must flush the latest buffered progress.
        time.sleep(0.25)
        observations["writes_after_silence"] = len(writes)
        observations["disk_after_silence"] = gcam_run.list_runs(model)[0]

        log("Model solved normally. Iterations period 2: 80")
        log("All model periods solved correctly.")
        log("Starting output to XML Database.")
        observations["disk_at_output"] = gcam_run.list_runs(model)[0]
        return 0

    monkeypatch.setattr(gcam_run, "run_streaming", process)
    result = gcam_run.run_gcam(model, stop_year=2005)

    assert observations["disk_after_p0"]["current_year"] == 1975
    assert observations["disk_after_p0"]["completed_periods"] == []
    assert observations["writes_during_burst"] == observations["writes_after_p0"]
    assert observations["disk_during_burst"]["current_year"] == 1975

    # Trailing flush fired during silent solve!
    assert observations["writes_after_silence"] == observations["writes_during_burst"] + 1
    assert observations["disk_after_silence"]["current_year"] == 2005
    assert observations["disk_after_silence"]["completed_periods"] == [0, 1]
    assert observations["disk_after_silence"]["progress_updated_at"] is not None

    # Output stage cleared active year immediately and retained all solved periods.
    assert observations["disk_at_output"]["stage"] == "output"
    assert observations["disk_at_output"]["current_year"] is None
    assert observations["disk_at_output"]["completed_periods"] == [0, 1, 2]

    # Terminal success keeps completed_periods and period_years with null current_year.
    assert result["status"] == "success"
    assert result["current_year"] is None
    assert result["completed_periods"] == [0, 1, 2]
    assert result["period_years"] == [1975, 1990, 2005]


# --------------------------------------------------------------------------- dispatch resets & duplicates

def test_dispatch_reset_is_immediate_and_deduplicates_completed_periods(model, monkeypatch):
    _write_modeltime(config.PATHS.baseline_xml / "modeltime.xml")
    _setup_find_path(model)
    monkeypatch.setattr(run_progress, "THROTTLE_SECONDS", 60.0)
    snapshots: dict = {}

    def process(cmd, **kwargs):
        run_dir = kwargs["log_path"].parent
        _make_basex(run_dir)
        report = run_dir / "logs" / "target_finder_log.txt"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("Target finding for all years completed with status 1.\n", encoding="utf-8")
        log = kwargs["log_fn"]

        log("Policy Target Runner:  scenario dispatch #0")
        log("Model run beginning.")
        log("Period 0: 1975")
        log("Model solved with last period's prices.")
        log("Period 1: 1990")
        log("Model solved normally. Iterations period 1: 180")
        log("All model periods solved correctly.")

        # Crossing dispatch must immediately clear current_year & completed_periods on disk!
        log("Policy Target Runner:  scenario dispatch #1")
        snapshots["right_after_dispatch_1"] = gcam_run.list_runs(model)[0]

        log("Model run beginning.")
        log("Period 6: 2025")
        log("Model solved normally. Iterations period 6: 900")
        log("Model solved normally. Iterations period 6: 900")
        log("Period 21: 2100")
        log("Model solved normally. Iterations period 21: 150")
        log("All model periods solved correctly.")
        return 0

    monkeypatch.setattr(gcam_run, "run_streaming", process)
    result = gcam_run.run_gcam(model)

    after_reset = snapshots["right_after_dispatch_1"]
    assert after_reset["stage"] == "solve"
    assert after_reset["current_year"] is None
    assert after_reset["completed_periods"] == []

    assert result["status"] == "success"
    assert result["current_year"] is None
    assert result["completed_periods"] == [6, 21]
    assert result["period_years"] == ACTUAL_FULL_YEARS
    assert result["period_years"][6] == 2025
    assert result["period_years"][21] == 2100


# --------------------------------------------------------------------------- terminal / cancel / failure / diagnostic / recovery

@pytest.mark.parametrize("mode", ["failed_exit", "failed_period", "cancelled", "timeout"])
def test_failure_cancel_and_timeout_clear_current_year_and_retain_periods(model, monkeypatch, mode):
    _write_modeltime(config.PATHS.baseline_xml / "modeltime.xml")
    monkeypatch.setattr(run_progress, "THROTTLE_SECONDS", 60.0)
    job = jobs.Job(id="term-job", kind="run", title="term", profile_id=model)

    def process(cmd, **kwargs):
        log = kwargs["log_fn"]
        log("Model run beginning.")
        log("Period 0: 1975")
        log("Model solved with last period's prices.")
        log("Period 1: 1990")
        log("Model solved normally. Iterations period 1: 42")
        log("Period 2: 2005")
        if mode == "failed_period":
            log("Model did not solve period 2 within set iteration 100")
            return 1
        if mode == "cancelled":
            job.cancel_requested = True
            raise JobCancelled("任务已取消")
        if mode == "timeout":
            raise TimeoutError("运行超时")
        return 2

    monkeypatch.setattr(gcam_run, "run_streaming", process)
    with pytest.raises((RuntimeError, TimeoutError, JobCancelled)):
        gcam_run.run_gcam(model, stop_year=2025, process_cb=job.register_process)

    saved = gcam_run.list_runs(model)[0]
    assert saved["status"] == ("cancelled" if mode == "cancelled" else "failed")
    assert saved["current_year"] is None
    assert saved["completed_periods"] == [0, 1]
    assert saved["period_years"] == [1975, 1990, 2005, 2010, 2015, 2021, 2025]
    assert saved["results_available"] is False


def test_diagnostic_target_failure_retains_periods_clears_year_and_preserves_diagnostic_use(model, monkeypatch):
    _write_modeltime(config.PATHS.baseline_xml / "modeltime.xml")
    _setup_find_path(model, stop_year="2025")

    def process(cmd, **kwargs):
        run_dir = kwargs["log_path"].parent
        _make_basex(run_dir)
        report = run_dir / "logs" / "target_finder_log.txt"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("Target finding for all years completed with status 0.\n", encoding="utf-8")
        log = kwargs["log_fn"]
        log("Model run beginning.")
        log("Period 0: 1975")
        log("Model solved with last period's prices.")
        log("Period 21: 2100")
        log("Model solved normally. Iterations period 21: 99")
        log("All model periods solved correctly.")
        return 1

    monkeypatch.setattr(gcam_run, "run_streaming", process)
    with pytest.raises(RuntimeError, match="仅供诊断用途"):
        gcam_run.run_gcam(model, fast_mode=True)

    saved = gcam_run.list_runs(model)[0]
    assert saved["status"] == "failed"
    assert saved["current_year"] is None
    assert saved["completed_periods"] == [0, 21]
    # find-path runs the full horizon up to 2100, so period 21 maps to 2100.
    assert saved["period_years"] == ACTUAL_FULL_YEARS
    assert saved["target_outcome"] == "not_achieved"
    assert saved["results_available"] is True
    assert saved["result_note"]


def test_recover_interrupted_runs_clears_active_year_and_retains_periods(model):
    run_dir = profiles.profile_dir(model) / "runs" / "crashed-1"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(
        json.dumps({
            "run_id": "crashed-1",
            "profile_id": model,
            "status": "running",
            "stage": "solve",
            "created_at": "2026-12-02T10:00:00+00:00",
            "current_year": 2025,
            "completed_periods": [0, 1, 2],
            "period_years": [1975, 1990, 2005, 2010, 2015, 2021, 2025],
        }),
        encoding="utf-8",
    )

    gcam_run.recover_interrupted_runs()

    reloaded = gcam_run.find_run("crashed-1")
    assert reloaded["status"] == "interrupted"
    assert reloaded["current_year"] is None
    assert reloaded["completed_periods"] == [0, 1, 2]
    assert reloaded["period_years"] == [1975, 1990, 2005, 2010, 2015, 2021, 2025]
    assert reloaded["results_available"] is False
    assert reloaded["progress_updated_at"] is not None


# --------------------------------------------------------------------------- late callback immunity & concurrency

@pytest.mark.parametrize("fail_run", [False, True])
def test_no_late_callback_can_recreate_stale_progress_after_terminal(model, monkeypatch, fail_run):
    _write_modeltime(config.PATHS.baseline_xml / "modeltime.xml")
    _setup_find_path(model)
    monkeypatch.setattr(run_progress, "THROTTLE_SECONDS", 0.05)
    callbacks: dict = {}

    def process(cmd, **kwargs):
        run_dir = kwargs["log_path"].parent
        _make_basex(run_dir)
        report = run_dir / "logs" / "target_finder_log.txt"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(
            f"Target finding for all years completed with status {0 if fail_run else 1}.\n",
            encoding="utf-8",
        )
        callbacks["log_fn"] = kwargs["log_fn"]
        callbacks["on_started"] = kwargs["on_started"]
        callbacks["on_tick"] = kwargs.get("on_tick")

        callbacks["on_started"]()
        callbacks["log_fn"]("Model run beginning.")
        callbacks["log_fn"]("Period 0: 1975")
        callbacks["log_fn"]("Model solved with last period's prices.")
        callbacks["log_fn"]("Period 1: 1990")
        if not fail_run:
            callbacks["log_fn"]("Model solved normally. Iterations period 1: 12")
            callbacks["log_fn"]("All model periods solved correctly.")
        return 1 if fail_run else 0

    monkeypatch.setattr(gcam_run, "run_streaming", process)
    if fail_run:
        with pytest.raises(RuntimeError):
            gcam_run.run_gcam(model)
    else:
        gcam_run.run_gcam(model)

    terminal = gcam_run.list_runs(model)[0]
    manifest_path = Path(terminal["run_dir"]) / "manifest.json"
    terminal_bytes = manifest_path.read_bytes()

    # Fire late callbacks after run_gcam returned terminal state.
    callbacks["log_fn"]("Period 9: 2040")
    callbacks["log_fn"]("Model solved normally. Iterations period 9: 88")
    callbacks["on_started"]()
    if callbacks["on_tick"] is not None:
        callbacks["on_tick"]()
    time.sleep(0.1)

    assert manifest_path.read_bytes() == terminal_bytes
    after = gcam_run.find_run(terminal["run_id"])
    assert after["status"] == ("failed" if fail_run else "success")
    assert after["current_year"] is None
    assert after["completed_periods"] == ([0] if fail_run else [0, 1])


def test_atomic_manifest_writer_coordination_under_concurrent_readers_and_writers(model):
    run_dir = profiles.profile_dir(model) / "runs" / "concurrent-1"
    run_dir.mkdir(parents=True)
    initial = {
        "run_id": "concurrent-1",
        "profile_id": model,
        "status": "running",
        "stage": "solve",
        "created_at": "2026-12-02T10:00:00+00:00",
        "period_years": ACTUAL_FULL_YEARS,
        "completed_periods": [],
        "current_year": 1975,
        "progress_updated_at": "2026-12-02T10:00:00+00:00",
    }
    gcam_run._save_manifest(run_dir, initial)

    errors: list[Exception] = []
    stop = threading.Event()

    def writer(worker_id: int) -> None:
        try:
            for step in range(40):
                payload = dict(
                    initial,
                    completed_periods=list(range(step % 6)),
                    current_year=ACTUAL_FULL_YEARS[step % 6],
                    writer_seq=(worker_id, step),
                )
                gcam_run._save_manifest(run_dir, payload)
        except Exception as exc:
            errors.append(exc)

    def reader() -> None:
        try:
            while not stop.is_set():
                runs = gcam_run.list_runs(model)
                assert len(runs) == 1
                assert runs[0]["run_id"] == "concurrent-1"
                assert runs[0]["period_years"] == ACTUAL_FULL_YEARS
        except Exception as exc:
            errors.append(exc)

    r_thread = threading.Thread(target=reader)
    r_thread.start()
    w_threads = [threading.Thread(target=writer, args=(idx,)) for idx in range(4)]
    for t in w_threads:
        t.start()
    for t in w_threads:
        t.join()
    stop.set()
    r_thread.join()

    assert errors == []
    leftover_tmp = [p for p in run_dir.iterdir() if p.name != "manifest.json"]
    assert leftover_tmp == []
    final = gcam_run.find_run("concurrent-1")
    assert final["period_years"] == ACTUAL_FULL_YEARS


# --------------------------------------------------------------------------- prior manifests & file reload

def test_prior_manifests_and_disk_reload(model):
    runs_root = profiles.profile_dir(model) / "runs"

    # 1. Pure legacy manifest without any A2 progress fields.
    legacy_dir = runs_root / "legacy-minimal"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "manifest.json").write_text(
        json.dumps({"run_id": "legacy-minimal", "status": "success", "created_at": "2025-01-01T00:00:00+00:00"}),
        encoding="utf-8",
    )

    # 2. v0.1 manifest with leftover active current_year on a finished run + duplicate periods + no period_years.
    v01_dir = runs_root / "legacy-v01"
    v01_dir.mkdir(parents=True)
    (v01_dir / "manifest.json").write_text(
        json.dumps({
            "run_id": "legacy-v01",
            "status": "success",
            "stage": "output",
            "created_at": "2025-02-01T00:00:00+00:00",
            "current_year": 2100,
            "completed_periods": [1, 2, 2, "bad", -1],
        }),
        encoding="utf-8",
    )

    # 3. Unmappable manifest where completed_periods exceeds period_years length.
    mismatch_dir = runs_root / "legacy-mismatch"
    mismatch_dir.mkdir(parents=True)
    (mismatch_dir / "manifest.json").write_text(
        json.dumps({
            "run_id": "legacy-mismatch",
            "status": "failed",
            "stage": "solve",
            "created_at": "2025-03-01T00:00:00+00:00",
            "current_year": 2025,
            "completed_periods": [0, 5],
            "period_years": [1975, 1990],
        }),
        encoding="utf-8",
    )

    by_id = {item["run_id"]: item for item in api.api_runs(model)["data"]}

    minimal = by_id["legacy-minimal"]
    assert minimal["period_years"] == []
    assert minimal["completed_periods"] == []
    assert minimal["current_year"] is None
    assert minimal["progress_updated_at"] is None

    v01 = by_id["legacy-v01"]
    assert v01["period_years"] == []
    assert v01["completed_periods"] == [1, 2]
    assert v01["current_year"] is None
    assert v01["progress_updated_at"] is None

    mismatch = by_id["legacy-mismatch"]
    assert mismatch["period_years"] == []
    assert mismatch["completed_periods"] == [0, 5]
    assert mismatch["current_year"] is None

    # Verify read path reloads from disk rather than caching in memory.
    (legacy_dir / "manifest.json").write_text(
        json.dumps({
            "run_id": "legacy-minimal",
            "status": "running",
            "stage": "solve",
            "created_at": "2025-01-01T00:00:00+00:00",
            "current_year": 2005,
            "completed_periods": [0, 1],
            "period_years": [1975, 1990, 2005],
            "progress_updated_at": "2026-12-02T12:00:00Z",
        }),
        encoding="utf-8",
    )
    reloaded = api.api_run_detail("legacy-minimal")["data"]
    assert reloaded["status"] == "running"
    assert reloaded["stage"] == "solve"
    assert reloaded["current_year"] == 2005
    assert reloaded["completed_periods"] == [0, 1]
    assert reloaded["period_years"] == [1975, 1990, 2005]
    assert reloaded["progress_updated_at"] == "2026-12-02T12:00:00Z"


def test_stop_year_resets_inherited_stop_period_and_both_together_take_intersection(model):
    _write_modeltime(config.PATHS.baseline_xml / "modeltime.xml")
    _set_config_int(model, "stop-period", "3")  # 2010

    # Explicit stop_year without stop_period resets stop-period to -1 (per generate_config).
    expanded = gcam_run.run_gcam(model, dry_run=True, stop_year=2025)
    assert expanded["period_years"] == [1975, 1990, 2005, 2010, 2015, 2021, 2025]

    # Explicit stop_year + tighter stop_period stops at the tighter horizon.
    tighter = gcam_run.run_gcam(model, dry_run=True, stop_year=2025, stop_period=4)
    assert tighter["period_years"] == [1975, 1990, 2005, 2010, 2015]


def test_api_list_and_detail_expose_live_running_solve_progress_from_disk(model, monkeypatch):
    _write_modeltime(config.PATHS.baseline_xml / "modeltime.xml")
    monkeypatch.setattr(run_progress, "THROTTLE_SECONDS", 0.05)
    snapshots: dict = {}

    def process(cmd, **kwargs):
        run_dir = kwargs["log_path"].parent
        _make_basex(run_dir)
        log = kwargs["log_fn"]
        log("Model run beginning.")
        log("Period 0: 1975")
        log("Model solved with last period's prices.")
        log("Period 1: 1990")
        log("Model solved normally. Iterations period 1: 10")
        log("Period 2: 2005")
        time.sleep(0.15)
        run_id = run_dir.name
        snapshots["list"] = api.api_runs(model)["data"][0]
        snapshots["detail"] = api.api_run_detail(run_id)["data"]
        log("All model periods solved correctly.")
        return 0

    monkeypatch.setattr(gcam_run, "run_streaming", process)
    gcam_run.run_gcam(model, stop_year=2010)

    for view in (snapshots["list"], snapshots["detail"]):
        assert view["status"] == "running"
        assert view["stage"] == "solve"
        assert view["current_year"] == 2005
        assert view["completed_periods"] == [0, 1]
        assert view["period_years"] == [1975, 1990, 2005, 2010]
        assert view["progress_updated_at"] is not None
