from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from lxml import etree

from ..config import PATHS, SETTINGS, alias_path, env_for_tools, require_file
from . import input_history, parameter_editor, preflight, profiles, r_build, run_progress, scenario_config, target_progress
from .processes import JobCancelled, NonconvergenceStop, NONCONVERGENCE_STOP_MESSAGE, run_streaming

FILE_KEYS = {
    "xmlInputFileName": "modeltime.xml", "xmldb-location": "database_basexdb",
    "restart": "restart/restart", "xmlDebugFileName": "debug.xml", "climatFileName": "gas.emk",
    "costCurvesOutputFileName": "cost_curves.xml", "supplyDemandOutputFileName": "SDCurves.csv",
    "flow-graph": "gcam-flow-graph.dot", "dependencyGraphName": "DependencyGraph.dot",
    "landAllocatorGraphName": "LandAllocatorGraph.dot", "batchCSVOutputFile": "batch-csv-out.csv",
}


def now_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]


def _resolve_component(path_text: str, build_xml: Path, profile_id: str) -> str:
    p = path_text.strip()
    if not p:
        return p
    norm = p.replace("\\", "/")
    if Path(p).is_absolute():
        absolute = Path(p).resolve()
        if absolute.is_relative_to(PATHS.root.resolve()):
            norm = absolute.relative_to(PATHS.root.resolve()).as_posix()
    norm = norm.removeprefix("./")
    for prefix, kind, base in (("input/gcamdata/xml/", "xml", build_xml),
                               ("input/policy/", "policy", PATHS.policy_dir),
                               ("input/extra/", "extra", PATHS.extra_dir)):
        for relative in ("../" + prefix, prefix):
            if norm.startswith(relative):
                rel = norm[len(relative):]
                overlay = profiles.overlay_path(profile_id, kind, rel)
                return str(alias_path(overlay if overlay.is_file() else profiles.safe_relative(base, rel)))
    custom = parameter_editor.raw_overlay(profile_id, parameter_editor.file_key(p))
    if custom.is_file(): return str(alias_path(custom))
    if not Path(p).is_absolute():
        return str(alias_path((PATHS.exe_dir / p).resolve()))
    return str(alias_path(p))


def _set_value(root, tag: str, name: str, value) -> None:
    if value is None:
        return
    parent = root.find(tag)
    if parent is None:
        parent = etree.SubElement(root, tag)
    node = next((v for v in parent.findall("Value") if v.get("name") == name), None)
    if node is None:
        node = etree.SubElement(parent, "Value", name=name)
    node.text = str(value)


def generate_config(profile_id: str, build: dict[str, Any], run_dir: Path,
                    scenario_name: str | None = None, stop_year: int | None = None,
                    stop_period: int | None = None, max_parallelism: int | None = None,
                    fast_mode: bool = False, extra_int=None, extra_bool=None, config_revision: str | None = None,
                    log_fn: Callable[[str], None] | None = None, captured_inputs: dict | None = None) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    raw = (profiles.profile_dir(profile_id) / "config.xml").read_bytes()
    if config_revision and config_revision != scenario_config.revision(raw) and log_fn:
        log_fn("主配置在预览后已更新，本次采用当前保存的配置。")
    root = scenario_config.parse_config(raw)
    tree = root.getroottree()
    build_xml = Path(build["xml_dir"])
    if fast_mode:
        stop_year = min(stop_year or 2025, 2025)
        stop_period = -1
    overrides = parameter_editor.edits(profile_id)
    if captured_inputs is not None:
        captured_inputs.update(config=parameter_editor.config_values(root), order=[parameter_editor.file_key(n.text) for n in root.findall('ScenarioComponents/Value') if n.text], files={}, warnings=[], path_context={})
    def component(text, record=True, component_name=""):
        path = Path(_resolve_component(text, build_xml, profile_id))
        key = parameter_editor.file_key(text)
        resolved = parameter_editor.effective_file(profile_id, key, path, overrides, run_dir / 'inputs', warning_context=captured_inputs['warnings'] if captured_inputs is not None else None)
        if captured_inputs is not None:
            if record:
                captured_inputs['files'][key] = resolved
            captured_inputs['path_context'][str(resolved).casefold()] = {
                "file": key, "config": text, "component": component_name,
            }
        return str(alias_path(resolved))

    for value in root.findall("./Files/Value"):
        name = value.get("name", "")
        if name in FILE_KEYS:
            if name == "xmlInputFileName":
                raw_modeltime = value.text or "../input/gcamdata/xml/modeltime.xml"
                value.text = component(raw_modeltime, component_name="")
                if captured_inputs is not None:
                    captured_inputs["modeltime_path"] = captured_inputs["files"].get(
                        parameter_editor.file_key(raw_modeltime)
                    )
            else:
                value.text = str(alias_path(run_dir / FILE_KEYS[name]))
        elif name in ("policy-target-file", "GHGInputFileName") and value.text:
            value.text = component(value.text, record=name != "policy-target-file" or scenario_config.summary(root)["find_path"], component_name="")
    for value in root.findall("./ScenarioComponents/Value"):
        if value.text:
            value.text = component(value.text, component_name=value.get("name", ""))
    _set_value(root, "Strings", "scenarioName", scenario_name or root.findtext("./Strings/Value[@name='scenarioName']") or "Reference")
    _set_value(root, "Ints", "stop-year", stop_year)
    _set_value(root, "Ints", "stop-period", -1 if stop_year is not None and stop_period is None else stop_period)
    _set_value(root, "Ints", "max-parallelism", max_parallelism)
    for k, v in (extra_int or {}).items():
        _set_value(root, "Ints", k, v)
    for k, v in (extra_bool or {}).items():
        _set_value(root, "Bools", k, v)
    out = run_dir / "configuration.xml"
    tree.write(str(out), encoding="UTF-8", xml_declaration=True, pretty_print=True)
    return out


