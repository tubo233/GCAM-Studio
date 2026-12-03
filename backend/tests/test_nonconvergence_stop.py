"""B10: optional stop after consecutive nonconvergence, plus explicit exit reasons.

The engine side of these tests is a real, independently killable Python
subprocess launched through the production ``run_streaming`` path.  Only its
stdout contract is simulated; Studio's process ownership, tree termination,
manifest persistence and job lifecycle are the production implementations.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

if os.name == "nt":
    import _winapi

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.tests.test_run_pipeline import model  # noqa: F401
from backend.tests.test_preflight import _setup_find_path, _valid_link
from backend.app import api, config
from backend.app.services import gcam_run, jobs, profiles, run_progress
from backend.app.services.processes import (
    EARLY_STOP_NO_RESULTS,
    NONCONVERGENCE_STOP_MESSAGE,
    NonconvergenceStop,
)

TERMINAL = {"success", "failed", "cancelled"}
WAIT_SECONDS = 20.0

FAKE_ENGINE = r'''
import json
import os
import sys
import time
from pathlib import Path


def _arg(flag):
    args = sys.argv[1:]
    return Path(args[args.index(flag) + 1])


def _control():
    return json.loads(Path(__file__).resolve().with_name("fake_engine_control.json").read_text(encoding="utf-8"))


def _emit(line):
    print(line, flush=True)


def _announce(control):
    import _winapi

    # Give pytest a handle to this exact process, valid even after exit.
    # The PID below identifies the running pytest observer for handle transfer only.
    current = _winapi.GetCurrentProcess()
    observer = _winapi.OpenProcess(_winapi.PROCESS_DUP_HANDLE, False, control["observer_pid"])
    try:
        handle = _winapi.DuplicateHandle(
            current, current, observer, 0, False, _winapi.DUPLICATE_SAME_ACCESS,
        )
    finally:
        _winapi.CloseHandle(observer)
    target = Path(control["handle_file"])
    staging = target.with_suffix(".tmp")
    staging.write_text(str(handle), encoding="ascii")
    staging.replace(target)


def _database(config_path):
    directory = config_path.parent / "database_basexdb"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "tbl.basex").write_bytes(b"partial fixture")


def _target_log(config_path, text):
    logs = config_path.parent / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "target_finder_log.txt").write_text(text, encoding="utf-8")


def _ready(control):
    marker = control.get("ready_file")
    if marker:
        Path(marker).write_text("ready", encoding="utf-8")


def _failure(period, year, iterations):
    _emit(f"Period {period}: {year}")
    _emit(f"ERROR:Model did not solve period {period} within set iteration {iterations}")


def _solve(period, year):
    _emit(f"Period {period}: {year}")
    _emit(f"Model solved normally. Iterations period {period}: 42")


def _hang(control):
    deadline = time.monotonic() + float(control.get("lifetime", 30))
    while time.monotonic() < deadline:
        _emit("fake engine still running")
        time.sleep(0.1)
    _emit("fake engine lifetime expired")
    sys.exit(1)


def main():
    config_path = _arg("-C")
    _arg("-L")  # accept and ignore the log configuration
    control = _control()
    _announce(control)
    mode = control.get("mode", "success")

    if mode == "success":
        _emit("Policy Target Runner:  scenario dispatch #1")
        _emit("Model run beginning.")
        _solve(21, 2100)
        _emit("All model periods solved correctly.")
        _database(config_path)
        return 0

    if mode in ("seven_failures_finish", "seven_failures_hang"):
        _emit("Policy Target Runner:  scenario dispatch #1")
        _emit("Model run beginning.")
        for period, year, iterations in (
            (11, 2050, 20017), (12, 2055, 20183), (13, 2060, 20111),
            (14, 2065, 20029), (15, 2070, 20201), (16, 2075, 20014),
            (17, 2080, 20043),
        ):
            _failure(period, year, iterations)
        if mode == "seven_failures_finish":
            _emit("All model periods solved correctly.")
            _database(config_path)
            marker = control.get("finished_file")
            if marker:
                Path(marker).write_text("finished", encoding="utf-8")
            return 0
        _database(config_path)
        _hang(control)
        return 1

    if mode == "nonconv2_hang":
        _emit("Policy Target Runner:  scenario dispatch #1")
        _emit("Model run beginning.")
        _failure(11, 2050, 20017)
        _failure(12, 2055, 20183)
        _database(config_path)
        _hang(control)
        return 1

    if mode == "target_truncated_hang":
        # A legal target log that simply never reaches its final status, plus a
        # model that is mid-solve when the test ends the engine from outside.
        _target_log(
            config_path,
            "Policy Target Runner:  scenario dispatch #1\n"
            "Starting new scenario:\n",
        )
        _emit("Policy Target Runner:  scenario dispatch #1")
        _emit("Model run beginning.")
        if control.get("previous_failure", True):
            _failure(11, 2050, 20017)
        else:
            _solve(11, 2050)
        _emit("Period 12: 2055")
        _ready(control)
        _hang(control)
        return 1

    if mode == "output_hang":
        if control.get("find_path"):
            _target_log(
                config_path,
                "Policy Target Runner:  scenario dispatch #1\n"
                "Target finding for all years completed with status 1.\n",
            )
        _emit("Policy Target Runner:  scenario dispatch #1")
        _emit("Model run beginning.")
        _solve(21, 2100)
        _emit("All model periods solved correctly.")
        _emit("Starting output to XML Database.")
        _database(config_path)
        _ready(control)
        _hang(control)
        return 1

    if mode == "target_success":
        _target_log(
            config_path,
            "Policy Target Runner:  scenario dispatch #1\n"
            "Target finding for all years completed with status 1.\n",
        )
        _emit("Policy Target Runner:  scenario dispatch #1")
        _emit("Model run beginning.")
        _solve(21, 2100)
        _emit("All model periods solved correctly.")
        _database(config_path)
        return 0

    if mode == "target_status_zero_solved":
        _target_log(
            config_path,
            "Policy Target Runner:  scenario dispatch #1\n"
            "Target finding for all years completed with status 0.\n",
        )
        _emit("Policy Target Runner:  scenario dispatch #1")
        _emit("Model run beginning.")
        _solve(21, 2100)
        _emit("All model periods solved correctly.")
        _database(config_path)
        return 1

    if mode == "hang":
        _emit("Policy Target Runner:  scenario dispatch #1")
        _emit("Model run beginning.")
        _solve(0, 1975)
        _hang(control)
        return 1

    raise SystemExit(f"unknown mode: {mode}")


sys.exit(main())
'''


class EngineHarness:
    def __init__(self, directory: Path, launcher: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.directory = directory
        self.launcher = launcher
        self.control_path = directory / "fake_engine_control.json"
        self.handle_file = directory / "fake_engine_handle"
        self.finished_file = directory / "fake_engine_finished"
        self.ready_file = directory / "fake_engine_ready"
        monkeypatch.setattr(config.Paths, "gcam_exe", property(lambda self: launcher))

    def configure(self, mode: str, lifetime: float = 30.0, **extra) -> None:
        self.finished_file.unlink(missing_ok=True)
        self.close_engine_handle()
        self.ready_file.unlink(missing_ok=True)
        self.control_path.write_text(json.dumps({
            "mode": mode,
            "handle_file": str(self.handle_file),
            "observer_pid": os.getpid(),
            "finished_file": str(self.finished_file),
            "ready_file": str(self.ready_file),
            "lifetime": lifetime,
            **extra,
        }), encoding="utf-8")

    def wait_for_engine(self, timeout: float = WAIT_SECONDS) -> int:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.handle_file.is_file():
                return int(self.handle_file.read_text(encoding="ascii"))
            time.sleep(0.05)
        raise AssertionError("fake engine did not publish its process handle in time")

    def terminate_engine(self, exit_code: int = 1) -> None:
        handle = self.wait_for_engine()
        assert _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
        _winapi.TerminateProcess(handle, exit_code)

    def wait_for_ready(self, timeout: float = WAIT_SECONDS) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.ready_file.is_file():
                return
            time.sleep(0.05)
        raise AssertionError("fake engine did not reach its ready marker in time")

    def close_engine_handle(self) -> None:
        if self.handle_file.is_file():
            _winapi.CloseHandle(int(self.handle_file.read_text(encoding="ascii")))
            self.handle_file.unlink()


@pytest.fixture
def engine(model, tmp_path, monkeypatch):  # noqa: F811
    directory = tmp_path / "fake-engine"
    directory.mkdir()
    script = directory / "fake_engine.py"
    script.write_text(FAKE_ENGINE, encoding="utf-8")
    launcher = directory / "gcam_launcher.cmd"
    # cmd.exe parses batch files with the console code page; the repository
    # path contains Chinese characters, so a UTF-8 batch file would be
    # mojibake there.  mbcs matches how a local user would save it.
    launcher.write_text(
        "@echo off\r\n"
        f'"{sys.executable}" "{script}" %*\r\n'
        "exit /b %ERRORLEVEL%\r\n",
        encoding="mbcs" if os.name == "nt" else "utf-8",
    )
    harness = EngineHarness(directory, launcher, monkeypatch)
    manager = jobs.MANAGER
    with manager.lock:
        existing_jobs = set(manager.jobs)
    try:
        yield harness
    finally:
        try:
            with manager.lock:
                active_test_jobs = [
                    job.id for job in manager.jobs.values()
                    if job.id not in existing_jobs and job.kind == "run"
                    and job.profile_id == model and job.status in ("queued", "running")
                ]
            for job_id in active_test_jobs:
                manager.cancel(job_id)
                _wait_job(job_id)
        finally:
            harness.close_engine_handle()


def _wait_job(job_id: str, timeout: float = WAIT_SECONDS) -> jobs.Job:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = jobs.MANAGER.get(job_id)
        if job is not None and job.status in TERMINAL:
            return job
        time.sleep(0.05)
    job = jobs.MANAGER.get(job_id)
    pytest.fail(f"job did not reach a terminal state: {getattr(job, 'status', None)}; logs={getattr(job, 'logs', [])[-10:]}")


def _wait_process(job_id: str, timeout: float = WAIT_SECONDS):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = jobs.MANAGER.get(job_id)
        if job is not None and job.process is not None:
            return job.process
        time.sleep(0.05)
    raise AssertionError("engine process was not registered in time")


def _latest_run(profile_id: str) -> dict:
    runs = gcam_run.list_runs(profile_id)
    assert runs, "no run manifest was written"
    return runs[0]


def _wait_manifest_failure(profile_id: str, period: int, timeout: float = WAIT_SECONDS) -> dict:
    """Wait until Studio has persisted the explicit failure before we kill the engine."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = _latest_run(profile_id)
        if period in (run.get("failed_periods") or []) and run.get("solver_alert"):
            return run
        time.sleep(0.05)
    pytest.fail(f"run manifest never recorded period {period}; runs={gcam_run.list_runs(profile_id)[:1]}")


