"""B9: explicit per-period nonconvergence alerts for GCAM runs."""
from __future__ import annotations

import copy
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.tests.test_run_pipeline import model  # noqa: F401
from backend.app import api, config
from backend.app.services import gcam_run, jobs, profiles, run_progress

MODELTIME_YEARS = [
    1975, 1990, 2005, 2010, 2015, 2021, 2025,
    2030, 2035, 2040, 2045, 2050, 2055, 2060,
    2065, 2070, 2075, 2080, 2085, 2090, 2095, 2100,
]


def _meta(period_years: list[int] | None = None) -> dict:
    return {
        "run_id": "solver-alert-fixture",
        "profile_id": "sample",
        "status": "running",
        "stage": "solve",
        "failed_periods": [],
        "completed_periods": [],
        "calibration_warnings": [],
        "period_years": list(MODELTIME_YEARS if period_years is None else period_years),
        "current_year": None,
        "progress_updated_at": None,
        "solver_alert": None,
    }


def _tracker(tmp_path: Path, period_years: list[int] | None = None):
    meta = _meta(period_years)
    saves: list[dict] = []
    run_dir = tmp_path / "runs" / "solver-alert-fixture"

    def save(directory: Path, payload: dict) -> None:
        saves.append(copy.deepcopy(payload))
        run_progress.atomic_write_json(directory / "manifest.json", payload)

    tracker = run_progress.RunProgressTracker(
        run_dir, meta, save_fn=save, throttle_seconds=60.0,
    )
    dispatch = gcam_run._DispatchEvidence()
    logs: list[str] = []

    def observe(line: str) -> None:
        tracker.observe_line(line, dispatch, log_fn=logs.append)

    return tracker, meta, saves, run_dir, observe, logs


def _chinese_alerts(logs: list[str]) -> list[str]:
    return [line for line in logs if "建议取消运行" in line]


def _failure(period: int, iterations: int | None = None) -> str:
    suffix = f" within set iteration {iterations}" if iterations is not None else ""
    return f"ERROR:Model did not solve period {period}{suffix}"


def test_first_failure_is_warning_written_immediately_and_repeats_log_once(tmp_path):
    tracker, meta, saves, run_dir, observe, logs = _tracker(tmp_path)

    observe("Policy Target Runner:  scenario dispatch #1")
    observe("Model run beginning.")
    observe("Period 11: 2050")
    observe(_failure(11, 20017))

    alert = meta["solver_alert"]
    assert alert == {
        "code": "period_nonconvergence",
        "severity": "warning",
        "dispatch": 1,
        "period": 11,
        "year": 2050,
        "iterations": 20017,
        "consecutive_failed_periods": 1,
        "message": alert["message"],
    }
    assert "计算期 11" in alert["message"]
    assert "2050" in alert["message"]
    assert "建议取消运行并检查未求解市场" in alert["message"]
    assert "容量" not in alert["message"]
    assert meta["failed_periods"] == [11]
    assert len(_chinese_alerts(logs)) == 1

    # The warning must be visible through the atomically written manifest right away.
    on_disk = run_progress.read_manifest_json(run_dir / "manifest.json")
    assert on_disk["solver_alert"] == alert
    writes_after_first = len(saves)

    # Current-period duplicate: no second alert record, no second Chinese log, no extra write.
    observe(_failure(11, 20017))
    observe(_failure(11, 20017))
    assert meta["solver_alert"] == alert
    assert len(_chinese_alerts(logs)) == 1
    assert len(saves) == writes_after_first

    # A later repeated old row after another failed period must not rewind continuity.
    observe("Period 12: 2055")
    observe(_failure(12, 20183))
    assert meta["solver_alert"]["period"] == 12
    assert meta["solver_alert"]["consecutive_failed_periods"] == 2
    before_old_repeat = copy.deepcopy(meta["solver_alert"])
    logs_before = len(_chinese_alerts(logs))
    observe(_failure(11, 20017))
    assert meta["solver_alert"] == before_old_repeat
    assert len(_chinese_alerts(logs)) == logs_before
    assert meta["failed_periods"] == [11, 12]