def _prepare_logs(run_dir: Path) -> Path:
    source = require_file(PATHS.exe_dir / "log_conf.xml", "GCAM 日志配置 log_conf.xml")
    tree = etree.parse(str(source))
    destination = run_dir / "logs"
    destination.mkdir(exist_ok=True)
    for node in tree.findall(".//FileName"):
        node.text = str(alias_path(destination / Path((node.text or "log.txt").replace("\\", "/")).name))
    target = run_dir / "log_conf.xml"
    tree.write(str(target), encoding="UTF-8", xml_declaration=True, pretty_print=True)
    return target


@contextmanager
def _model_lock():
    path = PATHS.exe_dir / ".studio-run.lock"
    with path.open("a+b") as handle:
        try:
            if not os.fstat(handle.fileno()).st_size:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("这套模型已有另一个 Studio 正在求解，请等待该任务完成。") from exc
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _save_manifest(run_dir: Path, meta: dict) -> None:
    run_progress.atomic_write_json(run_dir / "manifest.json", meta)


_MODEL_START = run_progress.MODEL_START
_TARGET_DISPATCH = run_progress.TARGET_DISPATCH_RE
_ALL_SOLVED = run_progress.ALL_SOLVED
_PERIOD = run_progress.PERIOD_RE
_FAILED_PERIOD = run_progress.FAILED_PERIOD_RE
_FINAL_TARGET = "Target finding for all years completed with status"
_FINAL_STATUS = re.compile(r"\s+(\d+)(?=\.|\s|$)")
# GCAM's own end-of-solve report for a nonconverged run, e.g.
# "The following model periods did not solve: 11, 12".
_NONCONVERGENCE_SUMMARY = re.compile(
    r"The following model periods did not solve:\s*\d+(?:(?:\s*,\s*|\s+)\d+)*\.?\s*$"
)
_TRIAL_RESULT_NOTE = "未达标试算 · 仅供诊断用途。最后一次试算的各计算期已求解，BaseX 结果数据库可查询。"
_SOLVER_TARGET_ERROR_SNIPPETS = (
    "无效的试算价格",
    "达到迭代上限",
    "Failed due to invalid trial price generated by solver.",
    "Exiting target finding search as the iterations limit was reached.",
)
_TARGET_KNOWN_STATUSES = {
    "0", "1", "achieved", "not_achieved", "failed", "unmet",
    "confirmed", "target_confirmed", "target_achieved", "unconfirmed",
}
_DISABLED_TARGET_STATUSES = {"not_applicable", "no_target", "not_required", "not_requested"}


def _target_solver_error(line: str) -> str | None:
    if "Failed due to invalid trial price generated by solver." in line:
        return "求解器给出了无效的试算价格。这不等于用完了迭代次数。请核对政策目标文件及其对应的碳市场配置。"
    if "Exiting target finding search as the iterations limit was reached." in line:
        return "政策目标搜索已达到迭代上限。请检查目标文件和目标搜索的迭代设置。"
    return None


def _is_solver_target_error(message: Any) -> bool:
    text = str(message or "")
    return any(snippet in text for snippet in _SOLVER_TARGET_ERROR_SNIPPETS)


