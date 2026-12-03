"""Allowlisted diagnostic export, fixed Studio logs opener, and local secret/diagnostic routes."""
from __future__ import annotations

from datetime import datetime, timezone
import inspect
import json
import logging
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from .. import config as _config
from ..hostnet import is_local_client, network_status
from ..json_body import INVALID_UTF8_JSON_DETAIL, InvalidUtf8Json, decode_json_bytes
from . import chat as _chat
from . import diagnostics as _diagnostics
from . import gcam_run, jobs, local_secrets, profiles

_LOGGER = logging.getLogger(__name__)

_LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}
_ALLOWED_FETCH_SITES = {"same-origin", "same-site", "none"}
_ALLOWED_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9A-Za-z._-]+){0,4}$")
_ALLOWED_R_VER_RE = re.compile(r"^\d+(?:\.\d+){0,3}$")
_ALLOWED_R_STATUSES = frozenset({"compatible", "warning", "unknown"})
_ALLOWED_ARCHES = frozenset({"AMD64", "x86_64", "ARM64", "arm64", "x86", "i386"})
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


class DiagnosticApiError(RuntimeError):
    """Structured business/security error returned with top-level code and detail."""

    def __init__(self, status_code: int, code: str, detail: str, **extra: Any) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.extra = extra


def _ok(data: Any = None) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": True}
    if data is not None:
        out["data"] = data
    return out