def _wait_manifest_completed(profile_id: str, period: int, timeout: float = WAIT_SECONDS) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = _latest_run(profile_id)
        if period in (run.get("completed_periods") or []):
            return run
        time.sleep(0.05)
    pytest.fail(f"run manifest never recorded completed period {period}; runs={gcam_run.list_runs(profile_id)[:1]}")


def _failure(period: int, iterations: int | None = None) -> str:
    suffix = f" within set iteration {iterations}" if iterations is not None else ""
    return f"ERROR:Model did not solve period {period}{suffix}"


def _local_client() -> TestClient:
    return TestClient(api.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))


@pytest.mark.parametrize("value", [None, 0, 1, "true", "false", [], {}])
def test_http_rejects_non_boolean_stop_on_nonconvergence(model, value):
    with _local_client() as client:
        response = client.post(f"/api/profiles/{model}/run", json={"stop_on_nonconvergence": value})
    assert response.status_code == 400
    payload = response.json()
    assert payload["code"] == "invalid_input"
    assert payload["detail"] == "stop_on_nonconvergence 必须是布尔值。"


def test_http_accepts_false_and_missing_and_records_run(model, engine):
    engine.configure("success")
    with _local_client() as client:
        for body in ({}, {"stop_on_nonconvergence": False}):
            response = client.post(f"/api/profiles/{model}/run", json=body)
            assert response.status_code == 200, response.text
            job = _wait_job(response.json()["data"]["id"])
            assert job.status == "success", job.logs[-10:]
            run_id = job.result["run_id"]
            run = gcam_run.find_run(run_id)
            assert run["status"] == "success"
            assert run["stop_on_nonconvergence"] is False
            assert run["exit_reason"] == "completed"
            assert run["current_year"] is None
            assert run["results_available"] is True
            listed = client.get("/api/runs", params={"profile_id": model}).json()["data"]
            listed_run = next(item for item in listed if item["run_id"] == run["run_id"])
            detail = client.get(f"/api/runs/{run['run_id']}").json()["data"]
            for item in (listed_run, detail):
                assert item["stop_on_nonconvergence"] is False
                assert item["exit_reason"] == "completed"


