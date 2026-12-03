"""FastAPI route registration, local-origin guards, and LAN sanitization for env downloads."""
from __future__ import annotations

import asyncio
import inspect
from ipaddress import ip_address
import logging
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .hostnet import is_local_client
from .json_body import INVALID_UTF8_JSON_DETAIL, InvalidUtf8Json, decode_json_bytes
from .services import env_install, jobs
from .services.env_install import EnvDownloadError

_LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}
_ALLOWED_FETCH_SITES = {"same-origin", "none"}
_ALLOWED_PROBE_KEYS = {"artifact_id"}
_ALLOWED_DOWNLOAD_KEYS = {"artifact_id", "target_dir", "activate", "restore_packages"}
_LOGGER = logging.getLogger(__name__)


def _ok(data: Any = None) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": True}
    if data is not None:
        out["data"] = data
    return out


def is_local_request(request: Request | None) -> bool:
    """Return True for direct in-process calls (request=None) or verified local TCP peers."""
    if request is None:
        return True
    client = getattr(request, "client", None)
    host = getattr(client, "host", "") if client is not None else ""
    return is_local_client(host)


def _is_trusted_origin_host(host: str | None) -> bool:
    if not host:
        return False
    low = host.strip().lower()
    if low in _LOCAL_HOSTNAMES:
        return True
    try:
        address = ip_address(low)
    except ValueError:
        return False
    return is_local_client(str(address))


def _check_browser_origin(request: Request) -> None:
    sec_fetch_site = request.headers.get("sec-fetch-site")
    if sec_fetch_site is not None:
        if sec_fetch_site.strip().lower() not in _ALLOWED_FETCH_SITES:
            raise EnvDownloadError(403, "local_only", "此操作只能在运行模型的电脑上进行。")

    error = EnvDownloadError(403, "local_only", "此操作只能在运行模型的电脑上进行。")
    browser_url = request.headers.get("origin", request.headers.get("referer"))
    try:
        expected = urlsplit(str(request.url))
        if not _is_trusted_origin_host(expected.hostname):
            raise error
        if browser_url is not None:
            supplied = urlsplit(browser_url)

            def origin(url):
                return url.scheme, url.hostname, url.port or (443 if url.scheme == "https" else 80)

            if supplied.username or supplied.password or origin(supplied) != origin(expected):
                raise error
    except ValueError as exc:
        raise error from exc


def _enforce_local_sync(
    request: Request,
    require_local: Callable[[Request], Any],
    *,
    check_origin: bool,
) -> None:
    try:
        res = require_local(request)
        if inspect.isawaitable(res):
            raise RuntimeError("async require_local is not supported in synchronous guard")
    except HTTPException as exc:
        if exc.status_code == 403:
            raise EnvDownloadError(403, "local_only", "此操作只能在运行模型的电脑上进行。") from exc
        raise
    if check_origin:
        _check_browser_origin(request)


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
            raise EnvDownloadError(403, "local_only", "此操作只能在运行模型的电脑上进行。") from exc
        raise
    if check_origin:
        _check_browser_origin(request)


