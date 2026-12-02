"""Environment tool download/install orchestration, admission precheck, and LAN sanitization."""
from __future__ import annotations

import copy
import errno
import os
import re
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Iterable

from .. import config as _config
from . import artifacts, download_archive, download_engine, env_settings, jobs, r_restore, storage_safety
from .processes import JobCancelled

_SUPPORTED_COMPONENTS = frozenset({"java", "r", "gcam"})
_SAFE_ARTIFACT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_MAX_TARGET_PATH_LEN = 175
_INVALID_PATH_CHARS_RE = re.compile(r'[\x00-\x1f<>"|?*]')

_PROBE_RATE_LOCK = threading.Lock()
_PROBE_TIMESTAMPS: deque[float] = deque()
_PROBE_WINDOW_SECONDS = 10.0
_PROBE_MAX_REQUESTS = 30

_SAFE_LAN_DOWNLOAD_KEYS = (
    "component",
    "artifact_id",
    "phase",
    "source_id",
    "bytes_received",
    "bytes_total",
    "speed_bps",
    "error_code",
    "packages_done",
    "packages_total",
    "current_package",
)

_COMPONENT_TITLES = {
    "java": "下载安装 Java",
    "r": "下载安装 R 4.4.0",
    "gcam": "下载 GCAM-China",
}


class EnvDownloadError(RuntimeError):
    """Structured business error returned with HTTP status, stable code, and Chinese detail."""

    def __init__(self, status_code: int, code: str, detail: str, **extra: Any) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.extra = extra


def _freeze_settings(settings: Any = None) -> Any:
    src = settings if settings is not None else _config.SETTINGS
    if hasattr(src, "model_copy"):
        return src.model_copy(deep=True)
    if hasattr(src, "model_dump"):
        return type(src)(**copy.deepcopy(src.model_dump()))
    return copy.deepcopy(src)


def _as_env_download_error(exc: Exception, *, secret_tokens: Iterable[str] = ()) -> EnvDownloadError:
    if isinstance(exc, EnvDownloadError):
        return EnvDownloadError(
            exc.status_code,
            exc.code,
            r_restore.redact_sensitive(exc.detail, extra_secrets=secret_tokens),
            **exc.extra,
        )
    status_code = getattr(exc, "status_code", None)
    code = getattr(exc, "code", None)
    detail = getattr(exc, "detail", None)
    if isinstance(status_code, int) and isinstance(code, str) and isinstance(detail, str):
        return EnvDownloadError(
            status_code,
            code,
            r_restore.redact_sensitive(detail, extra_secrets=secret_tokens),
        )
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ENOSPC:
        return EnvDownloadError(507, "insufficient_space", "缓存盘或目标盘空间不足。")
    return EnvDownloadError(500, "internal_error", "操作失败，请查看本机诊断信息。")


def _lookup_artifact(artifact_id: str, settings: Any) -> dict[str, Any]:
    if not isinstance(artifact_id, str) or not _SAFE_ARTIFACT_ID_RE.fullmatch(artifact_id):
        raise EnvDownloadError(400, "invalid_artifact", "未识别的安装包。")
    try:
        return artifacts.artifact(artifact_id, settings)
    except artifacts.UnknownArtifactError as exc:
        raise EnvDownloadError(400, "invalid_artifact", "未识别的安装包。") from exc


def _check_probe_rate_limit() -> None:
    now = time.monotonic()
    cutoff = now - _PROBE_WINDOW_SECONDS
    with _PROBE_RATE_LOCK:
        while _PROBE_TIMESTAMPS and _PROBE_TIMESTAMPS[0] < cutoff:
            _PROBE_TIMESTAMPS.popleft()
        if len(_PROBE_TIMESTAMPS) >= _PROBE_MAX_REQUESTS:
            raise EnvDownloadError(429, "rate_limited", "检测过于频繁，请稍后再试。")
        _PROBE_TIMESTAMPS.append(now)