def test_stop_on_nonconvergence_stops_at_second_failure_and_reports_reason(model, engine):
    engine.configure("seven_failures_hang")
    with _local_client() as client:
        response = client.post(f"/api/profiles/{model}/run", json={"stop_on_nonconvergence": True})
        assert response.status_code == 200, response.text
        job_id = response.json()["data"]["id"]
        proc = _wait_process(job_id)
        engine_handle = engine.wait_for_engine()
        job = _wait_job(job_id)
        assert job.status == "failed"

        run = _latest_run(model)
        assert run["status"] == "failed"
        assert run["stop_on_nonconvergence"] is True
        assert run["exit_reason"] == "nonconvergence_stop"
        assert run["current_year"] is None
        assert run["results_available"] is False
        assert run["failed_periods"] == [11, 12]
        alert = run["solver_alert"]
        assert alert["period"] == 12
        assert alert["year"] == 2055
        assert alert["iterations"] == 20183
        assert alert["severity"] == "critical"
        assert alert["consecutive_failed_periods"] == 2

        assert any("计算期 11" in line and "警告" in line for line in job.logs)
        assert any("计算期 12" in line and "严重" in line for line in job.logs)
        assert any("已按本次设置自动停止运行" in line for line in job.logs)

        # B10 round two: one consistent short sentence on every user-facing surface.
        assert NONCONVERGENCE_STOP_MESSAGE in (run.get("error") or "")
        assert EARLY_STOP_NO_RESULTS in (run.get("error") or "")
        assert EARLY_STOP_NO_RESULTS in job.error
        assert any(EARLY_STOP_NO_RESULTS in line for line in job.logs)

        listed = client.get("/api/runs", params={"profile_id": model}).json()["data"]
        listed_run = next(item for item in listed if item["run_id"] == run["run_id"])
        detail = client.get(f"/api/runs/{run['run_id']}").json()["data"]
        for item in (listed_run, detail):
            assert item["stop_on_nonconvergence"] is True
            assert item["exit_reason"] == "nonconvergence_stop"
            assert item["status"] == "failed"
            assert item["current_year"] is None
            assert item["results_available"] is False
            assert item["solver_alert"]["period"] == 12
            assert EARLY_STOP_NO_RESULTS in (item.get("error") or "")

    # Studio's own stop really terminated the whole owned process tree.
    assert _winapi.WaitForSingleObject(engine_handle, 0) == _winapi.WAIT_OBJECT_0
    assert proc.poll() is not None
    assert jobs.MANAGER.active_job(model) is None