def test_adjacent_failures_escalate_but_success_gap_and_recovery_break_sequence(tmp_path):
    tracker, meta, saves, run_dir, observe, logs = _tracker(tmp_path)
    observe("Policy Target Runner:  scenario dispatch #0")
    observe("Model run beginning.")
    observe("Period 11: 2050")
    observe(_failure(11, 20017))
    assert meta["solver_alert"]["severity"] == "warning"
    assert meta["solver_alert"]["consecutive_failed_periods"] == 1

    observe("Period 12: 2055")
    observe(_failure(12, 20183))
    assert meta["solver_alert"]["severity"] == "critical"
    assert meta["solver_alert"]["consecutive_failed_periods"] == 2
    assert "已连续 2 个计算期未收敛" in meta["solver_alert"]["message"]

    # A successful period is a recovery boundary; the last alert remains visible,
    # but the next failure starts a new warning sequence.
    observe("Model solved normally. Iterations period 12: 42")
    retained = copy.deepcopy(meta["solver_alert"])
    assert retained["period"] == 12 and retained["severity"] == "critical"
    observe("Period 13: 2060")
    observe(_failure(13, 20111))
    assert meta["solver_alert"]["severity"] == "warning"
    assert meta["solver_alert"]["consecutive_failed_periods"] == 1
    assert meta["solver_alert"]["period"] == 13

    # A non-adjacent period does not extend the sequence either.
    observe("Period 15: 2070")
    observe(_failure(15, 20201))
    assert meta["solver_alert"]["severity"] == "warning"
    assert meta["solver_alert"]["consecutive_failed_periods"] == 1
    assert meta["completed_periods"] == [12]
    assert meta["failed_periods"] == [11, 12, 13, 15]


def test_isolated_failure_is_warning_not_critical(tmp_path):
    tracker, meta, saves, run_dir, observe, logs = _tracker(tmp_path, period_years=[])
    observe("Model run beginning.")
    observe(_failure(7))
    alert = meta["solver_alert"]
    assert alert["severity"] == "warning"
    assert alert["consecutive_failed_periods"] == 1
    assert alert["dispatch"] is None
    assert alert["year"] is None
    assert alert["iterations"] is None
    assert "计算期 7 未收敛" in alert["message"]
    assert len(_chinese_alerts(logs)) == 1


def test_new_dispatch_with_model_run_beginning_keeps_alert_and_resets_count(tmp_path):
    tracker, meta, saves, run_dir, observe, logs = _tracker(tmp_path)

    observe("Policy Target Runner:  scenario dispatch #0")
    observe("Model run beginning.")
    observe("Period 11: 2050")
    observe(_failure(11, 20017))
    observe("Period 12: 2055")
    observe(_failure(12, 20183))
    assert meta["solver_alert"]["dispatch"] == 0
    assert meta["solver_alert"]["consecutive_failed_periods"] == 2

    # Crossing into dispatch #1 resets the current continuity but keeps the
    # last alert as a historical fact until dispatch #1 produces its own.
    observe("Policy Target Runner:  scenario dispatch #1")
    assert meta["solver_alert"]["dispatch"] == 0
    assert meta["solver_alert"]["period"] == 12
    assert meta["failed_periods"] == []
    on_disk = run_progress.read_manifest_json(run_dir / "manifest.json")
    assert on_disk["solver_alert"]["dispatch"] == 0

    observe("Model run beginning.")
    # Period numbers are reused by the new dispatch: this must be a new alert.
    observe("Period 11: 2050")
    observe(_failure(11, 20017))
    alert = meta["solver_alert"]
    assert alert["dispatch"] == 1
    assert alert["period"] == 11
    assert alert["severity"] == "warning"
    assert alert["consecutive_failed_periods"] == 1
    assert len([line for line in _chinese_alerts(logs) if "计算期 11" in line]) == 2