def _explicit_target_error(run: dict[str, Any]) -> str | None:
    """Only an engine-emitted business error, never a missing/truncated log hint."""
    value = run.get("target_error")
    source = run.get("target_error_source")
    if source == "solver":
        return str(value) if value else None
    if source == "status_log":
        return None
    # Older manifests have no source: accept only the known solver messages.
    return str(value) if value and _is_solver_target_error(value) else None


def _starts_dispatch(line: str) -> bool:
    return run_progress.starts_dispatch(line)


def _has_database(value: str | Path | None) -> bool:
    if not value:
        return False
    try:
        path = Path(value)
        return path.is_dir() and any(file.is_file() for file in path.glob("*.basex"))
    except (OSError, TypeError, ValueError):
        return False


@dataclass
class _DispatchEvidence:
    started: bool = False
    solved: bool = False
    failed: bool = False
    nonconvergence_summary: bool = False
    current_year: int | None = None
    last_year: int | None = None
    target_error: str | None = None

    def observe(self, line: str) -> None:
        if _starts_dispatch(line):
            self.started = True
            self.solved = self.failed = self.nonconvergence_summary = False
            self.current_year = self.last_year = None
            self.target_error = None
        year = _PERIOD.search(line)
        if year:
            self.current_year = int(year.group("year"))
        if "Model solved normally." in line or "Model solved with last period's prices." in line:
            self.last_year = self.current_year
        if _ALL_SOLVED in line:
            self.solved = True
        if _FAILED_PERIOD.search(line):
            self.failed = True
        if _NONCONVERGENCE_SUMMARY.search(line):
            self.nonconvergence_summary = True
        self.target_error = _target_solver_error(line) or self.target_error


def _read_dispatch(run: dict[str, Any]) -> _DispatchEvidence | None:
    value = run.get("log")
    if not value and run.get("run_dir"):
        value = Path(run["run_dir"]) / "gcam.log"
    if not value:
        return None
    evidence = _DispatchEvidence()
    try:
        with Path(value).open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                evidence.observe(line)
    except OSError:
        return None
    return evidence


def _read_final_target(report: Path) -> tuple[str | None, str | None]:
    status = None
    try:
        with report.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if _starts_dispatch(line):
                    status = None
                if _FINAL_TARGET in line:
                    match = _FINAL_STATUS.match(line.split(_FINAL_TARGET, 1)[1])
                    status = match[1] if match else None
    except FileNotFoundError:
        return None, "目标搜索日志缺失，无法确认政策目标已达成（需要目标日志最终 status 1）。"
    except OSError:
        return None, "目标搜索日志无法读取（需要最终 status 1）。"
    if status is None:
        return None, "目标搜索日志缺少最终状态，可能尚未完成或被截断（需要最终 status 1），不能确认达标。"
    if status == "0":
        return status, "目标搜索日志确认本次未达标（最终 status 0）。"
    if status != "1":
        return status, f"目标搜索日志最终状态为 {status}，需要成功状态 1。"
    return status, None


def _config_find_path(run: dict[str, Any]) -> bool | None:
    candidates: list[Path] = []
    if run.get("config"):
        candidates.append(Path(run["config"]))
    if run.get("run_dir"):
        candidates.append(Path(run["run_dir"]) / "configuration.xml")
    for path in candidates:
        try:
            if path.is_file():
                root = etree.parse(
                    str(path), etree.XMLParser(resolve_entities=False, no_network=True),
                ).getroot()
                return bool(scenario_config.summary(root)["find_path"])
        except (OSError, ValueError, etree.XMLSyntaxError):
            continue
    return None


def _target_enabled(run: dict[str, Any]) -> bool | None:
    enabled = run.get("find_path")
    inputs = run.get("inputs")
    if enabled is None and isinstance(inputs, dict):
        enabled = inputs.get("find_path")
    if isinstance(enabled, bool):
        return enabled
    return _config_find_path(run)


def _target_report(run: dict[str, Any]) -> Path | None:
    directory = run.get("run_dir")
    if not directory and run.get("log"):
        directory = Path(run["log"]).parent
    return Path(directory) / "logs" / "target_finder_log.txt" if directory else None


def _has_target_evidence(run: dict[str, Any], enabled: bool | None,
                         report: Path | None, dispatch: _DispatchEvidence | None) -> bool:
    if enabled is True:
        return True
    if bool(_explicit_target_error(run)) or bool(dispatch and dispatch.target_error):
        return True
    if enabled is False:
        return False
    if report is not None and report.is_file():
        return True
    declared_status = str(run.get("target_status") or "").strip().lower()
    declared_outcome = str(run.get("target_outcome") or "").strip().lower()
    return declared_status in _TARGET_KNOWN_STATUSES or declared_outcome in {"achieved", "not_achieved", "unconfirmed"}


