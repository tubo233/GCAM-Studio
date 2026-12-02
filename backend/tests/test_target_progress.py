from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app.services import processes
from backend.app.services.processes import run_streaming
from backend.app.services.target_progress import TargetProgressMonitor

TARGET_LOG = "target_finder_log.txt"


def _log_path(tmp_path: Path, name: str = "run") -> Path:
    return tmp_path / name / "logs" / TARGET_LOG


def _header(target: str = "4.5", scenario: str = "Demo") -> str:
    return (
        f"Starting new scenario: {scenario}\n\n"
        f"Setting up scenario: name= {scenario}\n"
        "target type: forcing\n"
        "tax name: CO2_LTG\n"
        f"target value: {target}\n\n"
        "Solving for the initial target. Performing the baseline run.\n"
    )


def _baseline(year: int = 2061, current: str = "5.91294", target: str = "4.5") -> str:
    # Real GCAM repeats the baseline status several times.
    return (
        "Policy Target Runner:  scenario dispatch #0\n\n"
        "Currently 31.3987 percent away from the forcing target.\n"
        f"Current: {current} Target: {target} In year: {year}\n"
        "Currently 31.3987 percent away from the forcing target.\n"
        f"Current: {current} Target: {target} In year: {year}\n"
        "Currently 31.3987 percent away from the forcing target.\n"
        f"Current: {current} Target: {target} In year: {year}\n"
    )


def _initial_block(
    iteration: int,
    dispatch: int,
    price: str,
    current: str,
    *,
    year: int = 2100,
    target: str = "4.5",
    complete: bool = True,
) -> str:
    return (
        f"Attempting to solve target. Iteration: {iteration} "
        f"The current trial is: ({price}, -1); (1, 0)\n"
        f"Iteration {iteration} trial value = {price}\n"
        f"Policy Target Runner:  scenario dispatch #{dispatch}\n\n"
        + ("Scenario run complete.  Return status = 0\n" if complete else "")
        + "Currently 45.0 percent away from the forcing target.\n"
        + f"Current: {current} Target: {target} In year: {year}\n"
    )


def _future_block(
    iteration: int,
    dispatch: int,
    price: str,
    current: str,
    *,
    year: int = 2100,
    target: str = "4.5",
) -> str:
    # Future-target runs do not print "Scenario run complete" or an
    # "Iteration ... trial value" line; the solver's next-trial line is the
    # only place carrying the price.
    return (
        f"Attempting to solve target. Iteration: {iteration} "
        f"The current trial is: ({price}, -1); (1, 0)\n"
        f"Policy Target Runner:  scenario dispatch #{dispatch}\n\n"
        "Currently 45.0 percent away from the forcing target.\n"
        f"Current: {current} Target: {target} In year: {year}\n"
    )


