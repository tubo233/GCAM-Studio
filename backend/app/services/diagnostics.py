"""Cached executable checks; existence alone does not establish a usable runtime."""
from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .. import config as _config
from . import r_restore
from .runtime_probe import (
    lockfile_signature,
    probe_java_candidate,
    probe_r_candidate,
    read_r_recommendation,
)

_cache: tuple[tuple, float, dict] | None = None
_lock = threading.Lock()
_CACHE_TTL_SECONDS = 120


def clear_cache() -> None:
    """Invalidate the cached runtime diagnostics result."""
    global _cache
    with _lock:
        _cache = None


def _active_gcam_root(settings: _config.AppSettings, paths: _config.Paths) -> Path | None:
    root_text = str(paths.root)
    if root_text and root_text != ".":
        return paths.root
    raw = str(settings.gcam_root or "").strip()
    return Path(raw) if raw else None


def _file_stat_key(path: Path | None) -> tuple[Any, ...]:
    if path is None:
        return (None,)
    try:
        if not path.exists():
            return (str(path), False)
        st = path.stat()
        return (str(path), True, path.is_dir(), st.st_size, st.st_mtime_ns)
    except OSError as exc:
        return (str(path), "error", str(exc))


def _cache_key(settings: _config.AppSettings, paths: _config.Paths) -> tuple[Any, ...]:
    java_layout = _config.resolve_java_layout(settings.java)
    rscript_text = _config.normalize_rscript_path(settings.rscript)
    rscript_path = Path(rscript_text) if rscript_text else None
    gcam_root = _active_gcam_root(settings, paths)
    r_library, _restored = r_restore.select_r_library(settings)
    return (
        str(settings.java),
        _file_stat_key(java_layout["executable"]),
        _file_stat_key(java_layout["jvm_dll"]),
        str(settings.rscript),
        _file_stat_key(rscript_path),
        _file_stat_key(r_library),
        _file_stat_key(paths.r_lib),
        str(settings.gcam_root),
        str(gcam_root) if gcam_root is not None else "",
        lockfile_signature(gcam_root),
        str(_config.HOME),
    )


def tool_checks(*, force: bool = False) -> dict[str, Any]:
    with _lock:
        return _tool_checks(force=force)


def _tool_checks(*, force: bool = False) -> dict[str, Any]:
    global _cache
    settings = _config.SETTINGS
    paths = _config.PATHS
    key = _cache_key(settings, paths)
    if not force and _cache and _cache[0] == key and time.monotonic() - _cache[1] < _CACHE_TTL_SECONDS:
        return dict(_cache[2])

    gcam_root = _active_gcam_root(settings, paths)
    rec = read_r_recommendation(gcam_root)
    result: dict[str, Any] = {
        "java_ok": False,
        "rscript_ok": False,
        "java_message": "未配置 Java",
        "rscript_message": "未配置 Rscript",
        "r_version": None,
        "r_recommended": rec["recommended"],
        "r_version_status": "unknown",
    }

    env, _library, _restored = r_restore.r_library_env(settings)

    if _config.strip_tool_path(settings.java):
        java_probe = probe_java_candidate(
            settings.java,
            selected=True,
            base_env=env,
            runner=subprocess.run,
        )
        result["java_ok"] = bool(java_probe["usable"])
        result["java_message"] = str(java_probe["message"])

    if _config.strip_tool_path(settings.rscript):
        r_probe = probe_r_candidate(
            settings.rscript,
            recommended=rec["recommended"],
            check_packages=True,
            selected=True,
            base_env=env,
            runner=subprocess.run,
        )
        result["rscript_ok"] = bool(r_probe["usable"])
        result["rscript_message"] = str(r_probe["message"])
        result["r_version"] = r_probe["version"]
        result["r_recommended"] = r_probe["recommended"]
        result["r_version_status"] = r_probe["version_status"]

    _cache = (key, time.monotonic(), result)
    return dict(result)
