from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from lxml import etree

from ..config import PATHS, SETTINGS, alias_path, env_for_tools, require_file
from . import input_history, parameter_editor, preflight, profiles, r_build, scenario_config, target_progress
from .processes import JobCancelled, run_streaming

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
        captured_inputs.update(config=parameter_editor.config_values(root), order=[parameter_editor.file_key(n.text) for n in root.findall('ScenarioComponents/Value') if n.text], files={}, warnings=[])
    def component(text, record=True):
        path = Path(_resolve_component(text, build_xml, profile_id))
        key = parameter_editor.file_key(text)
        resolved = parameter_editor.effective_file(profile_id, key, path, overrides, run_dir / 'inputs', warnings=captured_inputs['warnings'] if captured_inputs is not None else None)
        if captured_inputs is not None and record: captured_inputs['files'][key] = resolved
        return str(alias_path(resolved))

    for value in root.findall("./Files/Value"):
        name = value.get("name", "")
        if name in FILE_KEYS:
            if name == "xmlInputFileName":
                value.text = component(value.text or "../input/gcamdata/xml/modeltime.xml")
            else:
                value.text = str(alias_path(run_dir / FILE_KEYS[name]))
        elif name in ("policy-target-file", "GHGInputFileName") and value.text:
            value.text = component(value.text, record=name != "policy-target-file" or scenario_config.summary(root)["find_path"])
    for value in root.findall("./ScenarioComponents/Value"):
        if value.text:
            value.text = component(value.text)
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
    tmp = run_dir / "manifest.tmp"
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(run_dir / "manifest.json")