def test_both_switches_off_runs_engine_to_completion(model, engine):
    engine.configure("seven_failures_finish")
    job = jobs.Job(id="default-off-job", kind="run", title="default off", profile_id=model)
    with pytest.raises(RuntimeError, match="模型计算期未收敛"):
        gcam_run.run_gcam(model, log_fn=job.log, process_cb=job.register_process)

    assert engine.finished_file.is_file(), "default false must let the engine finish"
    run = _latest_run(model)
    assert run["status"] == "failed"
    assert run["stop_on_nonconvergence"] is False
    assert run["exit_reason"] == "run_error"
    assert run["exit_code"] == 0
    assert run["solver_alert"]["period"] == 17
    assert run["solver_alert"]["consecutive_failed_periods"] == 7
    assert not any("自动停止" in line for line in job.logs)
    assert EARLY_STOP_NO_RESULTS not in job.error
    assert not any(EARLY_STOP_NO_RESULTS in line for line in job.logs)


def test_enabling_the_switch_without_a_trigger_keeps_the_normal_success_message(model, engine):
    engine.configure("success")
    with _local_client() as client:
        response = client.post(f"/api/profiles/{model}/run", json={"stop_on_nonconvergence": True})
        assert response.status_code == 200, response.text
        job = _wait_job(response.json()["data"]["id"])
        assert job.status == "success", job.logs[-10:]
        run = _latest_run(model)
        assert run["status"] == "success"
        assert run["exit_reason"] == "completed"
        assert run["stop_on_nonconvergence"] is True
        assert EARLY_STOP_NO_RESULTS not in (run.get("error") or "")
        assert EARLY_STOP_NO_RESULTS not in job.error
        assert not any(EARLY_STOP_NO_RESULTS in line for line in job.logs)


def test_duplicate_silent_and_isolated_failures_never_request_stop(tmp_path):
    run_dir = tmp_path / "runs" / "quiet"
    meta = {"status": "running", "stage": "solve", "failed_periods": [],
            "completed_periods": [], "calibration_warnings": [], "period_years": []}
    tracker = run_progress.RunProgressTracker(
        run_dir, meta, throttle_seconds=60.0, stop_on_nonconvergence=True,
    )
    dispatch = gcam_run._DispatchEvidence()

    def observe(line: str) -> None:
        tracker.observe_line(line, dispatch)

    observe("Model run beginning.")
    observe("Period 11: 2050")
    observe(_failure(11, 20017))
    observe(_failure(11, 20017))
    observe(_failure(11, 20017))
    observe("Model did not calibrate successfully in period 5")
    observe("Timeout waiting for the model process.")
    observe("Summary: Model did not solve period 11 within set iteration 20017")
    observe("Model did not solve periods 11 and 12")
    assert tracker.stop_requested is False

    # A non-adjacent period starts a fresh warning, not a stop.
    observe("Period 13: 2060")
    observe(_failure(13, 20111))
    assert tracker.stop_requested is False

    # A successful period also breaks the sequence.
    observe("Model solved normally. Iterations period 13: 42")
    observe("Period 14: 2065")
    observe(_failure(14, 20029))
    assert tracker.stop_requested is False


def test_success_gap_and_cross_dispatch_reset_before_stop(tmp_path):
    run_dir = tmp_path / "runs" / "sequence"
    meta = {"status": "running", "stage": "solve", "failed_periods": [],
            "completed_periods": [], "calibration_warnings": [], "period_years": []}
    tracker = run_progress.RunProgressTracker(
        run_dir, meta, throttle_seconds=60.0, stop_on_nonconvergence=True,
    )
    dispatch = gcam_run._DispatchEvidence()

    def observe(line: str) -> None:
        tracker.observe_line(line, dispatch)

    observe("Policy Target Runner:  scenario dispatch #1")
    observe("Model run beginning.")
    observe("Period 11: 2050")
    observe(_failure(11, 20017))
    assert tracker.stop_requested is False

    # A new dispatch resets continuity: one failure there is not a stop.
    observe("Policy Target Runner:  scenario dispatch #2")
    observe("Model run beginning.")
    observe("Period 12: 2055")
    observe(_failure(12, 20183))
    assert tracker.stop_requested is False

    # Success then a lone failure, still no stop.
    observe("Model solved normally. Iterations period 12: 42")
    observe("Period 13: 2060")
    observe(_failure(13, 20111))
    assert tracker.stop_requested is False

    # Only a newly produced adjacent pair in the same dispatch stops.
    observe("Period 14: 2065")
    observe(_failure(14, 20029))
    assert tracker.stop_requested is True


