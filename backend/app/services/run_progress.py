"""Effective modeltime period derivation and throttled atomic run progress."""
from __future__ import annotations

import copy
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable
import uuid
import weakref

from lxml import etree

from . import scenario_config
from .processes import NONCONVERGENCE_STOP_MESSAGE

THROTTLE_SECONDS = 5.0
MAX_PERIODS = 500
MIN_YEAR = 1700
MAX_YEAR = 2500

MODEL_START = "Model run beginning."
TARGET_DISPATCH_RE = re.compile(r"Policy Target Runner:\s+scenario dispatch #(?P<dispatch>\d+)")
ALL_SOLVED = "All model periods solved correctly."
PERIOD_RE = re.compile(r"\bPeriod\s+(?P<period>\d+):\s*(?P<year>\d{4})\b")
# Existing failed-period evidence (kept broad for backwards-compatible run verdicts).
FAILED_PERIOD_RE = re.compile(r"Model did not solve period (\d+)")
# B9 alert evidence: only an explicit engine period-failure row, not quoted
# summaries, calibration warnings, timeouts or generic errors.
SOLVER_FAILURE_RE = re.compile(
    r"^\s*(?:ERROR:\s*)?Model did not solve period\s+(?P<period>\d+)"
    r"(?:\s+within set iteration\s*:?\s*(?P<iterations>\d+))?(?=\s|[,.;]|$)"
)
SOLVED_NORMAL_PERIOD_RE = re.compile(r"Model solved normally\. Iterations period (\d+)")
CALIBRATION_WARN_RE = re.compile(r"Model did not calibrate successfully in period (\d+)")
OUTPUT_STAGE_MARKER = "Starting output to XML Database."

SOLVER_ALERT_CODE = "period_nonconvergence"

EXIT_REASONS = frozenset({
    "completed",
    "user_cancelled",
    "nonconvergence_stop",
    "process_exit",
    "run_error",
})


def solver_alert_message(period: int, year: int | None, consecutive_failed_periods: int) -> str:
    """Human-readable, non-speculative advice for one explicit unsolved period."""
    year_text = f"，{year} 年" if year is not None else ""
    if consecutive_failed_periods >= 2:
        return (
            f"严重：已连续 {consecutive_failed_periods} 个计算期未收敛"
            f"（当前计算期 {period}{year_text}），建议取消运行并检查未求解市场。"
        )
    return f"警告：计算期 {period}（{year} 年）未收敛，建议取消运行并检查未求解市场。" if year is not None else (
        f"警告：计算期 {period} 未收敛，建议取消运行并检查未求解市场。"
    )


def _normalize_solver_alert(value: Any) -> dict[str, Any] | None:
    """Return a contract-shaped alert, or None for missing/legacy invalid data."""
    if not isinstance(value, dict) or value.get("code") != SOLVER_ALERT_CODE:
        return None
    period = value.get("period")
    if not _is_strict_int(period) or period < 0:
        return None
    dispatch = value.get("dispatch")
    if not _is_strict_int(dispatch) or dispatch < 0:
        dispatch = None
    year = value.get("year")
    if not _is_strict_int(year) or not (MIN_YEAR <= year <= MAX_YEAR):
        year = None
    iterations = value.get("iterations")
    if not _is_strict_int(iterations) or iterations < 0:
        iterations = None
    consecutive = value.get("consecutive_failed_periods")
    if not _is_strict_int(consecutive) or consecutive < 1:
        consecutive = 1
    severity = "critical" if consecutive >= 2 else "warning"
    message = value.get("message")
    if not isinstance(message, str) or not message.strip():
        message = solver_alert_message(period, year, consecutive)
    return {
        "code": SOLVER_ALERT_CODE,
        "severity": severity,
        "dispatch": dispatch,
        "period": period,
        "year": year,
        "iterations": iterations,
        "consecutive_failed_periods": consecutive,
        "message": message,
    }


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def starts_dispatch(line: str) -> bool:
    return MODEL_START in line or bool(TARGET_DISPATCH_RE.search(line))