def _trial_results_usable(run: dict[str, Any], dispatch: _DispatchEvidence | None,
                          target_status: str | None) -> bool:
    if (run.get("status") != "failed" or _target_enabled(run) is False
            or run.get("failed_periods") or run.get("calibration_warnings")
            or run.get("validation_only") or not _has_database(run.get("db"))):
        return False
    outcome = run.get("target_outcome")
    if outcome is not None and outcome != "not_achieved":
        return False
    if target_status == "1":
        return False
    # An available log takes precedence over old flags from earlier attempts.
    if dispatch is not None:
        return dispatch.solved and not dispatch.failed and (
            target_status == "0" or bool(dispatch.target_error)
            or (outcome == "not_achieved" and run.get("results_available") is True)
        )
    # Without gcam.log (e.g., seeded manifests), require explicit trial evidence.
    return (run.get("results_available") is True and run.get("all_periods_solved") is True
            and (target_status == "0" or outcome == "not_achieved" or _is_solver_target_error(run.get("target_error"))))


def results_usable(run: dict[str, Any]) -> bool:
    """A completed run or a fully solved, explicitly unsuccessful target trial."""
    if (run.get("status") not in {"success", "failed"} or not _has_database(run.get("db"))
            or run.get("failed_periods") or run.get("calibration_warnings")):
        return False
    enabled = _target_enabled(run)
    report = _target_report(run)
    dispatch = _read_dispatch(run)
    if run.get("status") == "success":
        if enabled is False and not _explicit_target_error(run) and not (dispatch and dispatch.target_error):
            return True
        if not _has_target_evidence(run, enabled, report, dispatch):
            # Historical unknown run without target evidence remains queryable,
            # while its target_status stays unknown/unconfirmed.
            return True
        status = _read_final_target(report)[0] if report is not None else None
        target_error = _explicit_target_error(run) or (dispatch.target_error if dispatch else None)
        if status == "1" and not target_error and (dispatch is None or (dispatch.solved and not dispatch.failed)):
            return True
        if status == "0" or (status != "1" and bool(dispatch and dispatch.target_error)):
            simulated = dict(run, status="failed", target_outcome="not_achieved")
            return _trial_results_usable(simulated, dispatch, status)
        return False
    status = _read_final_target(report)[0] if report is not None else None
    return _trial_results_usable(run, dispatch, status)


def _annotate_run(run: dict[str, Any]) -> None:
    """Expose safe evidence in run history without rewriting old manifests."""
    _annotate_target_and_results(run)
    run_progress.normalize_run_progress(run)