def test_new_model_round_interrupts_consecutive_sequence_without_changing_dispatch(tmp_path):
    tracker, meta, saves, run_dir, observe, logs = _tracker(tmp_path)
    observe("Policy Target Runner:  scenario dispatch #1")
    observe("Model run beginning.")
    observe("Period 11: 2050")
    observe(_failure(11, 20017))
    observe("Period 12: 2055")
    observe(_failure(12, 20183))
    assert meta["solver_alert"]["severity"] == "critical"

    observe("Model run beginning.")
    # The previous alert is retained after the new round starts.
    assert meta["solver_alert"]["period"] == 12
    assert meta["solver_alert"]["severity"] == "critical"

    observe("Period 13: 2060")
    observe(_failure(13, 20111))
    assert meta["solver_alert"]["dispatch"] == 1
    assert meta["solver_alert"]["period"] == 13
    assert meta["solver_alert"]["severity"] == "warning"
    assert meta["solver_alert"]["consecutive_failed_periods"] == 1


def test_year_uses_same_period_hint_then_modeltime_and_never_borrows(tmp_path):
    # A Period line for period 10 must never supply the year for a period 11 failure.
    tracker, meta, saves, run_dir, observe, logs = _tracker(tmp_path, period_years=[])
    observe("Model run beginning.")
    observe("Period 10: 2045")
    observe(_failure(11, 20017))
    assert meta["solver_alert"]["year"] is None

    # Modeltime is a reliable fallback when no current Period line exists.
    tracker2, meta2, saves2, run_dir2, observe2, logs2 = _tracker(tmp_path / "modeltime")
    observe2("Model run beginning.")
    observe2(_failure(11, 20017))
    assert meta2["solver_alert"]["year"] == 2050

    # A real current Period line wins over modeltime.
    years = list(MODELTIME_YEARS)
    years[11] = 1900
    tracker3, meta3, saves3, run_dir3, observe3, logs3 = _tracker(tmp_path / "hint", period_years=years)
    observe3("Model run beginning.")
    observe3("Period 11: 2050")
    observe3(_failure(11, 20017))
    assert meta3["solver_alert"]["year"] == 2050


def test_explicit_failure_regex_ignores_calibration_timeout_summary_and_generic_errors(tmp_path):
    tracker, meta, saves, run_dir, observe, logs = _tracker(tmp_path, period_years=[])
    observe("Model run beginning.")
    observe("Model did not calibrate successfully in period 5")
    observe("ERROR:Exiting target finding search as the iterations limit was reached.")
    observe("Timeout waiting for the model process.")
    observe("Model run completed.")
    observe("Summary: Model did not solve period 11 within set iteration 20017")
    observe("Model did not solve periods 11 and 12")
    observe("WARNING: Model did not solve period 11 within set iteration 20017")
    assert meta["solver_alert"] is None
    # Existing broad failed-period evidence is left untouched; only B9's alert
    # requires the explicit engine row shape.
    assert set(meta["failed_periods"]).issubset({11})
    assert meta["calibration_warnings"] == [5]

    observe("ERROR:Model did not solve period 11 within set iteration 20017")
    observe(_failure(11, 20017))  # same dispatch/period duplicate
    assert meta["solver_alert"]["period"] == 11
    assert meta["solver_alert"]["iterations"] == 20017
    assert meta["failed_periods"] == [11]
    assert len(_chinese_alerts(logs)) == 1