class _ManifestLockEntry:
    def __init__(self) -> None:
        self.lock = threading.RLock()


_LOCKS_GUARD = threading.Lock()
_MANIFEST_LOCKS: weakref.WeakValueDictionary[str, _ManifestLockEntry] = weakref.WeakValueDictionary()


@contextmanager
def _manifest_lock(run_dir: Path):
    try:
        key = str(run_dir.resolve()).casefold()
    except OSError:
        key = str(run_dir).casefold()
    with _LOCKS_GUARD:
        entry = _MANIFEST_LOCKS.get(key)
        if entry is None:
            entry = _ManifestLockEntry()
            _MANIFEST_LOCKS[key] = entry
    with entry.lock:
        yield


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write a JSON object with per-directory lock coordination."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    with _manifest_lock(target.parent):
        tmp = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
        try:
            with tmp.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
            for attempt in range(6):
                try:
                    tmp.replace(target)
                    break
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.005 * (attempt + 1))
        finally:
            tmp.unlink(missing_ok=True)


def read_manifest_json(path: Path) -> dict[str, Any]:
    """Read a run manifest dict safely alongside concurrent atomic writers."""
    target = Path(path)
    with _manifest_lock(target.parent):
        raw = ""
        for attempt in range(6):
            try:
                raw = target.read_text(encoding="utf-8")
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.005 * (attempt + 1))
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("manifest must be a JSON object")
        return data


def _parse_strict_int(text: Any) -> int | None:
    if isinstance(text, bool) or text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    if not re.fullmatch(r"[+-]?\d+", raw):
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def derive_modeltime_years(modeltime_path: Path | str | None) -> list[int]:
    """Expand a GCAM modeltime.xml (including variable inter-year step points) into 0-based period years."""
    if not modeltime_path:
        return []
    path = Path(modeltime_path)
    if not path.is_file():
        return []
    try:
        root = etree.parse(
            str(path),
            etree.XMLParser(resolve_entities=False, no_network=True),
        ).getroot()
    except (OSError, etree.XMLSyntaxError):
        return []

    mt = root if root.tag == "modeltime" else root.find(".//modeltime")
    if mt is None:
        return []

    start_node = mt.find("start-year")
    end_node = mt.find("end-year")
    if start_node is None or end_node is None:
        return []

    start_year = _parse_strict_int(start_node.text)
    start_step = _parse_strict_int(start_node.get("time-step"))
    end_year = _parse_strict_int(end_node.text)
    if (
        start_year is None
        or start_step is None
        or end_year is None
        or start_step <= 0
        or not (MIN_YEAR <= start_year <= MAX_YEAR)
        or not (MIN_YEAR <= end_year <= MAX_YEAR)
        or end_year < start_year
    ):
        return []

    step_points: dict[int, int] = {start_year: start_step}
    for inter in mt.findall("inter-year"):
        iy_year = _parse_strict_int(inter.text)
        iy_step = _parse_strict_int(inter.get("time-step"))
        if (
            iy_year is None
            or iy_step is None
            or iy_step <= 0
            or iy_year < start_year
            or not (MIN_YEAR <= iy_year <= MAX_YEAR)
        ):
            return []
        step_points[iy_year] = iy_step

    sorted_points = sorted(step_points.items())
    years: list[int] = []
    current = start_year
    while current <= end_year:
        years.append(current)
        if len(years) > MAX_PERIODS:
            return []
        step = start_step
        for pt_year, pt_step in sorted_points:
            if pt_year <= current:
                step = pt_step
            else:
                break
        if step <= 0:
            return []
        current += step
    return years


def _resolve_modeltime_from_config(tree: Any, exe_dir: Path | None) -> Path | None:
    text = (tree.findtext("./Files/Value[@name='xmlInputFileName']") or "").strip()
    if not text:
        return None
    path = Path(text)
    if path.is_absolute():
        return path
    if exe_dir is not None:
        return (exe_dir / path).resolve()
    return path