def probe_artifact(artifact_id: str, settings: Any = None) -> dict[str, Any]:
    """Validate artifact ID, enforce rate limit, and probe download sources."""
    with _config._SETTINGS_LOCK:
        frozen_settings = _freeze_settings(settings)
    secret_tokens = r_restore.proxy_secret_tokens(frozen_settings)

    _lookup_artifact(artifact_id, frozen_settings)
    _check_probe_rate_limit()

    try:
        raw = download_engine.probe_sources(artifact_id, frozen_settings)
    except Exception as exc:
        if getattr(exc, "status_code", None) is not None and getattr(exc, "code", None):
            raise _as_env_download_error(exc, secret_tokens=secret_tokens) from exc
        raise EnvDownloadError(500, "internal_error", "操作失败，请查看本机诊断信息。") from exc

    sources_in = raw.get("sources") if isinstance(raw, dict) else []
    sources_out: list[dict[str, Any]] = []
    if isinstance(sources_in, list):
        for item in sources_in:
            if not isinstance(item, dict):
                continue
            entry = {key: item.get(key) for key in ("id", "status", "latency_ms", "message")}
            if "message" in entry and entry["message"] is not None:
                entry["message"] = r_restore.redact_sensitive(str(entry["message"]), extra_secrets=secret_tokens)
            sources_out.append(entry)
    return {"sources": sources_out}


def _norm_abs(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.path.normpath(str(path))))


def _is_same_or_descendant(candidate: Path, base: Path) -> bool:
    c_norm = _norm_abs(candidate)
    b_norm = _norm_abs(base)
    return c_norm == b_norm or c_norm.startswith(b_norm.rstrip("\\/") + os.sep)


def _protected_system_and_env_dirs(frozen_settings: Any, frozen_home: Path) -> tuple[list[Path], list[Path]]:
    """Return (no_target_or_child_dirs, no_collide_exact_or_ancestor_dirs)."""
    exact_or_child_blocked: list[Path] = []
    for env_var in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "ProgramData"):
        val = os.environ.get(env_var, "").strip()
        if val:
            exact_or_child_blocked.append(Path(val))
    for fixed_sub in ("backend", "frontend", "tools"):
        exact_or_child_blocked.append(frozen_home / fixed_sub)
    exact_or_child_blocked.extend(frozen_home / "runtime" / name for name in ("venv", "r-lib", "r-libs"))
    exact_or_child_blocked.append(Path(sys.prefix))

    data_dir_raw = str(getattr(frozen_settings, "data_dir", "") or "").strip()
    if data_dir_raw:
        exact_or_child_blocked.append(Path(data_dir_raw))

    exact_or_ancestor_blocked: list[Path] = [frozen_home]
    try:
        exact_or_ancestor_blocked.append(Path.home())
    except Exception:
        pass
    gcam_root_raw = str(getattr(frozen_settings, "gcam_root", "") or "").strip()
    if gcam_root_raw and Path(gcam_root_raw).exists():
        exact_or_child_blocked.append(Path(gcam_root_raw))
    for tool_attr in ("rscript", "java"):
        raw = str(getattr(frozen_settings, tool_attr, "") or "").strip()
        if raw:
            tp = Path(raw)
            tool_home = tp.parent.parent if tp.parent.name.lower() == "bin" else tp.parent
            if tool_attr == "rscript" and tp.parent.name.lower() == "x64" and len(tp.parents) > 2:
                tool_home = tp.parents[2]
            exact_or_child_blocked.append(tool_home)

    users_root = os.environ.get("SystemDrive", "C:") + "\\Users"
    exact_or_ancestor_blocked.append(Path(users_root))
    return exact_or_child_blocked, exact_or_ancestor_blocked