def test_offline_replay_real_dispatch_1_seven_failed_periods(tmp_path):
    """Replay the minimal real excerpt: #1 periods 11-17, 2050-2080."""
    excerpt = [
        "Policy Target Runner:  scenario dispatch #1",
        "Model run beginning.",
        ("Period 11: 2050", 11, 20017),
        ("Period 12: 2055", 12, 20183),
        ("Period 13: 2060", 13, 20111),
        ("Period 14: 2065", 14, 20029),
        ("Period 15: 2070", 15, 20201),
        ("Period 16: 2075", 16, 20014),
        ("Period 17: 2080", 17, 20043),
    ]
    tracker, meta, saves, run_dir, observe, logs = _tracker(tmp_path)
    observed_alerts = []
    for entry in excerpt:
        if isinstance(entry, tuple):
            period_line, period, iterations = entry
            observe(period_line)
            if period == 11:
                # First current-year change gets one ordinary throttled write.
                writes_after_first_period = len(saves)
            observe(_failure(period, iterations))
            observed_alerts.append(copy.deepcopy(meta["solver_alert"]))
        else:
            observe(entry)

    assert [alert["consecutive_failed_periods"] for alert in observed_alerts] == list(range(1, 8))
    assert [alert["severity"] for alert in observed_alerts] == ["warning"] + ["critical"] * 6
    assert [alert["period"] for alert in observed_alerts] == list(range(11, 18))
    assert [alert["year"] for alert in observed_alerts] == list(range(2050, 2081, 5))
    assert [alert["iterations"] for alert in observed_alerts] == [
        20017, 20183, 20111, 20029, 20201, 20014, 20043,
    ]
    final = meta["solver_alert"]
    assert final["dispatch"] == 1
    assert final["period"] == 17
    assert final["year"] == 2080
    assert final["iterations"] == 20043
    assert final["consecutive_failed_periods"] == 7
    assert "17" in final["message"] and "2080" in final["message"]
    assert meta["failed_periods"] == list(range(11, 18))
    # One immediate write per distinct failed period, not one write per observed log line.
    assert len(saves) == writes_after_first_period + 7
    assert len(_chinese_alerts(logs)) == 7


def test_alert_is_visible_in_run_list_detail_and_job_log(model, monkeypatch):
    def process(cmd, **kwargs):
        run_dir = kwargs["log_path"].parent
        (run_dir / "database_basexdb").mkdir(parents=True, exist_ok=True)
        (run_dir / "database_basexdb" / "tbl.basex").write_bytes(b"fixture")
        lines = [
            "Policy Target Runner:  scenario dispatch #1",
            "Model run beginning.",
            "Period 11: 2050",
            _failure(11, 20017),
            _failure(11, 20017),
            "Period 12: 2055",
            _failure(12, 20183),
        ]
        kwargs["log_path"].write_text("\n".join(lines) + "\n", encoding="utf-8")
        for line in lines:
            kwargs["log_fn"](line)
        return 1

    monkeypatch.setattr(gcam_run, "run_streaming", process)
    job = jobs.Job(id="solver-alert-job", kind="run", title="solver alert", profile_id=model)
    with pytest.raises(RuntimeError, match="模型计算期未收敛"):
        gcam_run.run_gcam(model, log_fn=job.log, process_cb=job.register_process)

    saved = gcam_run.list_runs(model)[0]
    assert saved["status"] == "failed"
    assert saved["current_year"] is None
    alert = saved["solver_alert"]
    assert alert["dispatch"] == 1
    assert alert["period"] == 12
    assert alert["year"] == 2055
    assert alert["iterations"] == 20183
    assert alert["severity"] == "critical"
    assert alert["consecutive_failed_periods"] == 2

    detail = gcam_run.find_run(saved["run_id"])
    assert detail["solver_alert"] == alert
    listed_api = next(item for item in api.api_runs(model)["data"] if item["run_id"] == saved["run_id"])
    assert listed_api["solver_alert"] == alert
    detail_api = api.api_run_detail(saved["run_id"])["data"]
    assert detail_api["solver_alert"] == alert

    job_alerts = _chinese_alerts(job.logs)
    assert len(job_alerts) == 2
    assert any("计算期 11" in line and "警告" in line for line in job_alerts)
    assert any("计算期 12" in line and "严重" in line for line in job_alerts)
    _, sse_lines = job.logs_since(0)
    assert any("建议取消运行并检查未求解市场" in line for line in sse_lines)