def derive_period_years(
    tree: Any,
    *,
    modeltime_path: Path | str | None = None,
    exe_dir: Path | None = None,
) -> list[int]:
    """Compute effective 0-based period years for this run from config tree and modeltime."""
    mt_path = Path(modeltime_path) if modeltime_path else _resolve_modeltime_from_config(tree, exe_dir)
    full_years = derive_modeltime_years(mt_path)
    if not full_years:
        return []

    root = tree.getroot() if hasattr(tree, "getroot") else tree
    if scenario_config.summary(root).get("find_path"):
        return full_years

    raw_stop_year = (root.findtext("./Ints/Value[@name='stop-year']") or "").strip()
    eff_stop_year: int | None = None
    if raw_stop_year:
        parsed_year = _parse_strict_int(raw_stop_year)
        if parsed_year is None:
            return []
        if parsed_year > 0:
            eff_stop_year = parsed_year

    raw_stop_period = (root.findtext("./Ints/Value[@name='stop-period']") or "").strip()
    eff_stop_period: int | None = None
    if raw_stop_period:
        parsed_period = _parse_strict_int(raw_stop_period)
        if parsed_period is None:
            return []
        if parsed_period >= 0:
            eff_stop_period = parsed_period

    years = list(full_years)
    if eff_stop_period is not None:
        years = years[: eff_stop_period + 1]
    if eff_stop_year is not None:
        years = [year for year in years if year <= eff_stop_year]
    return years


def normalize_run_progress(run: dict[str, Any]) -> None:
    """Normalise period/year progress fields on read without mutating manifests on disk."""
    raw_period_years = run.get("period_years")
    period_years: list[int] = []
    if isinstance(raw_period_years, list) and raw_period_years:
        valid = True
        prev: int | None = None
        cleaned: list[int] = []
        for item in raw_period_years:
            if not _is_strict_int(item) or not (MIN_YEAR <= item <= MAX_YEAR):
                valid = False
                break
            if prev is not None and item <= prev:
                valid = False
                break
            prev = item
            cleaned.append(item)
        if valid:
            period_years = cleaned

    raw_completed = run.get("completed_periods")
    completed_periods: list[int] = []
    if isinstance(raw_completed, list):
        seen: set[int] = set()
        for item in raw_completed:
            if _is_strict_int(item) and item >= 0 and item not in seen:
                seen.add(item)
                completed_periods.append(item)

    if period_years and any(period >= len(period_years) for period in completed_periods):
        period_years = []

    status = run.get("status")
    stage = run.get("stage")
    current_year: int | None = None
    if status == "running" and stage == "solve":
        raw_year = run.get("current_year")
        if _is_strict_int(raw_year) and MIN_YEAR <= raw_year <= MAX_YEAR:
            current_year = raw_year

    raw_updated = run.get("progress_updated_at")
    progress_updated_at = raw_updated if isinstance(raw_updated, str) and raw_updated.strip() else None

    run["period_years"] = period_years
    run["completed_periods"] = completed_periods
    run["current_year"] = current_year
    run["progress_updated_at"] = progress_updated_at
    run["solver_alert"] = _normalize_solver_alert(run.get("solver_alert"))

    # B10: echo the submitted choice; old manifests default to false and never
    # gain a guessed exit reason.
    raw_stop_on_nonconvergence = run.get("stop_on_nonconvergence")
    run["stop_on_nonconvergence"] = (
        raw_stop_on_nonconvergence if isinstance(raw_stop_on_nonconvergence, bool) else False
    )
    raw_exit_reason = run.get("exit_reason")
    # A running or non-engine (dry-run) run has no terminal exit reason yet.
    if (
        isinstance(raw_exit_reason, str)
        and raw_exit_reason in EXIT_REASONS
        and status not in {"running", "queued", "dry-run"}
    ):
        run["exit_reason"] = raw_exit_reason
    else:
        run["exit_reason"] = None