def run_gcam(profile_id: str, build: dict[str, Any] | None = None,
             scenario_name: str | None = None, stop_year: int | None = None,
             stop_period: int | None = None, max_parallelism: int | None = None,
             fast_mode: bool = False, log_fn: Callable[[str], None] | None = None,
             process_cb=None, dry_run: bool = False, timeout: int = 24 * 3600, rebuild: bool = False,
             config_revision: str | None = None) -> dict[str, Any]:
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
            "completed_periods": [], "calibration_warnings": [], "target_progress_warnings": []}
    started = time.monotonic()

    def log(msg):
        if log_fn:
            log_fn(msg)

    _save_manifest(run_dir, meta)
    try:
        initial_preflight = preflight.check_profile(
            profile_id, build=build, fast_mode=fast_mode, rebuild=rebuild,
        )
        meta["preflight"] = initial_preflight
        meta["input_errors"] = list(initial_preflight.get("error_messages") or [])
        meta["input_warnings"] = list(initial_preflight.get("warning_messages") or [])
        meta["errors"] = list(meta["input_errors"])
        meta["warnings"] = list(meta["input_warnings"])
        _save_manifest(run_dir, meta)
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
        _save_manifest(run_dir, meta)
        captured_inputs = {}
        config_path = generate_config(profile_id, build, run_dir, scenario_name, stop_year,
                                      stop_period, max_parallelism, fast_mode, config_revision=config_revision, log_fn=log, captured_inputs=captured_inputs)
        meta["config"] = str(config_path)
        log(f"生成配置：{config_path}")
        log(f"XML 来源：{build['xml_dir']}（{'基线' if build.get('reused_baseline') else 'CSV 构建'}）")
        tree = etree.parse(str(config_path))
        info = scenario_config.summary(tree)
        meta.update(scenario_name=info["scenario_name"], inputs=info)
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
            return meta
        require_file(PATHS.gcam_exe, "gcam.exe")
        (run_dir / "restart").mkdir(exist_ok=True)
        log_config = _prepare_logs(run_dir)
        cmd = [str(alias_path(PATHS.gcam_exe)), "-C", str(alias_path(config_path)), "-L", str(alias_path(log_config))]
        meta.update(stage="solve", command=cmd, db=str(run_dir / "database_basexdb"))
        _save_manifest(run_dir, meta)
        log("启动 GCAM：" + " ".join(cmd))
        all_solved = False

        def on_line(line):
            nonlocal all_solved
            log("[GCAM] " + line)
            if "Model run beginning." in line:
                all_solved = False
                if meta["stage"] != "solve":
                    meta["stage"] = "solve"
                    _save_manifest(run_dir, meta)
                for key in ("failed_periods", "completed_periods", "calibration_warnings"):
                    meta[key] = []
                meta.pop("current_year", None)
                meta.pop("calculated_through", None)
            year = re.match(r"Period\s+\d+:\s*(\d{4})", line)
            if year:
                meta["current_year"] = int(year[1])
            if "Model solved normally." in line or "Model solved with last period's prices." in line:
                meta["calculated_through"] = meta.get("current_year")
            for pattern, key in ((r"Model did not solve period (\d+)", "failed_periods"),
                                 (r"Model solved normally\. Iterations period (\d+)", "completed_periods"),
                                 (r"Model did not calibrate successfully in period (\d+)", "calibration_warnings")):
                match = re.search(pattern, line)
                if match and int(match[1]) not in meta[key]:
                    meta[key].append(int(match[1]))
            if "All model periods solved correctly." in line:
                all_solved = True
            if "Failed due to invalid trial price generated by solver." in line:
                meta["target_error"] = "求解器给出了无效的试算价格。这不等于用完了迭代次数。请核对政策目标文件及其对应的碳市场配置。"
                log("政策目标搜索出现无效的试算价格；随后写出数据库不代表达成了目标。")
            elif "Exiting target finding search as the iterations limit was reached." in line:
                meta["target_error"] = "政策目标搜索已达到迭代上限。请检查目标文件和目标搜索的迭代设置。"
            if "Starting output to XML Database." in line and meta["stage"] != "output":
                meta["stage"] = "output"
                _save_manifest(run_dir, meta)
                log("正在写入结果数据库；这一步可能暂时没有新日志，请等进程退出后再判断是否成功。")

        with _model_lock():
            input_history.capture(profile_id, run_dir, captured_inputs)

            def on_process_started():
                meta['model_started_at'] = datetime.now(timezone.utc).isoformat()
                _save_manifest(run_dir, meta)

            target_monitor = None
            target_tick = None
            if info["find_path"]:
                def on_target_progress(message: str) -> None:
                    # One clear line per reminder; also keep it in run history.
                    log(message)
                    meta.setdefault("target_progress_warnings", []).append(message)
                    try:
                        _save_manifest(run_dir, meta)
                    except OSError:
                        pass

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
            )
            if target_tick is not None:
                stream_kwargs["on_tick"] = target_tick
            code = run_streaming(cmd, **stream_kwargs)
        if target_monitor is not None:
            try:
                target_monitor.poll(final=True)
            except Exception:
                # A monitoring problem must not change the model outcome.
                pass
        meta["exit_code"] = code
        report = run_dir / "logs/target_finder_log.txt"
        if info["find_path"] and not meta.get("target_error"):
            # A find-path run is successful only with positive final evidence
            # from the target finder itself: the last status must be 1.  A
            # missing, truncated or zero-status log is never reported as success.
            if not report.is_file():
                meta["target_error"] = ("目标搜索日志缺失，无法确认政策目标已达成"
                                        "（需要目标日志最终 status 1）。")
            else:
                try:
                    report_text = report.read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    meta["target_error"] = f"目标搜索日志无法读取：{exc}（需要最终 status 1）。"
                else:
                    statuses = re.findall(
                        r"Target finding for all years completed with status (\d+)",
                        report_text,
                    )
                    if not statuses:
                        meta["target_error"] = ("目标搜索日志缺少最终状态，可能尚未完成或被截断"
                                                "（需要最终 status 1），不能确认达标。")
                    else:
                        meta["target_status"] = statuses[-1]
                        if statuses[-1] != "1":
                            if statuses[-1] == "0":
                                meta["target_error"] = "目标搜索日志确认本次未达标（最终 status 0）。"
                            else:
                                meta["target_error"] = (f"目标搜索日志最终状态为 {statuses[-1]}，"
                                                        "不是成功状态 1。")
                        else:
                            log("目标搜索日志确认达标（最终 status 1）。")
        if meta.get("target_error"):
            raise RuntimeError(f"政策目标搜索失败（退出码 {code}）：{meta['target_error']}"
                               f"诊断日志：{report if report.is_file() else log_path}。")
        if meta["failed_periods"]:
            raise RuntimeError(f"模型计算期未收敛：{meta['failed_periods']}（退出码 {code}）。日志：{log_path}")
        if code != 0:
            detail = "模型已报告各计算期收敛，但整个任务未成功。" if all_solved else "日志中未定位到具体未收敛期。"
            raise RuntimeError(f"GCAM 退出码 {code}。{detail}日志：{log_path}")
        if not all_solved:
            raise RuntimeError(f"日志缺少所有计算期收敛的确认。日志：{log_path}")
        database = Path(meta["db"])
        if not database.is_dir() or not any(database.glob("*.basex")):
            raise RuntimeError(f"GCAM 未生成有效 BaseX 数据库：{database}")
        if meta["calibration_warnings"]:
            raise RuntimeError(f"历史期校准检查未通过：{meta['calibration_warnings']}；请检查 CSV 数据和单位。")
        meta.update(status="success", stage="complete")
        log(f"{'快速验证通过' if meta['validation_only'] else 'GCAM 运行成功'}，数据库：{database}")
        return meta
    except Exception as exc:
        cancelled = isinstance(exc, JobCancelled) or bool(getattr(getattr(process_cb, "__self__", None), "cancel_requested", False))
        meta.update(status="cancelled" if cancelled else "failed", error=str(exc))
        if isinstance(exc, OSError) and getattr(exc, "winerror", None) == 4551:
            meta["error"] = f"Windows 应用控制策略阻止启动 {PATHS.gcam_exe}（WinError 4551）。请联系 IT 配置允许规则。"
            raise RuntimeError(meta["error"]) from exc
        raise
    finally:
        meta.update(elapsed_sec=round(time.monotonic() - started, 1), finished_at=datetime.now(timezone.utc).isoformat())
        _save_manifest(run_dir, meta)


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
                data = json.loads(manifest.read_text(encoding="utf-8"))
                data.update(run_id=manifest.parent.name, run_dir=str(manifest.parent), profile_id=pd.name)
                out.append(data)
            except (OSError, ValueError):
                continue
    return sorted(out, key=lambda x: x.get("created_at", ""), reverse=True)


def recover_interrupted_runs() -> None:
    for item in list_runs():
        if item.get("status") == "running":
            item.update(status="interrupted", error="上次后端在任务完成前退出。请查看日志并重新运行。")
            _save_manifest(Path(item["run_dir"]), item)


def last_calculated_year(run: dict[str, Any]) -> int | None:
    if run.get("calculated_through"):
        return int(run["calculated_through"])
    current = last = None
    log_file = Path(run.get("log") or "__missing_gcam_log__")
    if log_file.is_file():
        with log_file.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if "Model run beginning." in line:
                    current = last = None
                match = re.match(r"Period\s+\d+:\s*(\d{4})", line)
                if match:
                    current = int(match[1])
                if "Model solved normally." in line or "Model solved with last period's prices." in line:
                    last = current
    return last or (int(run["stop_year"]) if run.get("stop_year") and int(run["stop_year"]) > 0 else None)