async def _read_json_dict(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        parsed = decode_json_bytes(raw)
    except InvalidUtf8Json as exc:
        raise EnvDownloadError(400, "invalid_input", INVALID_UTF8_JSON_DETAIL) from exc
    except Exception as exc:
        raise EnvDownloadError(400, "invalid_input", "请求参数无效，请检查后重试。") from exc
    if not isinstance(parsed, dict):
        raise EnvDownloadError(400, "invalid_input", "请求参数无效，请检查后重试。")
    return parsed


def serialize_job(job: jobs.Job, *, is_local: bool, include_logs: bool = False) -> dict[str, Any]:
    """Serialize a Job with secret scrubbing and LAN omission for env_download jobs."""
    return env_install.sanitize_job_dict(
        job.to_dict(include_logs=include_logs),
        is_local=is_local,
    )


def serialize_job_list(*, is_local: bool) -> list[dict[str, Any]]:
    """Serialize all jobs with secret scrubbing and LAN omission for env_download jobs."""
    return [
        env_install.sanitize_job_dict(item, is_local=is_local)
        for item in jobs.MANAGER.list()
    ]


def sanitize_sse_line(line: str, *, job: jobs.Job, is_local: bool) -> str:
    """Sanitize a single SSE log line for a Job."""
    return env_install.sanitize_log_line(
        line,
        is_download_job=(job.kind == "env_download"),
        is_local=is_local,
    )


def cancel_job_with_guard(
    job_id: str,
    request: Request | None,
    require_local: Callable[[Request], Any],
) -> dict[str, Any]:
    """Enforce local-only + origin check when cancelling an env_download job."""
    job = jobs.MANAGER.get(job_id)
    if job is not None and job.kind == "env_download" and request is not None:
        _enforce_local_sync(request, require_local, check_origin=True)
    return {"cancelled": jobs.MANAGER.cancel(job_id)}


def register_env_download_routes(app: FastAPI, require_local: Callable[[Request], Any]) -> None:
    """Register /api/env/probe, /api/env/download, and download error handlers on ``app``."""
    if getattr(app.state, "_env_download_routes_registered", False):
        return
    app.state._env_download_routes_registered = True

    if not getattr(app.state, "_storage_routes_registered", False):
        @app.exception_handler(jobs.ManagerBusyError)
        async def handle_manager_busy(_request: Request, exc: jobs.ManagerBusyError) -> JSONResponse:
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail, "code": exc.code},
            )

    @app.exception_handler(EnvDownloadError)
    async def handle_env_download_error(_request: Request, exc: EnvDownloadError) -> JSONResponse:
        content: dict[str, Any] = {"detail": exc.detail, "code": exc.code}
        content.update(exc.extra)
        return JSONResponse(status_code=exc.status_code, content=content)

    @app.post("/api/env/probe")
    async def api_env_probe(request: Request) -> dict[str, Any]:
        await _enforce_local(request, require_local, check_origin=True)
        body = await _read_json_dict(request)
        if set(body) - _ALLOWED_PROBE_KEYS:
            raise EnvDownloadError(400, "invalid_input", "请求参数无效，请检查后重试。")
        artifact_id = body.get("artifact_id")
        if not isinstance(artifact_id, str) or not artifact_id.strip():
            raise EnvDownloadError(400, "invalid_input", "请求参数无效，请检查后重试。")
        try:
            data = await asyncio.to_thread(env_install.probe_artifact, artifact_id.strip())
            return _ok(data)
        except (EnvDownloadError, jobs.ManagerBusyError, HTTPException):
            raise
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            code = getattr(exc, "code", None)
            detail = getattr(exc, "detail", None)
            if isinstance(status_code, int) and isinstance(code, str) and isinstance(detail, str):
                raise env_install._as_env_download_error(exc) from exc
            _LOGGER.error("Failed to probe download sources (%s)", type(exc).__name__)
            raise EnvDownloadError(500, "internal_error", "操作失败，请查看本机诊断信息。") from exc

    @app.post("/api/env/download")
    async def api_env_download(request: Request) -> dict[str, Any]:
        await _enforce_local(request, require_local, check_origin=True)
        body = await _read_json_dict(request)
        if set(body) - _ALLOWED_DOWNLOAD_KEYS:
            raise EnvDownloadError(400, "invalid_input", "请求参数无效，请检查后重试。")

        artifact_id = body.get("artifact_id")
        if not isinstance(artifact_id, str) or not artifact_id.strip():
            raise EnvDownloadError(400, "invalid_input", "请求参数无效，请检查后重试。")

        target_dir = body.get("target_dir")
        if target_dir is not None and not isinstance(target_dir, str):
            raise EnvDownloadError(400, "invalid_input", "请求参数无效，请检查后重试。")

        raw_activate = body.get("activate", False)
        if raw_activate is None:
            activate = False
        elif isinstance(raw_activate, bool):
            activate = raw_activate
        else:
            raise EnvDownloadError(400, "invalid_input", "请求参数无效，请检查后重试。")

        raw_restore = body.get("restore_packages", None)
        if raw_restore is not None and not isinstance(raw_restore, bool):
            raise EnvDownloadError(400, "invalid_input", "请求参数无效，请检查后重试。")

        try:
            job = await asyncio.to_thread(
                env_install.precheck_and_submit_download,
                artifact_id.strip(),
                target_dir=target_dir,
                activate=activate,
                restore_packages=raw_restore,
            )
            return _ok(serialize_job(job, is_local=True))
        except (EnvDownloadError, jobs.ManagerBusyError, HTTPException):
            raise
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            code = getattr(exc, "code", None)
            detail = getattr(exc, "detail", None)
            if isinstance(status_code, int) and isinstance(code, str) and isinstance(detail, str):
                raise env_install._as_env_download_error(exc) from exc
            _LOGGER.error("Failed to submit environment download job (%s)", type(exc).__name__)
            raise EnvDownloadError(500, "internal_error", "操作失败，请查看本机诊断信息。") from exc