def test_real_excerpt_stops_after_period_12_without_reaching_later_failures(tmp_path):
    """Colleague's dispatch #1 excerpt: 11/2050=20017, 12/2055=20183, then more."""
    run_dir = tmp_path / "runs" / "excerpt"
    meta = {"status": "running", "stage": "solve", "failed_periods": [],
            "completed_periods": [], "calibration_warnings": [],
            "period_years": [1975, 1990, 2005, 2010, 2015, 2021, 2025,
                             2030, 2035, 2040, 2045, 2050, 2055, 2060,
                             2065, 2070, 2075, 2080]}
    tracker = run_progress.RunProgressTracker(
        run_dir, meta, throttle_seconds=60.0, stop_on_nonconvergence=True,
    )
    dispatch = gcam_run._DispatchEvidence()
    logs: list[str] = []

    def observe(line: str) -> None:
        tracker.observe_line(line, dispatch, log_fn=logs.append)

    observe("Policy Target Runner:  scenario dispatch #1")
    observe("Model run beginning.")
    seen = []
    for period, year, iterations in (
        (11, 2050, 20017), (12, 2055, 20183), (13, 2060, 20111),
        (14, 2065, 20029), (15, 2070, 20201), (16, 2075, 20014),
        (17, 2080, 20043),
    ):
        observe(f"Period {period}: {year}")
        observe(_failure(period, iterations))
        seen.append(tracker.stop_requested)
        if tracker.stop_requested:
            break

    assert seen == [False, True], "must stop at the second adjacent failure"
    assert meta["failed_periods"] == [11, 12]
    assert meta["solver_alert"]["period"] == 12
    assert meta["solver_alert"]["year"] == 2055
    assert meta["solver_alert"]["iterations"] == 20183
    assert len([line for line in logs if "未收敛" in line and "建议取消" in line]) == 2
    assert any("已按本次设置自动停止运行" in line for line in logs)


def test_user_cancel_is_not_reported_as_automatic_stop_and_releases_busy(model, engine):
    engine.configure("hang")
    with _local_client() as client:
        response = client.post(f"/api/profiles/{model}/run", json={"stop_on_nonconvergence": True})
        assert response.status_code == 200, response.text
        job_id = response.json()["data"]["id"]
        engine.wait_for_engine()

        cancelled = client.post(f"/api/jobs/{job_id}/cancel")
        assert cancelled.status_code == 200
        job = _wait_job(job_id)
        assert job.status == "cancelled"

        run = _latest_run(model)
        assert run["status"] == "cancelled"
        assert run["exit_reason"] == "user_cancelled"
        assert run["stop_on_nonconvergence"] is True
        assert run["current_year"] is None
        assert run["results_available"] is False
        assert EARLY_STOP_NO_RESULTS not in (run.get("error") or "")
        assert EARLY_STOP_NO_RESULTS not in job.error
        assert jobs.MANAGER.active_job(model) is None

        # The model lock and job slot are free for the next task.
        engine.configure("success")
        follow_up = client.post(f"/api/profiles/{model}/run", json={})
        assert follow_up.status_code == 200, follow_up.text
        follow_job = _wait_job(follow_up.json()["data"]["id"])
        assert follow_job.status == "success", follow_job.logs[-10:]
        assert _latest_run(model)["exit_reason"] == "completed"


def test_external_engine_termination_reports_process_exit(model, engine):
    engine.configure("hang")
    with _local_client() as client:
        response = client.post(f"/api/profiles/{model}/run", json={})
        assert response.status_code == 200, response.text
        job_id = response.json()["data"]["id"]
        proc = _wait_process(job_id)
        engine_handle = engine.wait_for_engine()

        # End both the test launcher and engine externally via their own handles.
        assert proc.poll() is None
        proc.kill()
        engine.terminate_engine()
        job = _wait_job(job_id)
        assert job.status == "failed"

        run = _latest_run(model)
        assert run["status"] == "failed"
        assert run["exit_reason"] == "process_exit"
        assert isinstance(run["exit_code"], int) and run["exit_code"] != 0
        assert run["current_year"] is None
        assert run["results_available"] is False
        assert run["stop_on_nonconvergence"] is False
        assert "自动停止" not in (run.get("error") or "")

        listed = client.get("/api/runs", params={"profile_id": model}).json()["data"]
        listed_run = next(item for item in listed if item["run_id"] == run["run_id"])
        detail = client.get(f"/api/runs/{run['run_id']}").json()["data"]
        for item in (listed_run, detail):
            assert item["exit_reason"] == "process_exit"
            assert item["current_year"] is None
            assert item["results_available"] is False
        assert _winapi.WaitForSingleObject(engine_handle, 0) == _winapi.WAIT_OBJECT_0
        assert proc.poll() is not None
        assert jobs.MANAGER.active_job(model) is None

        # The externally ended run does not block the next task.
        engine.configure("success")
        follow_up = client.post(f"/api/profiles/{model}/run", json={})
        assert follow_up.status_code == 200, follow_up.text
        follow_job = _wait_job(follow_up.json()["data"]["id"])
        assert follow_job.status == "success", follow_job.logs[-10:]