def _annotate_target_and_results(run: dict[str, Any]) -> None:
    enabled = _target_enabled(run)
    report = _target_report(run)
    dispatch = _read_dispatch(run)
    run_status = run.get("status")

    if run_status in {"running", "queued", "cancelled", "interrupted", "dry-run"}:
        run["results_available"] = False
        run.pop("result_note", None)
        if enabled is False:
            run["find_path"] = False
            run.setdefault("target_outcome", "not_applicable")
            run.setdefault("target_status", "not_applicable")
        elif enabled is True:
            run["find_path"] = True
            run.setdefault("target_outcome", "unconfirmed")
            run.setdefault("target_status", "unconfirmed")
        elif str(run.get("target_status") or "").strip().lower() in _DISABLED_TARGET_STATUSES:
            run.setdefault("target_outcome", "not_applicable")
        else:
            run.setdefault("target_outcome", "unknown")
            run.setdefault("target_status", "unknown")
        return

    target_err = _explicit_target_error(run) or (dispatch.target_error if dispatch else None)
    has_evidence = _has_target_evidence(run, enabled, report, dispatch)

    # Explicitly disabled target search (and no target solver error).
    if enabled is False and not target_err:
        run["find_path"] = False
        run["target_outcome"] = "not_applicable"
        run["target_status"] = "not_applicable"
        run["results_available"] = (
            run_status == "success"
            and _has_database(run.get("db"))
            and not run.get("failed_periods")
            and not run.get("calibration_warnings")
        )
        run.pop("result_note", None)
        return

    # Historical unknown: no find_path flag, no configuration.xml clue, no target log/error.
    if enabled is None and not has_evidence:
        declared = str(run.get("target_status") or "").strip().lower()
        if declared in _DISABLED_TARGET_STATUSES or str(run.get("target_outcome") or "").strip().lower() == "not_applicable":
            run["target_outcome"] = "not_applicable"
            run.setdefault("target_status", "not_applicable")
        else:
            run["target_outcome"] = "unknown"
            run["target_status"] = "unknown"
        run["results_available"] = (
            run_status == "success"
            and _has_database(run.get("db"))
            and not run.get("failed_periods")
            and not run.get("calibration_warnings")
        )
        run.pop("result_note", None)
        return

    # Target search was enabled (or target evidence exists).
    if enabled is True:
        run["find_path"] = True
    status, error = _read_final_target(report) if report is not None else (None, None)

    if run_status == "success":
        solved_ok = (
            not run.get("failed_periods")
            and not run.get("calibration_warnings")
            and (dispatch is None or (dispatch.solved and not dispatch.failed))
        )
        if status == "1" and not target_err and solved_ok:
            run["target_status"] = "1"
            run["target_outcome"] = "achieved"
            run["results_available"] = _has_database(run.get("db"))
            run.pop("result_note", None)
            return
        run["status"] = "failed"
        run["error"] = target_err or error or "无法确认政策目标已达成。"
        if target_err:
            run["target_error"] = target_err
        explicit_failure = status == "0" or (status != "1" and bool(target_err))
        run["target_outcome"] = "not_achieved" if explicit_failure else "unconfirmed"
        run["target_status"] = status if status is not None else ("failed" if target_err else "unconfirmed")
        run["results_available"] = False

    if run.get("status") == "failed":
        usable = _trial_results_usable(run, dispatch, status)
        run["results_available"] = usable
        if usable:
            run["target_outcome"] = "not_achieved"
            if status == "0":
                run["target_status"] = "0"
            elif target_err:
                run.setdefault("target_status", "failed")
            else:
                run.setdefault("target_status", "not_achieved")
            run["result_note"] = _TRIAL_RESULT_NOTE
        else:
            run.pop("result_note", None)
            if status == "0" or target_err:
                run.setdefault("target_outcome", "not_achieved")
            else:
                run.setdefault("target_outcome", "unconfirmed")
            if status is not None:
                run.setdefault("target_status", status)
            elif target_err:
                run.setdefault("target_status", "failed")
            else:
                run.setdefault("target_status", "unconfirmed")
        return

    run["results_available"] = False
    run.pop("result_note", None)


def _target_failure_message(meta: dict[str, Any], code: int, report: Path, log_path: Path) -> str:
    parts = [f"政策目标搜索失败（退出码 {code}）：{meta['target_error']}"]
    for blocker in meta.get("preflight_blockers") or []:
        if blocker.get("code") == "target_price_unused":
            if blocker.get("message"):
                parts.append(blocker["message"])
            if blocker.get("hint"):
                parts.append(blocker["hint"])
            break
    if meta.get("results_available"):
        parts.append(_TRIAL_RESULT_NOTE)
    parts.append(f"诊断日志：{report if report.is_file() else log_path}。")
    return " ".join(parts)


def _failure_exit_reason(
    meta: dict[str, Any],
    exc: Exception,
    cancelled: bool,
    *,
    dispatch: _DispatchEvidence | None = None,
    final_target_status: str | None = None,
) -> str:
    """Require an explicit engine business failure to classify a nonzero exit as run_error.

    Solver alerts, progress markers and missing target status can all precede
    a process exit. Classify an unexplained nonzero code without assigning a cause.
    """
    if cancelled:
        return "user_cancelled"
    if isinstance(exc, NonconvergenceStop):
        return "nonconvergence_stop"
    code = meta.get("exit_code")
    if not (
        isinstance(code, int)
        and not isinstance(code, bool)
        and code != 0
    ):
        return "run_error"
    explicit_current_failure = (
        final_target_status == "0"
        or _explicit_target_error(meta)
        or (dispatch and (dispatch.target_error or dispatch.nonconvergence_summary))
    )
    return "run_error" if explicit_current_failure else "process_exit"