def validate_target_dir(
    raw_target: str | Path,
    component: str,
    frozen_settings: Any,
    frozen_home: Path,
) -> Path:
    """Validate absolute writable target path that never targets system/current env or non-empty dir."""
    text = str(raw_target or "").strip()
    if not text or len(text) > _MAX_TARGET_PATH_LEN:
        raise EnvDownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。")
    if text.startswith(("\\\\.\\", "\\\\?\\")):
        raise EnvDownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。")

    # Strip Windows drive prefix before checking ':' in path characters.
    tail = text[2:] if len(text) >= 2 and text[1] == ":" and text[0].isalpha() else text
    if ":" in tail or _INVALID_PATH_CHARS_RE.search(tail):
        raise EnvDownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。")

    target = Path(text)
    if not target.is_absolute() or ".." in target.parts:
        raise EnvDownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。")

    try:
        # Validate Windows path syntax and the original ancestor chain before resolving aliases.
        target = download_archive.validate_host_dir_path(target)
        resolved = target.resolve(strict=False)
    except download_engine.DownloadError as exc:
        raise _as_env_download_error(exc) from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise EnvDownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。") from exc

    if len(str(resolved)) > _MAX_TARGET_PATH_LEN or resolved == Path(resolved.anchor):
        raise EnvDownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。")

    child_blocked, ancestor_blocked = _protected_system_and_env_dirs(frozen_settings, frozen_home)
    for blocked in child_blocked:
        if not blocked.is_absolute():
            continue
        try:
            blocked = blocked.resolve(strict=False)
        except (OSError, RuntimeError, ValueError) as exc:
            raise EnvDownloadError(400, "invalid_target", "无法安全校验已有环境目录。") from exc
        if _is_same_or_descendant(resolved, blocked) or _is_same_or_descendant(blocked, resolved):
            raise EnvDownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。")
    for blocked in ancestor_blocked:
        if _is_same_or_descendant(blocked, resolved):
            raise EnvDownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。")

    # Reject symlinks / junctions on target and existing ancestors.
    if target.is_symlink() or (target.exists() and storage_safety.is_reparse_point(target)):
        raise EnvDownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。")

    existing_ancestor = resolved
    while not existing_ancestor.exists() and existing_ancestor != existing_ancestor.parent:
        existing_ancestor = existing_ancestor.parent
    if not existing_ancestor.is_dir():
        raise EnvDownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。")
    ok_reparse, _ = storage_safety.check_ancestors_no_reparse(existing_ancestor)
    if not ok_reparse or storage_safety.is_reparse_point(existing_ancestor):
        raise EnvDownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。")

    if target.exists():
        if not target.is_dir():
            raise EnvDownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。")
        try:
            if any(target.iterdir()):
                raise EnvDownloadError(409, "target_not_empty", "目标目录非空，请选择空目录。")
        except OSError as exc:
            raise EnvDownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。") from exc

    # The engine also validates writability, cache overlap, space, and platform paths.
    return resolved