class RunProgressTracker:
    """Thread-safe throttled + trailing-flush manifest writer for one GCAM run."""

    def __init__(
        self,
        run_dir: Path,
        meta: dict[str, Any],
        *,
        save_fn: Callable[[Path, dict[str, Any]], None] | None = None,
        throttle_seconds: float | None = None,
        stop_on_nonconvergence: bool = False,
    ) -> None:
        self._run_dir = Path(run_dir)
        self._meta = meta
        self._save_fn = save_fn or (lambda directory, payload: atomic_write_json(directory / "manifest.json", payload))
        self._throttle_override = throttle_seconds
        self._stop_on_nonconvergence = bool(stop_on_nonconvergence)
        self._auto_stop_requested = False
        self._lock = threading.RLock()
        self._closed = False
        self._dirty = False
        self._solve_started = False
        self._last_flush_at: float | None = None
        self._timer: threading.Timer | None = None
        self._started_timers: set[threading.Timer] = set()
        self._current_period: int | None = None
        self._dispatch_number: int | None = None
        self._period_year_hints: dict[int, int] = {}
        self._last_failed_period: int | None = None
        self._consecutive_failed_periods = 0
        self._solver_failure_keys: set[tuple[int | None, int]] = set()

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def stop_requested(self) -> bool:
        """True once this run's second adjacent failed period was recorded."""
        with self._lock:
            return self._auto_stop_requested

    def _effective_throttle(self) -> float:
        value = THROTTLE_SECONDS if self._throttle_override is None else self._throttle_override
        return max(0.0, float(value))

    def _cancel_timer_locked(self) -> None:
        timer = self._timer
        self._timer = None
        if timer is not None:
            timer.cancel()
        self._started_timers = {t for t in self._started_timers if t.is_alive()}

    def _write_locked(self, *, mark_progress_time: bool, count_for_throttle: bool) -> None:
        if self._closed:
            return
        if mark_progress_time or self._dirty:
            self._meta["progress_updated_at"] = utcnow()
        snapshot = copy.deepcopy(self._meta)
        self._cancel_timer_locked()
        self._save_fn(self._run_dir, snapshot)
        self._dirty = False
        if count_for_throttle:
            self._last_flush_at = time.monotonic()

    def _schedule_timer_locked(self, delay: float) -> None:
        if self._closed or self._timer is not None:
            return
        timer = threading.Timer(max(0.0, delay), self._on_timer)
        timer.daemon = True
        self._timer = timer
        self._started_timers.add(timer)
        timer.start()

    def _on_timer(self) -> None:
        current = threading.current_thread()
        with self._lock:
            if self._timer is current:
                self._timer = None
            try:
                if self._closed or not self._dirty:
                    return
                self._write_locked(mark_progress_time=True, count_for_throttle=True)
            except OSError:
                pass
            finally:
                self._started_timers.discard(current)  # type: ignore[arg-type]

    def _join_timers(self) -> None:
        with self._lock:
            timers = list(self._started_timers)
            self._started_timers.clear()
        for timer in timers:
            timer.cancel()
            if timer is not threading.current_thread():
                timer.join(timeout=2.0)

    def flush_now(self, *, mark_progress_time: bool = False) -> None:
        with self._lock:
            if self._closed:
                return
            self._write_locked(mark_progress_time=mark_progress_time, count_for_throttle=False)

    def begin_solve(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._solve_started = True
            self._meta["stage"] = "solve"
            self._meta["current_year"] = None
            self._current_period = None
            self._last_flush_at = None
            self._write_locked(mark_progress_time=True, count_for_throttle=False)

    def mark_started(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._meta["model_started_at"] = utcnow()
            self._write_locked(mark_progress_time=False, count_for_throttle=False)

    def record_target_warning(
        self,
        message: str,
        *,
        log_fn: Callable[[str], None] | None = None,
    ) -> None:
        with self._lock:
            if self._closed:
                return
            if log_fn is not None:
                log_fn(message)
            self._meta.setdefault("target_progress_warnings", []).append(message)
            try:
                self._write_locked(mark_progress_time=False, count_for_throttle=False)
            except OSError:
                pass

    def _has_dispatch_state_locked(self) -> bool:
        return bool(
            self._meta.get("failed_periods")
            or self._meta.get("completed_periods")
            or self._meta.get("calibration_warnings")
            or self._meta.get("current_year") is not None
            or self._meta.get("calculated_through") is not None
            or self._meta.get("all_periods_solved") is not None
            or self._current_period is not None
            or self._dirty
        )

    def _solver_year_for_period_locked(self, period: int) -> int | None:
        """Only use a year that belongs to this exact period in the current round."""
        hinted = self._period_year_hints.get(period)
        if hinted is not None and MIN_YEAR <= hinted <= MAX_YEAR:
            return hinted
        years = self._meta.get("period_years")
        if isinstance(years, list) and 0 <= period < len(years):
            value = years[period]
            if _is_strict_int(value) and MIN_YEAR <= value <= MAX_YEAR:
                return value
        return None

    def _record_solver_failure_locked(self, period: int, iterations: int | None) -> str | None:
        """Record one explicit period failure; repeated rows for this dispatch/period are ignored."""
        key = (self._dispatch_number, period)
        if key in self._solver_failure_keys:
            return None
        self._solver_failure_keys.add(key)

        if self._last_failed_period is not None and period == self._last_failed_period + 1:
            self._consecutive_failed_periods += 1
        else:
            self._consecutive_failed_periods = 1
        self._last_failed_period = period

        year = self._solver_year_for_period_locked(period)
        message = solver_alert_message(period, year, self._consecutive_failed_periods)
        if self._stop_on_nonconvergence and self._consecutive_failed_periods >= 2:
            # Exactly the newly produced second adjacent failure in the current
            # dispatch reaches this branch; repeats/gaps/success/new dispatches
            # do not.
            self._auto_stop_requested = True
        self._meta["solver_alert"] = {
            "code": SOLVER_ALERT_CODE,
            "severity": "critical" if self._consecutive_failed_periods >= 2 else "warning",
            "dispatch": self._dispatch_number,
            "period": period,
            "year": year,
            "iterations": iterations,
            "consecutive_failed_periods": self._consecutive_failed_periods,
            "message": message,
        }
        return message

    def observe_line(
        self,
        line: str,
        dispatch: Any,
        *,
        log_fn: Callable[[str], None] | None = None,
    ) -> bool:
        """Observe one stdout line from GCAM; returns True if stage newly entered output."""
        entered_output = False
        with self._lock:
            if self._closed:
                return False
            self._solve_started = True
            if log_fn is not None:
                log_fn("[GCAM] " + line)
            dispatch.observe(line)

            changed = False
            alert_message: str | None = None
            if starts_dispatch(line):
                dispatch_match = TARGET_DISPATCH_RE.search(line)
                if dispatch_match is not None:
                    self._dispatch_number = int(dispatch_match.group("dispatch"))
                # A new model round interrupts continuity even when it shares the
                # same target-search dispatch number.  The last alert itself is
                # retained as historical evidence.
                self._period_year_hints.clear()
                self._last_failed_period = None
                self._consecutive_failed_periods = 0

                had_state = self._has_dispatch_state_locked()
                stage_changed = self._meta.get("stage") != "solve"
                for key in ("failed_periods", "completed_periods", "calibration_warnings"):
                    self._meta[key] = []
                self._meta["current_year"] = None
                self._meta.pop("calculated_through", None)
                self._meta.pop("all_periods_solved", None)
                self._current_period = None
                self._meta["stage"] = "solve"
                self._cancel_timer_locked()
                self._dirty = False
                if had_state or stage_changed:
                    self._write_locked(mark_progress_time=True, count_for_throttle=True)

            period_match = PERIOD_RE.search(line)
            if period_match:
                period_idx = int(period_match.group("period"))
                year_val = int(period_match.group("year"))
                self._current_period = period_idx
                if MIN_YEAR <= year_val <= MAX_YEAR:
                    self._period_year_hints[period_idx] = year_val
                if self._meta.get("stage") == "solve" and self._meta.get("current_year") != year_val:
                    self._meta["current_year"] = year_val
                    changed = True

            if dispatch.last_year is not None and self._meta.get("calculated_through") != dispatch.last_year:
                self._meta["calculated_through"] = dispatch.last_year
                changed = True

            solved_match = SOLVED_NORMAL_PERIOD_RE.search(line)
            solved_period: int | None = None
            if solved_match:
                solved_period = int(solved_match.group(1))
            elif (
                "Model solved with last period's prices." in line
                or "Model solved normally." in line
            ) and self._current_period is not None:
                solved_period = self._current_period

            if solved_period is not None:
                # A successful period breaks any adjacent-failure sequence.
                self._last_failed_period = None
                self._consecutive_failed_periods = 0
                if solved_period not in self._meta["completed_periods"]:
                    self._meta["completed_periods"].append(solved_period)
                    changed = True

            failure_match = SOLVER_FAILURE_RE.search(line)
            if failure_match:
                iterations_text = failure_match.group("iterations")
                was_auto_stop = self._auto_stop_requested
                alert_message = self._record_solver_failure_locked(
                    int(failure_match.group("period")),
                    int(iterations_text) if iterations_text is not None else None,
                )
                if alert_message is not None:
                    changed = True
                    if log_fn is not None:
                        log_fn(alert_message)
                        if self._auto_stop_requested and not was_auto_stop:
                            log_fn(NONCONVERGENCE_STOP_MESSAGE)

            for pattern, key in (
                (FAILED_PERIOD_RE, "failed_periods"),
                (CALIBRATION_WARN_RE, "calibration_warnings"),
            ):
                match = pattern.search(line)
                if match:
                    period_num = int(match.group(1))
                    if period_num not in self._meta[key]:
                        self._meta[key].append(period_num)
                        changed = True

            if dispatch.solved and not self._meta.get("all_periods_solved"):
                self._meta["all_periods_solved"] = True
                changed = True

            if OUTPUT_STAGE_MARKER in line:
                was_output = self._meta.get("stage") == "output"
                needs_write = (
                    not was_output
                    or self._meta.get("current_year") is not None
                    or changed
                    or self._dirty
                )
                self._meta["stage"] = "output"
                self._meta["current_year"] = None
                self._current_period = None
                if needs_write:
                    self._write_locked(mark_progress_time=True, count_for_throttle=True)
                entered_output = not was_output
                return entered_output

            if changed:
                self._dirty = True
                if alert_message is not None:
                    # Make a new warning visible through list/detail immediately,
                    # independent of the ordinary progress throttle.  A transient
                    # write failure must not turn a progress reminder into a run
                    # failure; the dirty flag lets a later flush retry.
                    try:
                        self._write_locked(mark_progress_time=True, count_for_throttle=True)
                    except OSError:
                        pass
                else:
                    interval = self._effective_throttle()
                    now = time.monotonic()
                    if self._last_flush_at is None or interval <= 0 or (now - self._last_flush_at) >= interval:
                        self._write_locked(mark_progress_time=True, count_for_throttle=True)
                    else:
                        self._schedule_timer_locked(interval - (now - self._last_flush_at))

        return entered_output

    def finish_solving(self) -> None:
        """Stop trailing timers and clear active year once the model process exits."""
        with self._lock:
            if self._closed:
                return
            self._cancel_timer_locked()
            need_write = self._dirty or self._meta.get("current_year") is not None
            self._meta["current_year"] = None
            self._current_period = None
            if need_write:
                self._write_locked(mark_progress_time=True, count_for_throttle=False)
        self._join_timers()

    def finalize(self, **updates: Any) -> None:
        """Permanently close the tracker, clear active year, and write terminal state atomically."""
        with self._lock:
            self._cancel_timer_locked()
            self._meta.update(updates)
            self._meta["current_year"] = None
            self._current_period = None
            if self._solve_started or self._meta.get("progress_updated_at") is not None:
                self._meta["progress_updated_at"] = utcnow()
            snapshot = copy.deepcopy(self._meta)
            self._closed = True
            self._dirty = False
            self._save_fn(self._run_dir, snapshot)
        self._join_timers()