def test_automatic_stop_message_is_persisted_and_read_back_via_api_and_job_sse(model, engine):
    engine.configure("seven_failures_hang")
    with _local_client() as client:
        response = client.post(f"/api/profiles/{model}/run", json={"stop_on_nonconvergence": True})
        assert response.status_code == 200, response.text
        job_id = response.json()["data"]["id"]
        job = _wait_job(job_id)
        assert job.status == "failed"
        assert job.error == NONCONVERGENCE_STOP_MESSAGE
        assert EARLY_STOP_NO_RESULTS in job.error

        # Job detail is a real read-back of the persisted/retained job log.
        detail = client.get(f"/api/jobs/{job_id}").json()["data"]
        assert detail["status"] == "failed"
        assert detail["error"] == NONCONVERGENCE_STOP_MESSAGE
        assert any(EARLY_STOP_NO_RESULTS in line for line in detail.get("logs") or [])

        # The same job log is what the SSE stream replays.
        with client.stream("GET", f"/api/jobs/{job_id}/events") as stream:
            assert stream.status_code == 200
            events = "".join(stream.iter_text())
        assert "event: done" in events
        assert EARLY_STOP_NO_RESULTS in events

        run = _latest_run(model)
        assert run["exit_reason"] == "nonconvergence_stop"
        assert NONCONVERGENCE_STOP_MESSAGE in (run.get("error") or "")
        listed = client.get("/api/runs", params={"profile_id": model}).json()["data"]
        listed_run = next(item for item in listed if item["run_id"] == run["run_id"])
        run_detail = client.get(f"/api/runs/{run['run_id']}").json()["data"]
        for item in (listed_run, run_detail):
            assert item["exit_reason"] == "nonconvergence_stop"
            assert EARLY_STOP_NO_RESULTS in (item.get("error") or "")
            assert item["results_available"] is False


def test_external_kill_mid_dispatch_with_truncated_target_log_reports_process_exit(model, engine):
    """Colleague replay: period 11 failed, period 12 still solving, no final status."""
    _setup_find_path(model, component_xml=_valid_link())
    engine.configure("target_truncated_hang", previous_failure=True)
    with _local_client() as client:
        response = client.post(f"/api/profiles/{model}/run", json={})
        assert response.status_code == 200, response.text
        job_id = response.json()["data"]["id"]
        engine.wait_for_ready()
        _wait_manifest_failure(model, 11)

        engine.terminate_engine()
        job = _wait_job(job_id)
        assert job.status == "failed"

        run = _latest_run(model)
        assert run["status"] == "failed"
        assert run["exit_reason"] == "process_exit"
        assert run["exit_code"] == 1
        assert run["current_year"] is None
        assert run["failed_periods"] == [11]
        assert run["solver_alert"]["period"] == 11
        assert run["target_outcome"] == "unconfirmed"
        assert run["target_status"] == "unconfirmed"
        assert run["results_available"] is False

        listed = client.get("/api/runs", params={"profile_id": model}).json()["data"]
        listed_run = next(item for item in listed if item["run_id"] == run["run_id"])
        detail = client.get(f"/api/runs/{run['run_id']}").json()["data"]
        for item in (listed_run, detail):
            assert item["exit_reason"] == "process_exit"
            assert item["exit_code"] == 1
            assert item["current_year"] is None
            assert item["failed_periods"] == [11]
            assert item["solver_alert"]["period"] == 11
            assert item["target_outcome"] == "unconfirmed"
            assert item["results_available"] is False
        assert jobs.MANAGER.active_job(model) is None

        # The lock and job slot are free for the next task.
        engine.configure("target_success")
        follow_up = client.post(f"/api/profiles/{model}/run", json={})
        assert follow_up.status_code == 200, follow_up.text
        follow_job = _wait_job(follow_up.json()["data"]["id"])
        assert follow_job.status == "success", follow_job.logs[-10:]
        assert _latest_run(model)["exit_reason"] == "completed"


def test_external_kill_without_history_failure_also_reports_process_exit(model, engine):
    _setup_find_path(model, component_xml=_valid_link())
    engine.configure("target_truncated_hang", previous_failure=False)
    with _local_client() as client:
        response = client.post(f"/api/profiles/{model}/run", json={})
        assert response.status_code == 200, response.text
        job_id = response.json()["data"]["id"]
        engine.wait_for_ready()
        _wait_manifest_completed(model, 11)

        engine.terminate_engine()
        job = _wait_job(job_id)
        assert job.status == "failed"

        run = _latest_run(model)
        assert run["exit_reason"] == "process_exit"
        assert run["exit_code"] == 1
        assert run["failed_periods"] == []
        assert run["current_year"] is None
        assert run["target_outcome"] == "unconfirmed"
        assert run["results_available"] is False
        assert jobs.MANAGER.active_job(model) is None