def run_gcam(profile_id: str, build: dict[str, Any] | None = None,
             scenario_name: str | None = None, stop_year: int | None = None,
             stop_period: int | None = None, max_parallelism: int | None = None,
             fast_mode: bool = False, log_fn: Callable[[str], None] | None = None,
             process_cb=None, dry_run: bool = False, timeout: int = 24 * 3600, rebuild: bool = False,
             config_revision: str | None = None,
             stop_on_nonconvergence: bool = False) -> dict[str, Any]:
    profiles.load_profile(profile_id)
    if fast_mode:
        stop_year, stop_period = min(stop_year or 2025, 2025), -1
    run_id = now_id()
    run_dir = profiles.profile_dir(profile_id) / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "gcam.log"
    meta = {"run_id": run_id, "profile_id": profile_id, "scenario_name": scenario_name,
            "status": "running", "stage": "build", "snapshot_version": 1, "created_at": datetime.now(timezone.utc).isoformat(),
            "run_dir": str(run_dir), "log": str(log_path), "stop_year": stop_year,
            "stop_period": stop_period, "fast_mode": fast_mode, "validation_only": fast_mode,
            "solver_precision": "standard", "model_root": str(PATHS.root), "failed_periods": [],
            "completed_periods": [], "period_years": [], "current_year": None, "progress_updated_at": None,
            "calibration_warnings": [], "target_progress_warnings": [], "solver_alert": None,
            "stop_on_nonconvergence": bool(stop_on_nonconvergence), "exit_reason": None}
    started = time.monotonic()
    tracker = run_progress.RunProgressTracker(
        run_dir, meta, save_fn=_save_manifest, stop_on_nonconvergence=stop_on_nonconvergence,
    )

    def log(msg):
        if log_fn:
            log_fn(msg)

    tracker.flush_now()
    dispatch = _DispatchEvidence()
    final_target_status: str | None = None
    try:
        initial_preflight = preflight.check_profile(
            profile_id, build=build, fast_mode=fast_mode, rebuild=rebuild,
        )
        meta["preflight"] = initial_preflight
        meta["input_errors"] = list(initial_preflight.get("error_messages") or [])
        meta["input_warnings"] = list(initial_preflight.get("warning_messages") or [])
        meta["errors"] = list(meta["input_errors"])
        meta["warnings"] = list(meta["input_warnings"])
        tracker.flush_now()
        for error in meta["input_errors"]:
            log(f"输入错误：{error}")
        for warning in meta["input_warnings"]:
            log(f"输入提示：{warning}")
        if not dry_run and initial_preflight.get("blocking"):
            raise RuntimeError(preflight.block_message(initial_preflight))
        if build is None:
            build = r_build.latest_build(profile_id)
        needs_build = rebuild or build is None or r_build.build_is_stale(profile_id, build)
        if dry_run and needs_build:
            build = {"xml_dir": str(PATHS.baseline_xml), "reused_baseline": True}
            log("仅检查配置，未运行 R。当前预览使用基线 XML 和 Profile 覆盖文件，正式运行时将按输入生成或选择 XML。")
        elif needs_build:
            log("正在准备本次运行的 XML…")
            build = r_build.run_build(profile_id, log_fn=log_fn, process_cb=process_cb, force_from_data=rebuild)
        meta.update(build_id=build.get("build_id", ""), xml_dir=build["xml_dir"],
                    input_signature=build.get("input_signature"), stage="configure")
        tracker.flush_now()
        captured_inputs = {}
        config_path = generate_config(profile_id, build, run_dir, scenario_name, stop_year,
                                      stop_period, max_parallelism, fast_mode, config_revision=config_revision, log_fn=log, captured_inputs=captured_inputs)
        meta["config"] = str(config_path)
        log(f"生成配置：{config_path}")
        log(f"XML 来源：{build['xml_dir']}（{'基线' if build.get('reused_baseline') else 'CSV 构建'}）")
        tree = etree.parse(str(config_path))
        info = scenario_config.summary(tree)
        meta.update(
            scenario_name=info["scenario_name"],
            inputs=info,
            find_path=bool(info["find_path"]),
            period_years=run_progress.derive_period_years(
                tree,
                modeltime_path=captured_inputs.get("modeltime_path"),
                exe_dir=PATHS.exe_dir,
            ),
        )
        log(f"生效的社会经济输入：{', '.join(info['socioeconomics']) or '自定义'}；政策组件：{', '.join(info['policies']) or '无'}。")
        final_preflight = preflight.evaluate_tree(
            tree, info,
            source={
                "kind": "run-config",
                "build_id": build.get("build_id", ""),
                "stale": False,
                "provisional": False,
                "reused_baseline": bool(build.get("reused_baseline")),
                "xml_dir": build["xml_dir"],
                "message": "使用本次真实运行的最终配置检查。",
            },
            fast_mode=fast_mode,
            extra_warnings=captured_inputs["warnings"],
            profile_id=profile_id,
            include_provincial=True,
            path_context=captured_inputs.get("path_context"),
        )
        meta["preflight"] = final_preflight
        meta["input_errors"] = list(final_preflight.get("error_messages") or [])
        meta["input_warnings"] = list(final_preflight.get("warning_messages") or [])
        meta["errors"] = list(meta["input_errors"])
        meta["warnings"] = list(meta["input_warnings"])
        for error in meta["input_errors"]:
            log(f"输入错误：{error}")
        for warning in meta["input_warnings"]:
            log(f"输入提示：{warning}")
        meta["preflight_blockers"] = [
            finding.as_dict() for finding in scenario_config.preflight_findings(final_preflight)
            if finding.level == scenario_config.BLOCKER
        ]
        if not dry_run and final_preflight.get("blocking"):
            raise RuntimeError(preflight.block_message(final_preflight))
        if info["find_path"]:
            meta["validation_only"] = False
        if info["find_path"]:
            log(f"已启用政策目标搜索，目标文件：{info['target_file']}")
        if meta["validation_only"]:
            log("快速验证：保留标准求解精度，计算至 2025 年或更早。正式情景请关闭快速验证。")
        if dry_run:
            meta["status"] = "dry-run"
            meta["current_year"] = None
            meta["results_available"] = False
            meta["target_outcome"] = "unconfirmed" if info["find_path"] else "not_applicable"
            meta["target_status"] = "unconfirmed" if info["find_path"] else "not_applicable"
            return meta
        require_file(PATHS.gcam_exe, "gcam.exe")
        (run_dir / "restart").mkdir(exist_ok=True)
        log_config = _prepare_logs(run_dir)
        cmd = [str(alias_path(PATHS.gcam_exe)), "-C", str(alias_path(config_path)), "-L", str(alias_path(log_config))]
        meta.update(command=cmd, db=str(run_dir / "database_basexdb"))
        tracker.begin_solve()
        log("启动 GCAM：" + " ".join(cmd))

        def on_line(line):
            if tracker.observe_line(line, dispatch, log_fn=log):
                log("正在写入结果数据库；这一步可能暂时没有新日志，请等进程退出后再判断是否成功。")

        with _model_lock():
            input_history.capture(profile_id, run_dir, captured_inputs)

            def on_process_started():
                tracker.mark_started()

            target_monitor = None
            target_tick = None
            if info["find_path"]:
                def on_target_progress(message: str) -> None:
                    # One clear line per reminder; also keep it in run history.
                    tracker.record_target_warning(message, log_fn=log)

                try:
                    target_monitor = target_progress.target_progress_monitor(
                        run_dir, on_target_progress, enabled=True,
                    )
                except Exception:
                    # Monitoring setup itself must never prevent the model start.
                    target_monitor = None

                if target_monitor is not None:
                    def target_tick() -> None:
                        # TargetProgressMonitor.on_tick() is the compatibility
                        # callback; it delegates to poll() for this run's log.
                        try:
                            target_monitor.on_tick()
                        except Exception:
                            # A progress reminder must never fail the model run.
                            pass

            stream_kwargs = dict(
                cwd=alias_path(PATHS.exe_dir), env=env_for_tools(SETTINGS),
                log_path=log_path, log_fn=on_line, process_cb=process_cb,
                on_started=on_process_started, timeout=timeout,
                stop_requested=lambda: tracker.stop_requested,
            )
            if target_tick is not None:
                stream_kwargs["on_tick"] = target_tick
            try:
                code = run_streaming(cmd, **stream_kwargs)
            finally:
                tracker.finish_solving()
            if getattr(getattr(process_cb, "__self__", None), "cancel_requested", False):
                raise JobCancelled("任务已取消")
        if target_monitor is not None:
            try:
                target_monitor.poll(final=True)
            except Exception:
                # A monitoring problem must not change the model outcome.
                pass
        meta["exit_code"] = code
        report = run_dir / "logs/target_finder_log.txt"
        database = Path(meta["db"])
        all_solved = dispatch.solved and not dispatch.failed
        meta["all_periods_solved"] = all_solved
        meta["find_path"] = bool(info["find_path"])
        if info["find_path"]:
            meta["target_outcome"] = "unconfirmed"
        else:
            meta["target_outcome"] = "not_applicable"
            meta["target_status"] = "not_applicable"
        if info["find_path"] or dispatch.target_error:
            if info["find_path"]:
                status, status_error = _read_final_target(report)
                final_target_status = status
                if status is not None:
                    meta["target_status"] = status
            else:
                status, status_error = None, None
            target_error = dispatch.target_error or status_error
            if target_error:
                explicit_failure = status == "0" or (status != "1" and bool(dispatch.target_error))
                usable_trial = (
                    bool(info["find_path"])
                    and explicit_failure
                    and all_solved
                    and not meta["failed_periods"]
                    and not meta["calibration_warnings"]
                    and _has_database(database)
                )
                meta.update(
                    target_error=target_error,
                    target_error_source="solver" if dispatch.target_error else "status_log",
                    target_outcome="not_achieved" if explicit_failure else "unconfirmed",
                    results_available=usable_trial,
                )
                if status is None:
                    meta["target_status"] = "failed" if dispatch.target_error else "unconfirmed"
                if meta["results_available"]:
                    meta["result_note"] = _TRIAL_RESULT_NOTE
                    log(_TRIAL_RESULT_NOTE)
                raise RuntimeError(_target_failure_message(meta, code, report, log_path))
            log("目标搜索日志确认达标（最终 status 1）。")
        if meta["failed_periods"]:
            raise RuntimeError(f"模型计算期未收敛：{meta['failed_periods']}（退出码 {code}）。日志：{log_path}")
        if code != 0:
            detail = "模型已报告各计算期收敛，但整个任务未成功。" if all_solved else "日志中未定位到具体未收敛期。"
            raise RuntimeError(f"GCAM 退出码 {code}。{detail}日志：{log_path}")
        if not all_solved:
            raise RuntimeError(f"日志缺少所有计算期收敛的确认。日志：{log_path}")
        if not _has_database(database):
            raise RuntimeError(f"GCAM 未生成有效 BaseX 数据库：{database}")
        if meta["calibration_warnings"]:
            raise RuntimeError(f"历史期校准检查未通过：{meta['calibration_warnings']}；请检查 CSV 数据和单位。")
        if info["find_path"]:
            meta["target_outcome"] = "achieved"
        meta.update(status="success", stage="complete", results_available=True, exit_reason="completed")
        log(f"{'快速验证通过' if meta['validation_only'] else 'GCAM 运行成功'}，数据库：{database}")
        return meta
    except Exception as exc:
        cancelled = isinstance(exc, JobCancelled) or bool(getattr(getattr(process_cb, "__self__", None), "cancel_requested", False))
        meta.update(status="cancelled" if cancelled else "failed", error=str(exc))
        if isinstance(exc, NonconvergenceStop) and not cancelled:
            meta["error"] = f"{NONCONVERGENCE_STOP_MESSAGE}日志：{log_path}"
        meta["exit_reason"] = _failure_exit_reason(
            meta, exc, cancelled,
            dispatch=dispatch, final_target_status=final_target_status,
        )
        if cancelled:
            meta["results_available"] = False
            meta.pop("result_note", None)
        else:
            meta.setdefault("results_available", False)
        if isinstance(exc, OSError) and getattr(exc, "winerror", None) == 4551:
            meta["error"] = f"Windows 应用控制策略阻止启动 {PATHS.gcam_exe}（WinError 4551）。请联系 IT 配置允许规则。"
            raise RuntimeError(meta["error"]) from exc
        raise
    finally:
        tracker.finalize(
            elapsed_sec=round(time.monotonic() - started, 1),
            finished_at=datetime.now(timezone.utc).isoformat(),
        )