def _monitor(tmp_path: Path, name: str = "run") -> tuple[TargetProgressMonitor, list[str], Path]:
    messages: list[str] = []
    path = _log_path(tmp_path, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    return TargetProgressMonitor(path, messages.append), messages, path


def test_plateau_emits_exactly_one_chinese_notice(tmp_path):
    monitor, messages, log = _monitor(tmp_path)
    log.write_text(
        _header()
        + _baseline()
        + _initial_block(1, 1, "5", "6.5556")
        + _initial_block(2, 2, "0.0290576", "6.5556"),
        encoding="utf-8",
    )
    assert len(monitor.poll()) == 1
    assert len(messages) == 1
    message = messages[0]
    assert "2100" in message
    assert "6.5556" in message
    assert "5" in message
    assert "0.0290576" in message
    assert "继续求解" in message
    assert "不会终止进程" in message

    # A third identical target value at yet another price must not repeat it.
    with log.open("a", encoding="utf-8") as handle:
        handle.write(_initial_block(3, 3, "0.232461", "6.5556"))
    assert monitor.poll() == []
    assert len(messages) == 1


def test_baseline_repeats_and_zero_trial_are_not_counted(tmp_path):
    monitor, messages, log = _monitor(tmp_path)
    log.write_text(
        _header()
        + _baseline()
        + _initial_block(1, 1, "0", "5.91294")
        + _initial_block(2, 2, "1", "5.91294"),
        encoding="utf-8",
    )
    assert monitor.poll() == []

    with log.open("a", encoding="utf-8") as handle:
        handle.write(_initial_block(3, 3, "2", "5.91294"))
    assert len(monitor.poll()) == 1
    assert "试算碳价 1 与 2" in messages[0]


def test_incomplete_initial_dispatch_is_not_counted(tmp_path):
    monitor, messages, log = _monitor(tmp_path)
    log.write_text(
        _header()
        + _baseline()
        + _initial_block(1, 1, "1", "6.5")
        + _initial_block(2, 2, "2", "6.5", complete=False),
        encoding="utf-8",
    )
    # The second dispatch has a trial and a status line but no completion
    # marker in this initial-target stage, so it must not join the series.
    assert monitor.poll() == []
    assert messages == []

    with log.open("a", encoding="utf-8") as handle:
        handle.write(_initial_block(3, 3, "3", "6.5"))
    assert len(monitor.poll()) == 1
    assert "试算碳价 1 与 3" in messages[0]


def test_stage_switch_does_not_join_initial_and_future_series(tmp_path):
    monitor, messages, log = _monitor(tmp_path)
    log.write_text(
        _header()
        + _baseline()
        + _initial_block(1, 1, "1", "6.5")
        + "Target value was found by search algorithm in 2 iterations.\n"
        + "Solving future target for period 5.\n"
        "Policy Target Runner:  scenario dispatch #2\n\n"
        "Current: 6.5 Target: 4.5 In year: 2100\n",
        encoding="utf-8",
    )
    assert monitor.poll() == []

    # First future-target trial: if the initial-stage series leaked in, this
    # would look like two different prices with the same value.
    with log.open("a", encoding="utf-8") as handle:
        handle.write(_future_block(1, 3, "2", "6.5"))
    assert monitor.poll() == []
    assert messages == []

    with log.open("a", encoding="utf-8") as handle:
        handle.write(_future_block(2, 4, "3", "6.5"))
    assert len(monitor.poll()) == 1
    assert "2100" in messages[0]


def test_year_switch_does_not_join_series(tmp_path):
    monitor, messages, log = _monitor(tmp_path)
    log.write_text(
        _header()
        + _baseline()
        + _initial_block(1, 1, "1", "6.5", year=2061)
        + _initial_block(2, 2, "2", "6.5", year=2100),
        encoding="utf-8",
    )
    assert monitor.poll() == []
    assert messages == []

    with log.open("a", encoding="utf-8") as handle:
        handle.write(_initial_block(3, 3, "3", "6.5", year=2100))
    assert len(monitor.poll()) == 1
    assert "2100" in messages[0]
    assert "试算碳价 2 与 3" in messages[0]


def test_target_switch_does_not_join_series(tmp_path):
    monitor, messages, log = _monitor(tmp_path)
    log.write_text(
        _header()
        + _baseline()
        + _initial_block(1, 1, "1", "6.5")
        + _header(target="3.7", scenario="Second")
        + _baseline(current="6.5", target="3.7")
        + _initial_block(1, 1, "2", "6.5", target="3.7"),
        encoding="utf-8",
    )
    assert monitor.poll() == []
    assert messages == []

    with log.open("a", encoding="utf-8") as handle:
        handle.write(_initial_block(2, 2, "3", "6.5", target="3.7"))
    assert len(monitor.poll()) == 1
    assert "目标 3.7" in messages[0]


def test_partial_line_and_replaced_file_are_handled(tmp_path):
    monitor, messages, log = _monitor(tmp_path)
    # No target log yet: polling must be a harmless no-op.
    assert monitor.poll() == []

    text = _header() + _baseline() + _initial_block(1, 1, "1", "6.5")
    log.write_text(
        text + "Attempting to solve target. Iteration: 2 The current trial is: (2",
        encoding="utf-8",
    )
    # The half line is retained, not parsed as a trial price.
    assert monitor.poll() == []

    with log.open("a", encoding="utf-8") as handle:
        handle.write(", -1); (1, 0)\nIteration 2 trial value = 2\n")
        handle.write("Policy Target Runner:  scenario dispatch #2\n\n")
        handle.write("Scenario run complete.  Return status = 0\n")
        handle.write("Current: 6.5 Target: 4.5 In year: 2100\n")
    assert len(monitor.poll()) == 1
    assert len(messages) == 1

    # Replace/truncate the log for a new run.  Old observations must not be
    # joined to the new file.
    log.write_text(
        _header(scenario="Replacement") + _baseline() + _initial_block(1, 1, "7", "6.5"),
        encoding="utf-8",
    )
    assert monitor.poll() == []
    with log.open("a", encoding="utf-8") as handle:
        handle.write(_initial_block(2, 2, "7", "6.5"))
    assert monitor.poll() == []
    assert len(messages) == 1


def test_near_convergence_and_different_values_do_not_warn(tmp_path):
    monitor, messages, log = _monitor(tmp_path, "near")
    log.write_text(
        _header()
        + _baseline()
        + _initial_block(1, 1, "1", "4.50001")
        + _initial_block(2, 2, "2", "4.50001"),
        encoding="utf-8",
    )
    assert monitor.poll() == []
    assert messages == []

    # Values that differ at the logged precision are not a plateau.
    monitor2, messages2, log2 = _monitor(tmp_path, "different")
    log2.write_text(
        _header()
        + _baseline()
        + _initial_block(1, 1, "1", "6.5556")
        + _initial_block(2, 2, "2", "6.55561"),
        encoding="utf-8",
    )
    assert monitor2.poll() == []
    assert messages2 == []

    # Different decimal spellings of the same value do not hide a plateau.
    monitor3, messages3, log3 = _monitor(tmp_path, "rounding")
    log3.write_text(
        _header()
        + _baseline()
        + _initial_block(1, 1, "1", "6.5556")
        + _initial_block(2, 2, "2", "6.55560"),
        encoding="utf-8",
    )
    assert len(monitor3.poll()) == 1
    assert len(messages3) == 1


def test_run_streaming_calls_on_tick_while_stdout_is_quiet(tmp_path, monkeypatch):
    monkeypatch.setattr(processes, "TICK_INTERVAL_SECONDS", 0.1)
    ticks: list[float] = []
    code = run_streaming(
        [sys.executable, "-c", "import time; time.sleep(1.2)"],
        cwd=tmp_path,
        env=os.environ.copy(),
        log_path=tmp_path / "quiet.log",
        on_tick=lambda: ticks.append(time.monotonic()),
        timeout=5,
    )
    assert code == 0
    assert len(ticks) >= 2


def test_on_tick_error_does_not_fail_the_run(tmp_path, monkeypatch):
    monkeypatch.setattr(processes, "TICK_INTERVAL_SECONDS", 0.05)

    def broken_tick() -> None:
        raise RuntimeError("watcher failed")

    code = run_streaming(
        [sys.executable, "-c", "import time; time.sleep(0.7)"],
        cwd=tmp_path,
        env=os.environ.copy(),
        log_path=tmp_path / "broken-tick.log",
        on_tick=broken_tick,
        timeout=5,
    )
    assert code == 0


def test_on_tick_does_not_change_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(processes, "TICK_INTERVAL_SECONDS", 0.05)
    with pytest.raises(TimeoutError):
        run_streaming(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            cwd=tmp_path,
            env=os.environ.copy(),
            log_path=tmp_path / "tick-timeout.log",
            on_tick=lambda: None,
            timeout=0.2,
        )


REAL_TARGET_FINDER_LOG = """2026-17-11:16:31:01

Starting new scenario: Reference
Setting up scenario: name=
target type: forcing
tax name: CO2_LTG
target value: 4.5

Solving for the initial target. Performing the baseline run.
Policy Target Runner:  scenario dispatch #0

Currently 31.3987 percent away from the forcing target.
Current: 5.91294 Target: 4.5 In year: 2061
Currently 31.3987 percent away from the forcing target.
Current: 5.91294 Target: 4.5 In year: 2061
Constructing a Secanter. Initial points: (5, -1); (1, 31.3987)
Currently 31.3987 percent away from the forcing target.
Current: 5.91294 Target: 4.5 In year: 2061
Current trial status is 31.3987
Returning initial guess.
Attempting to solve target. Iteration: 1 The current trial is: (5, -1); (1, 31.3987)
Iteration 1 trial value = 5
Policy Target Runner:  scenario dispatch #1

Scenario run complete.  Return status = 0
Currently 45.6801 percent away from the forcing target.
Current: 6.5556 Target: 4.5 In year: 2100
Current trial status is 45.6801
Attempting to solve target. Iteration: 2 The current trial is: (0.0290576, -1); (5, 45.6801)
Iteration 2 trial value = 0.0290576
Policy Target Runner:  scenario dispatch #2

Scenario run complete.  Return status = 0
Currently 45.8615 percent away from the forcing target.
Current: 6.56377 Target: 4.5 In year: 2100
Current trial status is 45.8615
Attempting to solve target. Iteration: 3 The current trial is: (0.0581152, -1); (0.0290576, 45.8615)
Iteration 3 trial value = 0.0581152
Policy Target Runner:  scenario dispatch #3

Scenario run complete.  Return status = 0
Currently 45.6846 percent away from the forcing target.
Current: 6.55581 Target: 4.5 In year: 2100
Current trial status is 45.6846
Attempting to solve target. Iteration: 4 The current trial is: (0.11623, -1); (0.0581152, 45.6846)
Iteration 4 trial value = 0.11623
Policy Target Runner:  scenario dispatch #4

Scenario run complete.  Return status = 0
Currently 45.6715 percent away from the forcing target.
Current: 6.55522 Target: 4.5 In year: 2100
Current trial status is 45.6715
Attempting to solve target. Iteration: 5 The current trial is: (0.232461, -1); (0.11623, 45.6715)
Iteration 5 trial value = 0.232461
Policy Target Runner:  scenario dispatch #5

Scenario run complete.  Return status = 0
Currently 45.6719 percent away from the forcing target.
Current: 6.55524 Target: 4.5 In year: 2100
Current trial status is 45.6719
Attempting to solve target. Iteration: 6 The current trial is: (0, -1); (0.232461, 45.6719)
Iteration 6 trial value = 0
Policy Target Runner:  scenario dispatch #6

Scenario run complete.  Return status = 0
Currently 45.6714 percent away from the forcing target.
Current: 6.55521 Target: 4.5 In year: 2100
Current trial status is 45.6714
Attempting to solve target. Iteration: 7 The current trial is: (0, -1); (0, 45.6714)
Iteration 7 trial value = 0
Policy Target Runner:  scenario dispatch #7

Scenario run complete.  Return status = 0
Currently 45.6719 percent away from the forcing target.
Current: 6.55524 Target: 4.5 In year: 2100
Current trial status is 45.6719
Attempting to solve target. Iteration: 8 The current trial is: (-nan(ind), -1); (0, 45.6719)
ERROR:Failed due to invalid trial price generated by solver.
Target finding for all years completed with status 0.
"""


def test_real_target_finder_log_sample_stays_silent(tmp_path):
    """The real sample oscillates instead of plateauing; no false reminder."""
    monitor, messages, log = _monitor(tmp_path, "real")
    log.write_text(REAL_TARGET_FINDER_LOG, encoding="utf-8")
    assert monitor.poll(final=True) == []
    assert messages == []