@pytest.mark.parametrize("find_path", [False, True], ids=["no_target", "target_status_1"])
def test_external_exit_during_output_reports_process_exit_and_blocks_queries(model, engine, find_path):
    if find_path:
        _setup_find_path(model, component_xml=_valid_link())
    engine.configure("output_hang", find_path=find_path)
    with _local_client() as client:
        response = client.post(f"/api/profiles/{model}/run", json={})
        assert response.status_code == 200, response.text
        job_id = response.json()["data"]["id"]
        engine.wait_for_ready()
        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline:
            run = _latest_run(model)
            if run["stage"] == "output":
                break
            time.sleep(0.05)
        assert run["stage"] == "output"
        assert run["status"] == "running"
        assert run["all_periods_solved"] is True
        assert (Path(run["db"]) / "tbl.basex").is_file()
        if find_path:
            target_log = Path(run["run_dir"]) / "logs" / "target_finder_log.txt"
            assert gcam_run._read_final_target(target_log) == ("1", None)

        engine.terminate_engine(exit_code=15)
        _wait_job(job_id)
        job = client.get(f"/api/jobs/{job_id}")
        assert job.status_code == 200, job.text
        assert job.json()["data"]["status"] == "failed"
        assert jobs.MANAGER.active_job(model) is None

        run_id = run["run_id"]
        response = client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200, response.text
        detail = response.json()["data"]
        expected = {
            "status": "failed",
            "exit_reason": "process_exit",
            "exit_code": 15,
            "stage": "output",
            "failed_periods": [],
            "calibration_warnings": [],
            "current_year": None,
            "results_available": False,
            "result_scope": "unavailable",
            "allowed_uses": [],
        }
        assert {key: detail[key] for key in expected} == expected
        assert "自动停止" not in (detail.get("error") or "")
        query = client.post(f"/api/runs/{run_id}/query", json={})
        assert query.status_code == 400, query.text
        assert "尚未成功完成" in query.json()["detail"]

        # A successful submission and run also verify the model lock was released.
        engine.configure("target_success" if find_path else "success")
        follow_up = client.post(f"/api/profiles/{model}/run", json={})
        assert follow_up.status_code == 200, follow_up.text
        follow_job = _wait_job(follow_up.json()["data"]["id"])
        assert follow_job.status == "success", follow_job.logs[-10:]


def test_normal_target_failure_with_status_zero_stays_run_error_and_keeps_diagnostic_db(model, engine):
    _setup_find_path(model, component_xml=_valid_link())
    engine.configure("target_status_zero_solved")
    with _local_client() as client:
        response = client.post(f"/api/profiles/{model}/run", json={})
        assert response.status_code == 200, response.text
        job = _wait_job(response.json()["data"]["id"])
        assert job.status == "failed"

        run = _latest_run(model)
        assert run["status"] == "failed"
        assert run["exit_reason"] == "run_error"
        assert run["exit_code"] == 1
        assert run["target_status"] == "0"
        assert run["target_outcome"] == "not_achieved"
        # A complete, fully solved trial database remains diagnostic-queryable.
        assert run["results_available"] is True
        assert run["result_note"]
        response = client.get(f"/api/runs/{run['run_id']}")
        assert response.status_code == 200, response.text
        detail = response.json()["data"]
        assert detail["results_available"] is True
        assert detail["result_scope"] == "diagnostic"


def test_only_explicit_current_dispatch_evidence_classifies_a_nonzero_exit_as_run_error():
    dispatch = gcam_run._DispatchEvidence()
    for line in (
        "Model run beginning.",
        "Period 11: 2050",
        "ERROR:Model did not solve period 11 within set iteration 20017",
        "Period 12: 2055",
    ):
        dispatch.observe(line)
    assert dispatch.nonconvergence_summary is False

    meta = {
        "exit_code": 1,
        "failed_periods": [11],
        "target_error": "目标搜索日志缺少最终状态，可能尚未完成或被截断，不能确认达标。",
        "target_error_source": "status_log",
    }
    assert gcam_run._failure_exit_reason(
        meta, RuntimeError("unexpected exit"), False,
        dispatch=dispatch, final_target_status=None,
    ) == "process_exit"

    dispatch.observe("The following model periods did not solve: 11,")
    assert dispatch.nonconvergence_summary is False

    # GCAM's final failed-period summary is explicit evidence of nonconvergence.
    dispatch.observe("The following model periods did not solve: 11, 12")
    assert dispatch.nonconvergence_summary is True
    assert gcam_run._failure_exit_reason(
        meta, RuntimeError("unexpected exit"), False,
        dispatch=dispatch, final_target_status=None,
    ) == "run_error"

    # A new dispatch resets the failed-period summary.
    dispatch.observe("Policy Target Runner:  scenario dispatch #2")
    assert dispatch.nonconvergence_summary is False

    # Explicit solver errors and final status 0 both establish a business failure.
    solver = gcam_run._DispatchEvidence()
    solver.observe("Model run beginning.")
    assert gcam_run._failure_exit_reason(
        {"exit_code": 1, "target_error": "求解器给出了无效的试算价格。", "target_error_source": "solver"},
        RuntimeError("unexpected exit"), False, dispatch=solver,
    ) == "run_error"
    assert gcam_run._failure_exit_reason(
        {"exit_code": 1}, RuntimeError("unexpected exit"), False, final_target_status="0",
    ) == "run_error"

    dispatch.observe("All model periods solved correctly.")
    dispatch.observe("Starting output to XML Database.")
    assert gcam_run._failure_exit_reason(
        {"exit_code": 1}, RuntimeError("unexpected exit"), False,
        dispatch=dispatch, final_target_status=None,
    ) == "process_exit"

    # Auto-stop and user cancellation keep priority.
    assert gcam_run._failure_exit_reason(
        {"exit_code": 1}, NonconvergenceStop("x"), False,
    ) == "nonconvergence_stop"
    assert gcam_run._failure_exit_reason(
        {"exit_code": 1}, RuntimeError("cancelled"), True,
    ) == "user_cancelled"