def test_default_alert_does_not_stop_run_or_change_existing_verdict(model, monkeypatch):
    observed_after_alert: list[str] = []

    def process(cmd, **kwargs):
        run_dir = kwargs["log_path"].parent
        (run_dir / "database_basexdb").mkdir(parents=True, exist_ok=True)
        (run_dir / "database_basexdb" / "tbl.basex").write_bytes(b"fixture")
        lines = [
            "Model run beginning.",
            "Period 11: 2050",
            _failure(11, 20017),
            "Period 12: 2055",
            "Model solved normally. Iterations period 12: 42",
            "Period 13: 2060",
            "Model solved normally. Iterations period 13: 51",
            "All model periods solved correctly.",
        ]
        kwargs["log_path"].write_text("\n".join(lines) + "\n", encoding="utf-8")
        for line in lines:
            kwargs["log_fn"](line)
            if "Period 12" in line or "Period 13" in line:
                observed_after_alert.append(line)
        return 0

    monkeypatch.setattr(gcam_run, "run_streaming", process)
    with pytest.raises(RuntimeError, match="模型计算期未收敛"):
        gcam_run.run_gcam(model)

    # The tracker kept observing after the warning; it neither cancelled nor
    # altered the pre-existing failed-period verdict.
    assert observed_after_alert == ["Period 12: 2055", "Period 13: 2060"]
    saved = gcam_run.list_runs(model)[0]
    assert saved["status"] == "failed"
    assert saved["results_available"] is False
    assert saved["current_year"] is None
    assert saved["completed_periods"] == [12, 13]
    assert saved["failed_periods"] == [11]
    assert saved["solver_alert"]["period"] == 11
    assert saved["solver_alert"]["severity"] == "warning"


def test_old_manifest_without_solver_alert_returns_null_without_log_reparse(model, tmp_path):
    run_dir = profiles.profile_dir(model) / "runs" / "legacy-solver-alert"
    run_dir.mkdir(parents=True)
    log_path = run_dir / "gcam.log"
    log_path.write_text(
        "Model run beginning.\nPeriod 11: 2050\n"
        "ERROR:Model did not solve period 11 within set iteration 20017\n",
        encoding="utf-8",
    )
    manifest = {
        "run_id": "legacy-solver-alert",
        "profile_id": model,
        "status": "failed",
        "stage": "complete",
        "run_dir": str(run_dir),
        "log": str(log_path),
        "failed_periods": [11],
        "completed_periods": [],
        "period_years": list(MODELTIME_YEARS),
        "current_year": None,
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    listed = gcam_run.find_run("legacy-solver-alert")
    assert listed["solver_alert"] is None
    assert listed["failed_periods"] == [11]
    assert api.api_run_detail("legacy-solver-alert")["data"]["solver_alert"] is None


def test_normalization_keeps_valid_alert_and_drops_invalid_legacy_shapes():
    valid = {
        "code": "period_nonconvergence",
        "severity": "critical",
        "dispatch": 1,
        "period": 12,
        "year": 2055,
        "iterations": 20183,
        "consecutive_failed_periods": 2,
        "message": "已连续 2 个计算期未收敛，建议取消运行并检查未求解市场。",
    }
    run = {"status": "failed", "stage": "complete", "solver_alert": copy.deepcopy(valid)}
    run_progress.normalize_run_progress(run)
    assert run["solver_alert"] == valid

    for invalid in (
        None,
        {},
        {**valid, "code": "other"},
        {**valid, "period": "12"},
        {**valid, "period": True},
    ):
        run = {"status": "failed", "stage": "complete", "solver_alert": invalid}
        run_progress.normalize_run_progress(run)
        assert run["solver_alert"] is None

    # Invalid optional numbers become null instead of leaking unreliable values.
    run = {
        "status": "failed",
        "stage": "complete",
        "solver_alert": {**valid, "dispatch": True, "year": "2055", "iterations": "20183"},
    }
    run_progress.normalize_run_progress(run)
    assert run["solver_alert"]["dispatch"] is None
    assert run["solver_alert"]["year"] is None
    assert run["solver_alert"]["iterations"] is None


def test_concurrent_duplicate_rows_record_one_alert_and_one_log(tmp_path):
    tracker, meta, saves, run_dir, observe, logs = _tracker(tmp_path)
    observe("Policy Target Runner:  scenario dispatch #1")
    observe("Model run beginning.")
    observe("Period 11: 2050")
    writes_before_race = len(saves)

    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        observe(_failure(11, 20017))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert meta["solver_alert"]["period"] == 11
    assert meta["solver_alert"]["consecutive_failed_periods"] == 1
    assert meta["failed_periods"] == [11]
    assert len(_chinese_alerts(logs)) == 1
    assert len(saves) == writes_before_race + 1
    payload = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert payload["solver_alert"] == meta["solver_alert"]