def _is_link_or_reparse(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _is_trusted_local_origin_host(host: str | None) -> bool:
    if not host:
        return False
    low = host.strip().lower()
    if low in _LOCAL_HOSTNAMES:
        return True
    return is_local_client(low)


def _check_local_browser_origin(request: Request) -> None:
    sec_fetch_site = request.headers.get("sec-fetch-site")
    if sec_fetch_site is not None:
        if sec_fetch_site.strip().lower() not in _ALLOWED_FETCH_SITES:
            raise DiagnosticApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。")

    req_host = (request.url.hostname or "").strip().lower()
    if req_host and req_host != "testserver" and not _is_trusted_local_origin_host(req_host):
        raise DiagnosticApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。")

    if "origin" in request.headers:
        raw_origin = (request.headers.get("origin") or "").strip()
        if not raw_origin or raw_origin.lower() == "null":
            raise DiagnosticApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。")
        try:
            parsed = urlsplit(raw_origin)
        except ValueError as exc:
            raise DiagnosticApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。") from exc
        if parsed.scheme.lower() not in ("http", "https") or not _is_trusted_local_origin_host(parsed.hostname):
            raise DiagnosticApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。")
    elif "referer" in request.headers:
        raw_ref = (request.headers.get("referer") or "").strip()
        if not raw_ref:
            raise DiagnosticApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。")
        try:
            parsed = urlsplit(raw_ref)
        except ValueError as exc:
            raise DiagnosticApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。") from exc
        if parsed.scheme.lower() not in ("http", "https") or not _is_trusted_local_origin_host(parsed.hostname):
            raise DiagnosticApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。")


def _check_chat_write_origin(request: Request) -> None:
    """Enforce Origin/Referer/Sec-Fetch-Site checks on chat key writes."""
    sec_fetch_site = request.headers.get("sec-fetch-site")
    if sec_fetch_site is not None:
        if sec_fetch_site.strip().lower() not in _ALLOWED_FETCH_SITES:
            raise HTTPException(403, "请从本机 Studio 页面使用 AI 智能体。")

    if "origin" in request.headers:
        raw_origin = (request.headers.get("origin") or "").strip()
        if not raw_origin or raw_origin.lower() == "null":
            raise HTTPException(403, "请从本机 Studio 页面使用 AI 智能体。")
        try:
            parsed = urlsplit(raw_origin)
        except ValueError as exc:
            raise HTTPException(403, "请从本机 Studio 页面使用 AI 智能体。") from exc
        if parsed.scheme.lower() not in ("http", "https") or not _is_trusted_local_origin_host(parsed.hostname):
            raise HTTPException(403, "请从本机 Studio 页面使用 AI 智能体。")
    elif "referer" in request.headers:
        raw_ref = (request.headers.get("referer") or "").strip()
        if not raw_ref:
            raise HTTPException(403, "请从本机 Studio 页面使用 AI 智能体。")
        try:
            parsed = urlsplit(raw_ref)
        except ValueError as exc:
            raise HTTPException(403, "请从本机 Studio 页面使用 AI 智能体。") from exc
        if parsed.scheme.lower() not in ("http", "https") or not _is_trusted_local_origin_host(parsed.hostname):
            raise HTTPException(403, "请从本机 Studio 页面使用 AI 智能体。")


async def _enforce_local(
    request: Request,
    require_local: Callable[[Request], Any],
    *,
    check_origin: bool,
) -> None:
    try:
        res = require_local(request)
        if inspect.isawaitable(res):
            await res
    except HTTPException as exc:
        if exc.status_code == 403:
            raise DiagnosticApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。") from exc
        raise
    if check_origin:
        _check_local_browser_origin(request)


async def _read_json_dict(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        parsed = decode_json_bytes(raw)
    except InvalidUtf8Json as exc:
        raise DiagnosticApiError(400, "invalid_input", INVALID_UTF8_JSON_DETAIL) from exc
    except Exception as exc:
        raise DiagnosticApiError(400, "invalid_input", "请求参数无效，请检查后重试。") from exc
    if not isinstance(parsed, dict):
        raise DiagnosticApiError(400, "invalid_input", "请求参数无效，请检查后重试。")
    return parsed


def open_logs_directory() -> dict[str, bool]:
    """Open only the fixed Studio logs directory in Windows Explorer."""
    logs_dir = _config.PATHS.logs
    try:
        if _is_link_or_reparse(_config.PATHS.data) or _is_link_or_reparse(logs_dir):
            raise DiagnosticApiError(500, "open_failed", "无法打开本机日志目录。")
        if logs_dir.exists() and not logs_dir.is_dir():
            raise DiagnosticApiError(500, "open_failed", "无法打开本机日志目录。")
        logs_dir.mkdir(parents=True, exist_ok=True)
        if _is_link_or_reparse(logs_dir) or not logs_dir.is_dir():
            raise DiagnosticApiError(500, "open_failed", "无法打开本机日志目录。")
        resolved = logs_dir.resolve()
        if _is_link_or_reparse(resolved):
            raise DiagnosticApiError(500, "open_failed", "无法打开本机日志目录。")
        if os.name != "nt":
            raise DiagnosticApiError(500, "open_failed", "无法打开本机日志目录。")
        explorer = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "explorer.exe"
        subprocess.Popen([str(explorer), str(resolved)])
        return {"opened": True}
    except DiagnosticApiError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _LOGGER.warning("Failed to open fixed Studio logs directory")
        raise DiagnosticApiError(500, "open_failed", "无法打开本机日志目录。") from exc


def _alias_model_path(raw: str | None) -> str | None:
    return "<MODEL>" if str(raw or "").strip() else None


def _alias_data_path(raw: str | None) -> str | None:
    return "<DATA>" if str(raw or "").strip() else None


def _alias_logs_path(raw_data: str | None) -> str:
    return "<DATA>/logs" if str(raw_data or "").strip() else "<LOGS>"


def _alias_cache_path(raw_cache: str | None) -> str | None:
    return "<DOWNLOAD_CACHE>" if str(raw_cache or "").strip() else None


def _alias_java_path(raw: str | None) -> str | None:
    cleaned = _config.strip_tool_path(raw)
    if not cleaned:
        return None
    norm = cleaned.replace("\\", "/").rstrip("/").lower()
    if norm.endswith("/jre/bin/java.exe"):
        return "<JAVA>/jre/bin/java.exe"
    if norm.endswith("/bin/java.exe") or norm == "bin/java.exe":
        return "<JAVA>/bin/java.exe"
    if norm.endswith("/java.exe") or norm == "java.exe":
        return "<JAVA>/java.exe"
    if norm.endswith("/bin/java") or norm == "bin/java":
        return "<JAVA>/bin/java"
    if norm.endswith("/java") or norm == "java":
        return "<JAVA>/java"
    return "<JAVA>"


def _alias_rscript_path(raw: str | None) -> str | None:
    cleaned = _config.strip_tool_path(raw)
    if not cleaned:
        return None
    norm = cleaned.replace("\\", "/").rstrip("/").lower()
    if norm.endswith("/bin/x64/rscript.exe"):
        return "<R>/bin/x64/Rscript.exe"
    if norm.endswith("/bin/rscript.exe") or norm == "bin/rscript.exe":
        return "<R>/bin/Rscript.exe"
    if norm.endswith("/rscript.exe") or norm == "rscript.exe":
        return "<R>/Rscript.exe"
    if norm.endswith("/bin/rscript") or norm == "bin/rscript":
        return "<R>/bin/Rscript"
    if norm.endswith("/rscript") or norm == "rscript":
        return "<R>/Rscript"
    return "<R>"


def _safe_r_version(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned if _ALLOWED_R_VER_RE.fullmatch(cleaned) else None


def _safe_app_version(value: Any) -> str:
    text = str(value or "").strip()
    return text if _ALLOWED_VERSION_RE.fullmatch(text) else "0.2.0"


def _safe_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def build_diagnostics_payload(*, app_version: str = "0.2.0") -> dict[str, Any]:
    """Build a strict allowlist diagnostic report without personal, path, host, or secret data."""
    settings = _config.SETTINGS
    paths = _config.PATHS
    checks = _diagnostics.tool_checks()

    java_ok = bool(checks.get("java_ok", False))
    rscript_ok = bool(checks.get("rscript_ok", False))
    raw_r_status = str(checks.get("r_version_status") or "unknown").strip()
    r_version_status = raw_r_status if raw_r_status in _ALLOWED_R_STATUSES else "unknown"
    r_version = _safe_r_version(checks.get("r_version"))
    r_recommended = _safe_r_version(checks.get("r_recommended"))

    try:
        gcam_ready = bool(paths.gcam_exe.is_file() and paths.baseline_xml.is_dir())
    except OSError:
        gcam_ready = False
    try:
        model_interface_exists = bool(paths.model_interface_jar.is_file())
    except OSError:
        model_interface_exists = False

    key_info = local_secrets.llm_key_status()
    proxy_info = local_secrets.proxy_secret_status()
    net = network_status()

    counts_failed = False
    try:
        profiles_count: int | None = len(profiles.list_profiles())
    except Exception:
        profiles_count = None
        counts_failed = True
    try:
        runs_count: int | None = len(gcam_run.list_runs())
    except Exception:
        runs_count = None
        counts_failed = True
    try:
        active_jobs = sum(
            1 for job in jobs.MANAGER.jobs.values() if job.status in ("queued", "running")
        )
    except Exception:
        active_jobs = None
        counts_failed = True

    raw_strategy = getattr(settings, "download_strategy", None)
    download_strategy = raw_strategy if raw_strategy in ("auto", "official", "mirror") else None
    download_proxy_configured = bool(str(getattr(settings, "download_proxy", "") or "").strip())

    warnings: list[str] = []
    if not gcam_ready:
        warnings.append("GCAM 模型目录未就绪")
    if not java_ok:
        warnings.append("Java 未就绪")
    if not rscript_ok:
        warnings.append("R 未就绪")
    if r_version_status == "warning":
        warnings.append("R 版本与推荐版本不一致")
    if not model_interface_exists:
        warnings.append("缺少 ModelInterface.jar")
    if key_info["state"] == "unreadable":
        warnings.append("已保存的 AI Key 无法读取")
    if proxy_info["state"] == "unreadable":
        warnings.append("已保存的代理凭据无法读取")
    if counts_failed:
        warnings.append("部分状态统计无法读取")

    machine = platform.machine()
    arch = machine if machine in _ALLOWED_ARCHES else "other"
    lang = settings.language if settings.language in ("zh-CN", "en-US", "en") else "custom"
    theme = settings.theme if settings.theme in ("light", "dark", "system") else "custom"

    if net.get("bind_host") is None:
        bind_mode = "unknown"
    elif net.get("lan_enabled"):
        bind_mode = "lan"
    else:
        bind_mode = "loopback"

    return {
        "schema_version": 1,
        "app_version": _safe_app_version(app_version),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "platform": {
            "os": sys.platform,
            "arch": arch,
            "python_version": platform.python_version(),
        },
        "tools": {
            "java_ok": java_ok,
            "rscript_ok": rscript_ok,
            "r_version": r_version,
            "r_recommended": r_recommended,
            "r_version_status": r_version_status,
            "gcam_ready": gcam_ready,
            "model_interface_exists": model_interface_exists,
        },
        "paths": {
            "model": _alias_model_path(settings.gcam_root),
            "data": _alias_data_path(settings.data_dir),
            "logs": _alias_logs_path(settings.data_dir),
            "java": _alias_java_path(settings.java),
            "rscript": _alias_rscript_path(settings.rscript),
            "download_cache": _alias_cache_path(getattr(settings, "download_cache_dir", None)),
        },
        "settings": {
            "language": lang,
            "theme": theme,
            "max_builds": _safe_int(settings.max_builds, 3),
            "max_runs_kept": _safe_int(settings.max_runs_kept, 20),
            "download_strategy": download_strategy,
            "download_proxy_configured": download_proxy_configured,
            "download_proxy_has_credentials": proxy_info["state"] == "set",
            "download_proxy_secret_state": proxy_info["state"],
        },
        "chat": {
            "configured": bool(_chat.configured()),
            "base_url_configured": bool(_chat.valid_base_url(str(settings.llm_base_url or "").strip())),
            "model_configured": bool(str(settings.llm_model or "").strip()),
            "key_source": key_info["source"],
            "key_state": key_info["state"],
        },
        "network": {
            "lan_enabled": bool(net.get("lan_enabled", False)),
            "bind_mode": bind_mode,
        },
        "counts": {
            "profiles": profiles_count,
            "runs": runs_count,
            "active_jobs": active_jobs,
        },
        "warnings": warnings,
    }


def register_routes(
    app: FastAPI,
    *,
    require_local: Callable[[Request], Any],
    require_chat_console: Callable[[Request], Any],
) -> None:
    """Register secret management, logs opener, and diagnostic export endpoints."""
    if getattr(app.state, "_secret_diagnostic_routes_registered", False):
        return
    app.state._secret_diagnostic_routes_registered = True

    @app.exception_handler(DiagnosticApiError)
    async def handle_diagnostic_error(_request: Request, exc: DiagnosticApiError) -> JSONResponse:
        content: dict[str, Any] = {"detail": exc.detail, "code": exc.code}
        content.update(exc.extra)
        return JSONResponse(status_code=exc.status_code, content=content)

    @app.put("/api/chat/key")
    async def put_chat_key(request: Request) -> dict[str, Any]:
        res = require_chat_console(request)
        if inspect.isawaitable(res):
            await res
        _check_chat_write_origin(request)

        raw = await request.body()
        if not raw or not raw.strip():
            raise DiagnosticApiError(400, "invalid_input", "请求参数无效，请检查后重试。")
        try:
            body = decode_json_bytes(raw)
        except InvalidUtf8Json as exc:
            raise DiagnosticApiError(400, "invalid_input", INVALID_UTF8_JSON_DETAIL) from exc
        except Exception as exc:
            raise DiagnosticApiError(400, "invalid_input", "请求参数无效，请检查后重试。") from exc
        if not isinstance(body, dict) or set(body) - {"api_key"}:
            raise DiagnosticApiError(400, "invalid_input", "请求参数无效，请检查后重试。")
        if "api_key" not in body:
            raise DiagnosticApiError(400, "empty_key", "请输入 Key，清除请使用删除操作。")
        raw_key = body["api_key"]
        if not isinstance(raw_key, str):
            raise DiagnosticApiError(400, "invalid_input", "请求参数无效，请检查后重试。")
        cleaned = raw_key.strip()
        if not cleaned:
            raise DiagnosticApiError(400, "empty_key", "请输入 Key，清除请使用删除操作。")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise DiagnosticApiError(400, "invalid_input", "请求参数无效，请检查后重试。")
        try:
            return _ok(local_secrets.set_llm_key(cleaned))
        except local_secrets.SecretStoreUnavailableError as exc:
            raise DiagnosticApiError(503, "secret_store_unavailable", "无法使用本机密钥保护服务。") from exc
        except ValueError as exc:
            raise DiagnosticApiError(400, "invalid_input", "请求参数无效，请检查后重试。") from exc

    @app.delete("/api/chat/key")
    async def delete_chat_key(request: Request) -> dict[str, Any]:
        res = require_chat_console(request)
        if inspect.isawaitable(res):
            await res
        _check_chat_write_origin(request)
        try:
            return _ok(local_secrets.clear_llm_key())
        except local_secrets.SecretStoreUnavailableError as exc:
            raise DiagnosticApiError(503, "secret_store_unavailable", "无法更新本机密钥存储。") from exc

    @app.post("/api/maintenance/open-logs")
    async def post_maintenance_open_logs(request: Request) -> dict[str, Any]:
        await _enforce_local(request, require_local, check_origin=True)
        body = await _read_json_dict(request)
        if body:
            raise DiagnosticApiError(400, "invalid_input", "请求参数无效，请检查后重试。")
        return _ok(open_logs_directory())

    @app.get("/api/diagnostics/export")
    async def get_diagnostics_export(request: Request) -> Response:
        await _enforce_local(request, require_local, check_origin=True)
        try:
            payload = build_diagnostics_payload(app_version=str(getattr(app, "version", "0.2.0")))
            content = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
        except DiagnosticApiError:
            raise
        except Exception as exc:
            _LOGGER.warning("Failed to build diagnostic export")
            raise DiagnosticApiError(500, "diagnostics_error", "生成诊断文件失败。") from exc
        return Response(
            content=content,
            media_type="application/json",
            headers={
                "Content-Disposition": 'attachment; filename="gcam-studio-diagnostics.json"',
                "Cache-Control": "no-store",
            },
        )