def test_generic_truncation_hint_does_not_claim_target_failure(model):
    run_dir = profiles.profile_dir(model) / "runs" / "truncated-hint"
    run_dir.mkdir(parents=True)
    database = run_dir / "database_basexdb"
    database.mkdir()
    (database / "tbl.basex").write_bytes(b"fixture")
    (run_dir / "gcam.log").write_text(
        "Model run beginning.\nPeriod 21: 2100\n"
        "Model solved normally. Iterations period 21: 10\n"
        "All model periods solved correctly.\n",
        encoding="utf-8",
    )
    manifest = {
        "run_id": "truncated-hint",
        "profile_id": model,
        "status": "success",
        "stage": "complete",
        "created_at": "2025-01-01T00:00:00+00:00",
        "run_dir": str(run_dir),
        "db": str(database),
        "find_path": True,
        "failed_periods": [],
        "completed_periods": [],
        "period_years": [],
        "current_year": None,
        "target_error": "目标搜索日志缺少最终状态，可能尚未完成或被截断（需要最终 status 1），不能确认达标。",
        "target_error_source": "status_log",
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    run = gcam_run.find_run("truncated-hint")
    assert run["status"] == "failed"
    assert run["target_outcome"] == "unconfirmed"
    assert run["target_status"] == "unconfirmed"
    assert run["results_available"] is False
    assert "result_note" not in run


def test_old_manifest_echoes_false_and_null_without_guessing(model, tmp_path):
    run_dir = profiles.profile_dir(model) / "runs" / "legacy-b10"
    run_dir.mkdir(parents=True)
    manifest = {
        "run_id": "legacy-b10",
        "profile_id": model,
        "status": "success",
        "stage": "complete",
        "created_at": "2025-01-01T00:00:00+00:00",
        "run_dir": str(run_dir),
        "failed_periods": [],
        "completed_periods": [],
        "period_years": [],
        "current_year": None,
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    listed = gcam_run.find_run("legacy-b10")
    assert listed["stop_on_nonconvergence"] is False
    assert listed["exit_reason"] is None
    with _local_client() as client:
        detail = client.get("/api/runs/legacy-b10").json()["data"]
    assert detail["stop_on_nonconvergence"] is False
    assert detail["exit_reason"] is None


def test_dry_run_keeps_null_exit_reason_and_echoes_choice(model):
    with _local_client() as client:
        response = client.post(
            f"/api/profiles/{model}/run",
            json={"dry_run": True, "stop_on_nonconvergence": True},
        )
        assert response.status_code == 200, response.text
        job = _wait_job(response.json()["data"]["id"])
        assert job.status == "success", job.logs[-10:]
        run_id = job.result["run_id"]

        run = client.get(f"/api/runs/{run_id}").json()["data"]
        assert run["status"] == "dry-run"
        assert run["stop_on_nonconvergence"] is True
        assert run["exit_reason"] is None
        assert run["current_year"] is None
        assert run["results_available"] is False
        listed = client.get("/api/runs", params={"profile_id": model}).json()["data"]
        listed_run = next(item for item in listed if item["run_id"] == run_id)
        assert listed_run["stop_on_nonconvergence"] is True
        assert listed_run["exit_reason"] is None


def test_running_manifest_exit_reason_remains_null(model):
    run_dir = profiles.profile_dir(model) / "runs" / "still-running"
    run_dir.mkdir(parents=True)
    manifest = {
        "run_id": "still-running",
        "profile_id": model,
        "status": "running",
        "stage": "solve",
        "created_at": "2025-01-01T00:00:00+00:00",
        "run_dir": str(run_dir),
        "failed_periods": [],
        "completed_periods": [],
        "period_years": [],
        "current_year": 2050,
        "exit_reason": "completed",  # stale/contradictory evidence is ignored
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    running = gcam_run.find_run("still-running")
    assert running["status"] == "running"
    assert running["exit_reason"] is None
