"""FastAPI route registration and local-origin security guards for storage APIs."""
from __future__ import annotations

import inspect
import logging
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .hostnet import is_local_client
from .json_body import INVALID_UTF8_JSON_DETAIL, InvalidUtf8Json, decode_json_bytes
from .services import jobs, storage
from .services.storage import StorageApiError

_LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}
_ALLOWED_CLEANUP_KEYS = {"dry_run", "preview_id", "profile_id"}
_ALLOWED_FETCH_SITES = {"same-origin", "same-site", "none"}
_LOGGER = logging.getLogger(__name__)


def _ok(data: Any = None) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": True}
    if data is not None:
        out["data"] = data
    return out


def _is_trusted_origin_host(host: str | None) -> bool:
    if not host:
        return False
    low = host.strip().lower()
    if low in _LOCAL_HOSTNAMES:
        return True
    return is_local_client(low)


def _check_browser_origin(request: Request) -> None:
    sec_fetch_site = request.headers.get("sec-fetch-site")
    if sec_fetch_site is not None:
        if sec_fetch_site.strip().lower() not in _ALLOWED_FETCH_SITES:
            raise StorageApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。")

    req_host = (request.url.hostname or "").strip().lower()
    if req_host and req_host != "testserver" and not _is_trusted_origin_host(req_host):
        raise StorageApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。")

    if "origin" in request.headers:
        raw_origin = (request.headers.get("origin") or "").strip()
        if not raw_origin or raw_origin.lower() == "null":
            raise StorageApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。")
        try:
            parsed = urlsplit(raw_origin)
        except ValueError as exc:
            raise StorageApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。") from exc
        if parsed.scheme.lower() not in ("http", "https") or not _is_trusted_origin_host(parsed.hostname):
            raise StorageApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。")
    elif "referer" in request.headers:
        raw_ref = (request.headers.get("referer") or "").strip()
        if not raw_ref:
            raise StorageApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。")
        try:
            parsed = urlsplit(raw_ref)
        except ValueError as exc:
            raise StorageApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。") from exc
        if parsed.scheme.lower() not in ("http", "https") or not _is_trusted_origin_host(parsed.hostname):
            raise StorageApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。")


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
            raise StorageApiError(403, "local_only", "此操作只能在运行模型的电脑上进行。") from exc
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
        raise StorageApiError(400, "invalid_input", INVALID_UTF8_JSON_DETAIL) from exc
    except Exception as exc:
        raise StorageApiError(400, "invalid_input", "请求参数无效，请检查后重试。") from exc
    if not isinstance(parsed, dict):
        raise StorageApiError(400, "invalid_input", "请求参数无效，请检查后重试。")
    return parsed


def require_no_maintenance() -> None:
    """Reject job submissions early while an exclusive maintenance gate or download lease is active."""
    if jobs.MANAGER.active_maintenance() is not None:
        raise jobs.ManagerBusyError("环境维护中，请结束后再提交任务。")


def register_storage_routes(app: FastAPI, require_local: Callable[[Request], Any]) -> None:
    """Register storage endpoints, auth guards, and busy/storage error handlers on ``app``."""
    if getattr(app.state, "_storage_routes_registered", False):
        return
    app.state._storage_routes_registered = True

    try:
        storage.recover_pending_operations()
    except Exception:
        _LOGGER.exception("Failed to run startup storage recovery")

    @app.exception_handler(jobs.ManagerBusyError)
    async def handle_manager_busy(_request: Request, exc: jobs.ManagerBusyError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail, "code": exc.code},
        )

    @app.exception_handler(StorageApiError)
    async def handle_storage_error(_request: Request, exc: StorageApiError) -> JSONResponse:
        content: dict[str, Any] = {"detail": exc.detail, "code": exc.code}
        content.update(exc.extra)
        return JSONResponse(status_code=exc.status_code, content=content)

    @app.get("/api/storage")
    async def api_get_storage(request: Request) -> dict[str, Any]:
        await _enforce_local(request, require_local, check_origin=False)
        try:
            return _ok(storage.get_storage_stats())
        except (StorageApiError, jobs.ManagerBusyError, HTTPException):
            raise
        except Exception as exc:
            _LOGGER.exception("Failed to read storage statistics")
            raise StorageApiError(500, "internal_error", "操作失败，请查看本机诊断信息。") from exc

    @app.post("/api/storage/cleanup")
    async def api_storage_cleanup(request: Request) -> dict[str, Any]:
        await _enforce_local(request, require_local, check_origin=True)
        body = await _read_json_dict(request)
        if set(body) - _ALLOWED_CLEANUP_KEYS:
            raise StorageApiError(400, "invalid_input", "请求参数无效，请检查后重试。")

        dry_run = body.get("dry_run", True)
        if not isinstance(dry_run, bool):
            raise StorageApiError(400, "invalid_input", "请求参数无效，请检查后重试。")

        profile_id = body.get("profile_id")
        if profile_id is not None and not isinstance(profile_id, str):
            raise StorageApiError(400, "invalid_input", "请求参数无效，请检查后重试。")

        try:
            if dry_run:
                return _ok(storage.preview_cleanup(profile_id=profile_id))
            preview_id = body.get("preview_id")
            if not isinstance(preview_id, str) or not preview_id.strip():
                raise StorageApiError(400, "invalid_input", "请求参数无效，请检查后重试。")
            return _ok(storage.execute_cleanup(preview_id, profile_id=profile_id))
        except (StorageApiError, jobs.ManagerBusyError, HTTPException):
            raise
        except Exception as exc:
            _LOGGER.exception("Failed to process storage cleanup")
            raise StorageApiError(500, "internal_error", "操作失败，请查看本机诊断信息。") from exc

    @app.delete("/api/runs/{run_id}")
    async def api_delete_run(request: Request, run_id: str) -> dict[str, Any]:
        await _enforce_local(request, require_local, check_origin=True)
        body = await _read_json_dict(request)
        try:
            return _ok(storage.delete_run(run_id, body.get("confirm_run_id")))
        except (StorageApiError, jobs.ManagerBusyError, HTTPException):
            raise
        except Exception as exc:
            _LOGGER.exception("Failed to delete run %s", run_id)
            raise StorageApiError(500, "internal_error", "操作失败，请查看本机诊断信息。") from exc
