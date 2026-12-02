"""Conservative progress reminders for a GCAM policy-target search.

Only the ``target_finder_log.txt`` belonging to the current run directory is
read.  GCAM writes that file incrementally and may stay quiet on stdout for a
long time while it is trying a new trial price, so the monitor is designed to
be polled from ``run_streaming(..., on_tick=...)``.

The monitor never stops or signals the model process.  It only turns a clear
"trial price changed twice while the target value did not move" pattern into a
single Chinese log message.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable

_DEFAULT_NEAR_TARGET_FRACTION = Decimal("0.02")
_TARGET_LOG_NAME = "target_finder_log.txt"
_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"

_START_RE = re.compile(r"^Starting new scenario:")
_SETUP_RE = re.compile(r"^Setting up scenario:\s*name=\s*(.*)$")
_TARGET_TYPE_RE = re.compile(r"^target type:\s*(.*)$")
_TAX_NAME_RE = re.compile(r"^tax name:\s*(.*)$")
_TARGET_VALUE_RE = re.compile(r"^target value:\s*(.*)$")
_INITIAL_STAGE_RE = re.compile(r"^Solving for the initial target\.\s*Performing the baseline run\.")
_FUTURE_STAGE_RE = re.compile(r"^Solving future target for period\s+(\d+)")
_SKIP_STAGE_RE = re.compile(r"^Skipping to future target in period\s+(\d+)")
_DISPATCH_RE = re.compile(r"^Policy Target Runner:\s+scenario dispatch #(\d+)$")
_COMPLETE_RE = re.compile(r"^Scenario run complete\.\s+Return status\s*=\s*\S+")
_FINAL_RE = re.compile(r"^Target finding for all years completed with status\s+(\d+)")
_TRIAL_VALUE_RE = re.compile(rf"^Iteration\s+\d+\s+trial value\s*=\s*({_NUMBER})")
_SECANT_TRIAL_RE = re.compile(
    rf"^Attempting to solve target\.\s*Iteration:\s*\d+\s+"
    rf"The current trial is:\s*\(\s*({_NUMBER})\s*,"
)
_BISECT_TRIAL_RE = re.compile(
    rf"^Attempting to solve target\.\s*Iteration:\s*\d+\s+"
    rf"The current trial is\s+({_NUMBER})\s*\."
)
_CURRENT_RE = re.compile(
    rf"^(?:Target Values\s*-\s*Current:|Current:)\s*({_NUMBER})\s+"
    rf"Target:\s*({_NUMBER})(?:\s+In year:?\s*(\d+))?"
)
_STOP_RE = re.compile(
    r"^(?:ERROR:)?(?:Exiting target finding search|Failed due to|Failed because target is too high)"
)
_SOLVED_RE = re.compile(r"^Target value was found by search algorithm in ")


def _to_decimal(text: str) -> Decimal | None:
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


@dataclass
class _Dispatch:
    """One ``Policy Target Runner`` scenario dispatch."""

    number: int
    trial_text: str | None
    trial: Decimal | None
    stage: str
    target_key: tuple[object, ...]
    completed: bool = False
    seen_currents: set[tuple[int, Decimal]] = field(default_factory=set)


@dataclass
class _Series:
    """Consecutive observations for one target/year/stage key."""

    current: Decimal
    prices: list[tuple[str, Decimal]] = field(default_factory=list)


class _LogTail:
    """Incremental, partial-line-safe reader for one log file.

    ``generation`` changes when the file is removed, truncated or replaced, so
    the monitor can discard state from a previous file instead of joining two
    unrelated runs.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.generation = 0
        self._offset = 0
        self._partial = b""
        self._identity: tuple[int, int] | None = None
        self._head = b""
        self._tail_probe = b""

    def _reset(self) -> None:
        self._offset = 0
        self._partial = b""
        self._head = b""
        self._tail_probe = b""

    def read_lines(self, *, final: bool = False) -> list[str]:
        try:
            stat = self.path.stat()
        except OSError:
            if self._identity is not None:
                self._identity = None
                self._reset()
                self.generation += 1
            return []

        identity = (int(getattr(stat, "st_dev", 0)), int(getattr(stat, "st_ino", 0)))
        replaced = self._identity is not None and identity != self._identity
        if stat.st_size < self._offset:
            replaced = True
        if replaced:
            self._reset()
            self.generation += 1
        self._identity = identity

        try:
            with self.path.open("rb") as handle:
                if self._offset and self._head:
                    handle.seek(0)
                    if handle.read(len(self._head)) != self._head:
                        self._reset()
                        self.generation += 1
                if self._offset and self._tail_probe:
                    handle.seek(max(0, self._offset - len(self._tail_probe)))
                    if handle.read(len(self._tail_probe)) != self._tail_probe:
                        self._reset()
                        self.generation += 1
                handle.seek(self._offset)
                chunk = handle.read()
        except OSError:
            return []

        if not chunk:
            if final and self._partial:
                line = self._partial.decode("utf-8", errors="replace").rstrip("\r")
                self._partial = b""
                return [line] if line else []
            return []

        self._offset += len(chunk)
        if not self._head:
            self._head = chunk[:256]
        self._tail_probe = (self._tail_probe + chunk)[-256:]

        data = self._partial + chunk
        parts = data.split(b"\n")
        if final:
            self._partial = b""
        else:
            self._partial = parts.pop()
        return [part.decode("utf-8", errors="replace").rstrip("\r") for part in parts]


