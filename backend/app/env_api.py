"""FastAPI routes for local environment detection."""
from __future__ import annotations

import logging
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .services import env_detect, jobs
from .services.env_settings import EnvSettingsError

_LOGGER = logging.getLogger(__name__)


def _ok(data: Any = None) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": True}
    if data is not None:
        out["data"] = data
    return out


def register_env_routes(app: FastAPI, require_local: Callable[[Request], Any]) -> None:
    """Register environment detection endpoint and error handlers on ``app``."""
    if getattr(app.state, "_env_routes_registered", False):
        return
    app.state._env_routes_registered = True

    @app.exception_handler(EnvSettingsError)
    async def handle_env_settings_error(_request: Request, exc: EnvSettingsError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail, "code": exc.code},
        )

    @app.exception_handler(jobs.ManagerBusyError)
    async def handle_env_manager_busy(_request: Request, exc: jobs.ManagerBusyError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail, "code": exc.code},
        )

    @app.get("/api/env/detect")
    def api_env_detect(request: Request, refresh: str = "false") -> dict[str, Any]:
        try:
            require_local(request)
        except HTTPException as exc:
            if exc.status_code == 403:
                raise EnvSettingsError(403, "local_only", "此操作只能在运行模型的电脑上进行。") from exc
            raise
        refresh_value = refresh.lower()
        if refresh_value not in {"1", "true", "t", "yes", "y", "on", "0", "false", "f", "no", "n", "off"}:
            raise EnvSettingsError(400, "invalid_input", "请求参数无效，请检查后重试。")
        try:
            return _ok(env_detect.detect_environment(refresh=refresh_value in {"1", "true", "t", "yes", "y", "on"}))
        except (EnvSettingsError, HTTPException):
            raise
        except Exception as exc:
            _LOGGER.error("Failed to detect local environment")
            raise EnvSettingsError(500, "internal_error", "操作失败，请查看本机诊断信息。") from exc