def execute_download_job(
    job: jobs.Job,
    *,
    artifact_id: str,
    component: str,
    target_dir: Path,
    activate: bool,
    restore_packages: bool,
    frozen_settings: Any,
    frozen_gcam_root: Path,
    frozen_home: Path,
    expected_version: str | None = None,
    secret_tokens: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Execute download, verification, extraction/install, optional R package restore, and activation."""
    try:
        job.check_cancelled()
        job.set_download_progress(
            component=component,
            artifact_id=artifact_id,
            phase="preparing",
        )
        validate_target_dir(target_dir, component, frozen_settings, frozen_home)
        # obtain() validates both the pinned digest and any required Authenticode signature.
        obtained_path = download_engine.obtain(artifact_id, frozen_settings, job, target_dir)
        job.check_cancelled()
        validate_target_dir(target_dir, component, frozen_settings, frozen_home)

        pkg_summary: dict[str, Any] | None = None
        if component == "r":
            r_ver_target = expected_version or "4.4.0"
            installed_path, final_rscript, r_probe = r_restore.install_r_installer(
                obtained_path,
                target_dir,
                job=job,
                expected_version=r_ver_target,
            )
            job.check_cancelled()
            actual_r_ver = str(r_probe.get("version") or r_ver_target)
            if restore_packages:
                job.set_download_progress(phase="restoring_packages", speed_bps=None)
                job.log("正在依据模型 renv.lock 恢复 R 依赖包…")
                pkg_summary = r_restore.restore_r_packages(
                    final_rscript,
                    frozen_gcam_root,
                    r_version=actual_r_ver,
                    settings=frozen_settings,
                    job=job,
                    home=frozen_home,
                )
                job.check_cancelled()
                outcome = str(pkg_summary.get("outcome") or "partial")
                if outcome == "partial":
                    job.log(pkg_summary.get("message") or "R 已安装，部分依赖未就绪")
            else:
                outcome = "complete"
        else:
            job.set_download_progress(phase="extracting", speed_bps=None)
            installed_path = download_engine.extract_atomic(obtained_path, target_dir, component, job)
            job.check_cancelled()
            outcome = "complete"

        job.seal_download_for_completion()
        activated = False
        if activate:
            if component == "r" and outcome != "complete":
                activated = False
                job.log("部分依赖未就绪，已保留原有默认 R 运行环境，供重新检测和选择。")
            else:
                job.set_download_progress(phase="activating", speed_bps=None)
                job.log("正在切换并启用已安装组件…")
                env_settings.activate_tool(component, installed_path, lease_token=job.lease_token)
                activated = True

        job.set_download_progress(phase="done", progress=1.0, speed_bps=None)
        result: dict[str, Any] = {
            "outcome": outcome,
            "activated": activated,
            "component": component,
            "artifact_id": artifact_id,
            "target_dir": str(installed_path),
        }
        if pkg_summary is not None:
            result["packages"] = pkg_summary
        return result
    except JobCancelled:
        job.set_download_progress(speed_bps=None, error_code="cancelled")
        raise
    except Exception as exc:
        if job.cancel_requested:
            job.set_download_progress(speed_bps=None, error_code="cancelled")
            raise JobCancelled("任务已取消") from exc

        status_code = getattr(exc, "status_code", None)
        code = getattr(exc, "code", None)
        detail = getattr(exc, "detail", None)
        if isinstance(code, str) and code:
            error_code = code
            raw_detail = str(detail or exc)
        elif isinstance(exc, TimeoutError):
            error_code = "source_unavailable"
            raw_detail = "下载或安装超时。"
        elif isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ENOSPC:
            error_code = "insufficient_space"
            raw_detail = "缓存盘或目标盘空间不足。"
        else:
            error_code = "install_failed"
            raw_detail = "下载或安装失败，请查看本机诊断信息。"
            if status_code == 507:
                error_code = "insufficient_space"

        safe_detail = r_restore.redact_sensitive(raw_detail, extra_secrets=secret_tokens)
        job.set_download_progress(speed_bps=None, error_code=error_code)
        raise RuntimeError(safe_detail) from exc


def precheck_and_submit_download(
    artifact_id: str,
    *,
    target_dir: str | Path | None = None,
    activate: bool = False,
    restore_packages: bool | None = None,
    settings: Any = None,
) -> jobs.Job:
    """Freeze settings/roots, run atomic precheck under maintenance lease, and enqueue download job."""
    metadata = _lookup_artifact(artifact_id, settings)
    component = metadata["component"]
    if component not in _SUPPORTED_COMPONENTS:
        raise EnvDownloadError(400, "invalid_artifact", "未识别的安装包。")
    effective_restore = component == "r" and restore_packages is not False
    initial_download = {
        "component": component,
        "artifact_id": artifact_id,
        "phase": "preparing",
        "source_id": None,
        "bytes_received": 0,
        "bytes_total": metadata.get("archive_bytes"),
        "speed_bps": None,
    }
    secret_tokens: tuple[str, ...] = ()
    run_job: Callable[[jobs.Job], dict[str, Any]]

    def _precheck_under_lease() -> None:
        nonlocal run_job, secret_tokens
        with _config._SETTINGS_LOCK:
            frozen_settings = _freeze_settings(settings)
            frozen_gcam_root = Path(frozen_settings.gcam_root or _config.PATHS.root)
            frozen_home = Path(_config.HOME)
        secret_tokens = tuple(r_restore.proxy_secret_tokens(frozen_settings))
        try:
            raw_target = target_dir if target_dir is not None else artifacts.default_target_dir(artifact_id, frozen_settings)
            checked_target = validate_target_dir(raw_target, component, frozen_settings, frozen_home)
            plan = download_engine.precheck(artifact_id, frozen_settings, checked_target)
            checked_target = validate_target_dir(plan["target_dir"], component, frozen_settings, frozen_home)
        except Exception as exc:
            raise _as_env_download_error(exc, secret_tokens=secret_tokens) from exc

        def _run_job(job: jobs.Job) -> dict[str, Any]:
            return execute_download_job(
                job,
                artifact_id=artifact_id,
                component=component,
                target_dir=checked_target,
                activate=activate,
                restore_packages=effective_restore,
                frozen_settings=frozen_settings,
                frozen_gcam_root=frozen_gcam_root,
                frozen_home=frozen_home,
                expected_version=metadata["version"],
                secret_tokens=secret_tokens,
            )
        run_job = _run_job

    def run_admitted_job(job: jobs.Job) -> dict[str, Any]:
        return run_job(job)

    return jobs.MANAGER.submit_download(
        _COMPONENT_TITLES[component],
        run_admitted_job,
        kind="env_download",
        precheck=_precheck_under_lease,
        download=initial_download,
        download_scrub=lambda text: r_restore.redact_sensitive(text, extra_secrets=secret_tokens),
    )


def _scrub_value(val: Any, *, lan_sanitize: bool, extra_secrets: Iterable[str]) -> Any:
    if isinstance(val, str):
        if lan_sanitize:
            return r_restore.sanitize_text_for_lan(val, extra_secrets=extra_secrets)
        return r_restore.redact_sensitive(val, extra_secrets=extra_secrets)
    if isinstance(val, list):
        return [_scrub_value(item, lan_sanitize=lan_sanitize, extra_secrets=extra_secrets) for item in val]
    if isinstance(val, dict):
        return {
            k: _scrub_value(v, lan_sanitize=lan_sanitize, extra_secrets=extra_secrets)
            for k, v in val.items()
        }
    return val


def sanitize_download_dict(
    data: dict[str, Any] | None,
    *,
    is_local: bool,
    extra_secrets: Iterable[str] = (),
) -> dict[str, Any] | None:
    """Filter and sanitize Job.download DTO for local vs LAN callers."""
    if not isinstance(data, dict):
        return None
    if is_local:
        return _scrub_value(data, lan_sanitize=False, extra_secrets=extra_secrets)

    safe: dict[str, Any] = {}
    for key in _SAFE_LAN_DOWNLOAD_KEYS:
        if key in data:
            safe[key] = _scrub_value(data[key], lan_sanitize=True, extra_secrets=extra_secrets)
    if data.get("cleanup_warnings"):
        safe["cleanup_warnings"] = _scrub_value(
            data["cleanup_warnings"],
            lan_sanitize=True,
            extra_secrets=extra_secrets,
        )
    return safe


def sanitize_result_dict(
    result: Any,
    *,
    is_local: bool,
    extra_secrets: Iterable[str] = (),
) -> Any:
    """Filter and sanitize Job.result for local vs LAN callers."""
    if not isinstance(result, dict):
        return _scrub_value(result, lan_sanitize=not is_local, extra_secrets=extra_secrets)
    if is_local:
        return _scrub_value(result, lan_sanitize=False, extra_secrets=extra_secrets)

    safe: dict[str, Any] = {}
    for key in ("outcome", "activated", "component", "artifact_id"):
        if key in result:
            safe[key] = _scrub_value(result[key], lan_sanitize=True, extra_secrets=extra_secrets)
    pkgs = result.get("packages")
    if isinstance(pkgs, dict):
        safe_pkgs: dict[str, Any] = {}
        for pkey in (
            "outcome",
            "lock_status",
            "requested",
            "installed",
            "already_present",
            "failed",
            "skipped",
            "installed_packages",
            "missing_packages",
            "outcomes",
            "message",
        ):
            if pkey in pkgs:
                safe_pkgs[pkey] = _scrub_value(pkgs[pkey], lan_sanitize=True, extra_secrets=extra_secrets)
        safe["packages"] = safe_pkgs
    return safe


def sanitize_log_line(
    line: str,
    *,
    is_download_job: bool,
    is_local: bool,
    extra_secrets: Iterable[str] = (),
) -> str:
    """Sanitize a single job log line for SSE or job detail responses."""
    if not is_download_job:
        return line
    if not is_local:
        return r_restore.sanitize_text_for_lan(line, extra_secrets=extra_secrets)
    return r_restore.redact_sensitive(line, extra_secrets=extra_secrets)


def sanitize_job_dict(
    job_dict: dict[str, Any],
    *,
    is_local: bool,
    extra_secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """Sanitize a serialized Job dictionary according to job kind and caller locality."""
    if job_dict.get("kind") != "env_download":
        return job_dict
    out = dict(job_dict)
    # Download jobs redact using the admitted settings before storing progress/logs.
    secrets = tuple(extra_secrets)
    is_dl = True

    if out.get("title"):
        out["title"] = sanitize_log_line(
            str(out["title"]),
            is_download_job=is_dl,
            is_local=is_local,
            extra_secrets=secrets,
        )
    if out.get("error"):
        out["error"] = sanitize_log_line(
            str(out["error"]),
            is_download_job=is_dl,
            is_local=is_local,
            extra_secrets=secrets,
        )
    if isinstance(out.get("logs"), list):
        out["logs"] = [
            sanitize_log_line(
                str(line),
                is_download_job=is_dl,
                is_local=is_local,
                extra_secrets=secrets,
            )
            for line in out["logs"]
        ]
    if is_dl:
        if "download" in out:
            out["download"] = sanitize_download_dict(out.get("download"), is_local=is_local, extra_secrets=secrets)
        if "result" in out:
            out["result"] = sanitize_result_dict(out.get("result"), is_local=is_local, extra_secrets=secrets)
    return out