class TargetProgressMonitor:
    """Watch one run's target-finder log and emit conservative reminders.

    Parameters
    ----------
    log_path:
        ``<run_dir>/logs/target_finder_log.txt`` for the current run only.
    log_fn:
        Optional callback used to surface a reminder in the run log.  Errors
        raised by the callback are swallowed so a monitor problem cannot fail
        the model run.
    enabled:
        Set to ``False`` for non-target-finder runs.
    near_target_fraction:
        Do not warn when the current value is within this fraction of the
        target.  The default is intentionally conservative (2%).
    """

    def __init__(
        self,
        log_path: str | Path | None = None,
        log_fn: Callable[[str], None] | None = None,
        *,
        enabled: bool = True,
        near_target_fraction: str | float | Decimal = _DEFAULT_NEAR_TARGET_FRACTION,
        on_message: Callable[[str], None] | None = None,
        run_dir: str | Path | None = None,
    ):
        if log_path is None:
            if run_dir is None:
                raise TypeError("TargetProgressMonitor 需要 log_path 或 run_dir。")
            log_path = Path(run_dir) / "logs" / _TARGET_LOG_NAME
        elif Path(log_path).is_dir():
            # Accepting a run directory here is convenient for callers that
            # only know the current run.
            log_path = Path(log_path) / "logs" / _TARGET_LOG_NAME
        self._tail = _LogTail(log_path)
        self._log_fn = log_fn if log_fn is not None else on_message
        self._enabled = enabled
        self._near = Decimal(str(near_target_fraction))
        self._lock = threading.RLock()
        self._generation = 0
        self._scenario_name = ""
        self._target_type = ""
        self._tax_name = ""
        self._target_value_text = ""
        self._target_value: Decimal | None = None
        self._stage = "setup"
        self._pending_trial: tuple[str, Decimal] | None = None
        self._dispatch: _Dispatch | None = None
        self._series: dict[tuple[object, ...], _Series] = {}
        self._warned: set[tuple[object, ...]] = set()
        self._last_key: tuple[object, ...] | None = None

    @property
    def log_path(self) -> Path:
        return self._tail.path

    def on_tick(self) -> list[str]:
        """Compatibility callback for ``run_streaming(..., on_tick=...)``."""
        return self.poll()

    def poll(self, *, final: bool = False) -> list[str]:
        """Read new complete lines and return any newly emitted reminders.

        ``final=True`` also processes a last line that has no trailing newline;
        call it once after ``run_streaming`` returns.  Repeated calls are safe.
        """
        if not self._enabled:
            return []

        with self._lock:
            lines = self._tail.read_lines(final=final)
            if self._tail.generation != self._generation:
                self._generation = self._tail.generation
                self._reset_all()
            messages: list[str] = []
            for line in lines:
                message = self._consume(line.strip())
                if message:
                    messages.append(message)

        for message in messages:
            if self._log_fn is not None:
                try:
                    self._log_fn(message)
                except Exception:
                    # A progress reminder must never interfere with the run.
                    pass
        return messages

    # -- state ---------------------------------------------------------
    def _reset_all(self) -> None:
        self._scenario_name = ""
        self._target_type = ""
        self._tax_name = ""
        self._target_value_text = ""
        self._target_value = None
        self._stage = "setup"
        self._reset_progress()

    def _reset_progress(self) -> None:
        self._pending_trial = None
        self._dispatch = None
        self._series.clear()
        self._warned.clear()
        self._last_key = None

    def _target_key(self, target: Decimal | None = None) -> tuple[object, ...]:
        value: object = target if target is not None else self._target_value
        if value is None:
            value = self._target_value_text
        return (self._target_type, self._tax_name, value)

    # -- parsing -------------------------------------------------------
    def _consume(self, text: str) -> str | None:
        if not text:
            return None

        if _START_RE.match(text):
            self._reset_all()
            return None

        match = _SETUP_RE.match(text)
        if match:
            self._reset_all()
            self._scenario_name = match.group(1).strip()
            return None

        match = _TARGET_TYPE_RE.match(text)
        if match:
            self._reset_progress()
            self._target_type = match.group(1).strip()
            return None

        match = _TAX_NAME_RE.match(text)
        if match:
            self._reset_progress()
            self._tax_name = match.group(1).strip()
            return None

        match = _TARGET_VALUE_RE.match(text)
        if match:
            self._reset_progress()
            self._target_value_text = match.group(1).strip()
            self._target_value = _to_decimal(self._target_value_text)
            return None

        if _INITIAL_STAGE_RE.match(text):
            self._reset_progress()
            self._stage = "initial"
            return None

        match = _FUTURE_STAGE_RE.match(text)
        if match:
            self._reset_progress()
            self._stage = f"future:{match.group(1)}"
            return None

        match = _SKIP_STAGE_RE.match(text)
        if match:
            self._reset_progress()
            self._stage = f"future:{match.group(1)}"
            return None

        if _FINAL_RE.match(text):
            self._reset_progress()
            self._stage = "done"
            return None

        if _SOLVED_RE.match(text):
            self._reset_progress()
            self._stage = "solved"
            return None

        if _STOP_RE.match(text):
            self._reset_progress()
            self._stage = "stopped"
            return None

        match = _DISPATCH_RE.match(text)
        if match:
            pending = self._pending_trial
            self._pending_trial = None
            self._dispatch = _Dispatch(
                number=int(match.group(1)),
                trial_text=pending[0] if pending else None,
                trial=pending[1] if pending else None,
                stage=self._stage,
                target_key=self._target_key(),
            )
            return None

        match = (
            _TRIAL_VALUE_RE.match(text)
            or _SECANT_TRIAL_RE.match(text)
            or _BISECT_TRIAL_RE.match(text)
        )
        if match:
            price = _to_decimal(match.group(1))
            if price is not None:
                self._pending_trial = (match.group(1), price)
            return None

        if _COMPLETE_RE.match(text):
            if self._dispatch is not None:
                self._dispatch.completed = True
            return None

        match = _CURRENT_RE.match(text)
        if match:
            return self._on_current(match)
        return None

    def _on_current(self, match: re.Match[str]) -> str | None:
        dispatch = self._dispatch
        if dispatch is None or dispatch.trial is None or dispatch.trial_text is None:
            return None

        # Initial-target runs log ``Scenario run complete`` before their
        # status.  Future-target runs do not log that line, but their status
        # can only be written after ``runScenarios`` has returned.  Requiring
        # the completion line for the initial stage keeps a truncated trial
        # from being counted; accepting the status as completion for future
        # stages keeps the monitor useful there as well.
        if not dispatch.completed and not dispatch.stage.startswith("future:"):
            return None

        current_text, target_text, year_text = match.group(1), match.group(2), match.group(3)
        if year_text is None:
            # Temperature targets do not include the year; pairing would be
            # ambiguous, so stay silent rather than guess.
            return None
        current = _to_decimal(current_text)
        target = _to_decimal(target_text)
        if current is None or target is None:
            return None
        year = int(year_text)

        # A dispatch may print the same status several times.  Count it once.
        pair = (year, target)
        if pair in dispatch.seen_currents:
            return None
        dispatch.seen_currents.add(pair)
        dispatch.completed = True

        key = dispatch.target_key + (dispatch.stage, year, target)
        return self._observe(
            key=key,
            trial_text=dispatch.trial_text,
            trial=dispatch.trial,
            current_text=current_text,
            current=current,
            target_text=target_text,
            target=target,
            year=year,
        )

    def _observe(
        self,
        *,
        key: tuple[object, ...],
        trial_text: str,
        trial: Decimal,
        current_text: str,
        current: Decimal,
        target_text: str,
        target: Decimal,
        year: int,
    ) -> str | None:
        if trial <= 0:
            # A zero trial is the baseline / no-tax case, not evidence.
            self._series.pop(key, None)
            return None
        if target == 0:
            return None
        if abs(current - target) <= abs(target) * self._near:
            # Close to convergence: a plateau here is not worth a reminder.
            self._series.pop(key, None)
            return None

        # Series are consecutive.  Moving to another year/stage/target and
        # later coming back must not join observations from two different
        # episodes.
        if self._last_key != key:
            self._series.pop(key, None)
            self._last_key = key

        series = self._series.get(key)
        if series is None or series.current != current:
            self._series[key] = _Series(current=current, prices=[(trial_text, trial)])
            return None

        # The same price repeated is a duplicate observation, not a second
        # trial price that could prove a lack of response.
        if series.prices[-1][1] == trial:
            return None
        series.prices.append((trial_text, trial))

        if len(series.prices) < 2 or key in self._warned:
            return None
        self._warned.add(key)
        first_text, first_price = series.prices[0]
        second_text, second_price = series.prices[1]
        assert first_price != second_price
        return (
            f"政策目标搜索提醒：{year} 年目标指标连续两次为 {current_text}（目标 {target_text}），"
            f"试算碳价 {first_text} 与 {second_text} 不同但目标值无变化；"
            "GCAM 会继续求解，本次仅提醒、不会终止进程。"
        )


def target_progress_monitor(
    run_dir: str | Path,
    log_fn: Callable[[str], None] | None = None,
    *,
    enabled: bool = True,
) -> TargetProgressMonitor:
    """Create a monitor for exactly ``<run_dir>/logs/target_finder_log.txt``."""
    return TargetProgressMonitor(
        Path(run_dir) / "logs" / _TARGET_LOG_NAME,
        log_fn,
        enabled=enabled,
    )


# Descriptive aliases kept intentionally small for callers that prefer a
# "watcher" name.
TargetProgressWatcher = TargetProgressMonitor
TargetProgress = TargetProgressMonitor
watch_target_progress = target_progress_monitor