def find_run(run_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
        raise FileNotFoundError(f"Run not found: {run_id}")
    for item in list_runs():
        if item["run_id"] == run_id:
            return item
    raise FileNotFoundError(f"Run not found: {run_id}")


def list_runs(profile_id: str | None = None) -> list[dict[str, Any]]:
    out = []
    if not PATHS.profiles.is_dir():
        return out
    for pd in PATHS.profiles.iterdir():
        if not pd.is_dir() or (profile_id and pd.name != profile_id):
            continue
        for manifest in (pd / "runs").glob("*/manifest.json"):
            try:
                data = run_progress.read_manifest_json(manifest)
                data.update(run_id=manifest.parent.name, run_dir=str(manifest.parent), profile_id=pd.name)
                _annotate_run(data)
                out.append(data)
            except (OSError, ValueError):
                continue
    return sorted(out, key=lambda x: x.get("created_at", ""), reverse=True)


def recover_interrupted_runs() -> None:
    for item in list_runs():
        if item.get("status") == "running":
            item.update(
                status="interrupted",
                error="上次后端在任务完成前退出。请查看日志并重新运行。",
                current_year=None,
                results_available=False,
                progress_updated_at=run_progress.utcnow(),
            )
            item.pop("result_note", None)
            _save_manifest(Path(item["run_dir"]), item)


def last_calculated_year(run: dict[str, Any]) -> int | None:
    dispatch = _read_dispatch(run)
    if dispatch is not None and (dispatch.started or dispatch.current_year is not None):
        return dispatch.last_year
    for key in ("calculated_through", "stop_year"):
        try:
            value = int(run.get(key))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None
