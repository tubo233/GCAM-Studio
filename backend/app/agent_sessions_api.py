"""HTTP routes for persistent AI agent chat sessions (B1).

The guard is injected by ``api.py`` so this module stays independent of the
access policy. B8 passes ``_require_agent_access``: local users and explicitly
scoped private/LAN colleagues share the same session store.
"""
from __future__ import annotations

import inspect
import logging
from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .json_body import INVALID_UTF8_JSON_DETAIL, InvalidUtf8Json, decode_json_bytes
from .services import agent_sessions, jobs
from .services.agent_sessions import AgentSessionsError

_LOGGER = logging.getLogger(__name__)
_PUT_KEYS = {"title", "messages", "base_updated_at"}
_PATCH_KEYS = {"title"}
MAX_REQUEST_BYTES = agent_sessions.MAX_REQUEST_BYTES


def _ok(data: Any = None) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": True}
    if data is not None:
        out["data"] = data
    return out


async def _require_guard(request: Request, guard: Callable[[Request], Any]) -> None:
    result = guard(request)
    if inspect.isawaitable(result):
        await result


def _request_limit() -> int:
    """Return the effective JSON transport limit.

    Reading both values keeps a narrowed test or deployment override in
    ``agent_sessions`` effective while still allowing this module to expose
    the transport cap directly.
    """
    return min(int(agent_sessions.MAX_REQUEST_BYTES), int(MAX_REQUEST_BYTES))


def _too_large_detail(limit: int) -> str:
    mib = limit / (1024 * 1024)
    return f"请求内容超过 {mib:g} MiB 传输上限，请删减消息后再保存。"


async def _read_json_object(request: Request) -> dict[str, Any]:
    limit = _request_limit()
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_size = int(declared.strip())
        except (TypeError, ValueError):
            declared_size = None
        if declared_size is not None and declared_size > limit:
            raise AgentSessionsError(413, "too_large", _too_large_detail(limit))

    raw = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(raw) + len(chunk) > limit:
            raise AgentSessionsError(413, "too_large", _too_large_detail(limit))
        raw.extend(chunk)

    if not raw or not raw.strip():
        raise AgentSessionsError(400, "invalid_input", "请求参数无效，请检查后重试。")
    try:
        body = decode_json_bytes(bytes(raw))
    except InvalidUtf8Json as exc:
        raise AgentSessionsError(400, "invalid_input", INVALID_UTF8_JSON_DETAIL) from exc
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise AgentSessionsError(400, "invalid_input", "请求参数无效，请检查后重试。") from exc
    if not isinstance(body, dict):
        raise AgentSessionsError(400, "invalid_input", "请求参数无效，请检查后重试。")
    return body


def _reject_unknown(body: dict[str, Any], allowed: set[str]) -> None:
    if set(body) - allowed:
        raise AgentSessionsError(400, "invalid_input", "请求参数无效，请检查后重试。")


def register_agent_session_routes(
    app: FastAPI,
    require_chat_console: Callable[[Request], Any],
) -> None:
    if getattr(app.state, "_agent_session_routes_registered", False):
        return
    app.state._agent_session_routes_registered = True

    @app.exception_handler(AgentSessionsError)
    async def handle_agent_sessions_error(_request: Request, exc: AgentSessionsError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail, "code": exc.code})

    @app.exception_handler(jobs.ManagerBusyError)
    async def handle_agent_session_busy(_request: Request, exc: jobs.ManagerBusyError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail, "code": exc.code})

    @app.get("/api/agent/sessions")
    async def agent_sessions_list(request: Request) -> dict[str, Any]:
        await _require_guard(request, require_chat_console)
        try:
            return _ok({"items": agent_sessions.list_sessions()})
        except (AgentSessionsError, jobs.ManagerBusyError):
            raise
        except Exception:
            _LOGGER.error("Failed to list agent sessions")
            raise AgentSessionsError(500, "internal_error", "操作失败，请查看本机诊断信息。") from None

    @app.get("/api/agent/sessions/{session_id}")
    async def agent_sessions_detail(request: Request, session_id: str) -> dict[str, Any]:
        await _require_guard(request, require_chat_console)
        try:
            return _ok(agent_sessions.get_session(session_id))
        except (AgentSessionsError, jobs.ManagerBusyError):
            raise
        except Exception:
            _LOGGER.error("Failed to read an agent session")
            raise AgentSessionsError(500, "internal_error", "操作失败，请查看本机诊断信息。") from None

    @app.put("/api/agent/sessions/{session_id}")
    async def agent_sessions_put(request: Request, session_id: str) -> dict[str, Any]:
        await _require_guard(request, require_chat_console)
        body = await _read_json_object(request)
        _reject_unknown(body, _PUT_KEYS)
        if "title" not in body or "messages" not in body:
            raise AgentSessionsError(400, "invalid_input", "请求参数无效，请检查后重试。")
        try:
            session = agent_sessions.save_session(
                session_id,
                body.get("title"),
                body.get("messages"),
                body.get("base_updated_at"),
            )
            return _ok(session)
        except (AgentSessionsError, jobs.ManagerBusyError):
            raise
        except Exception:
            _LOGGER.error("Failed to save an agent session")
            raise AgentSessionsError(500, "internal_error", "操作失败，请查看本机诊断信息。") from None

    @app.patch("/api/agent/sessions/{session_id}")
    async def agent_sessions_patch(request: Request, session_id: str) -> dict[str, Any]:
        await _require_guard(request, require_chat_console)
        body = await _read_json_object(request)
        _reject_unknown(body, _PATCH_KEYS)
        if "title" not in body:
            raise AgentSessionsError(400, "invalid_input", "请求参数无效，请检查后重试。")
        try:
            return _ok(agent_sessions.patch_session(session_id, body.get("title")))
        except (AgentSessionsError, jobs.ManagerBusyError):
            raise
        except Exception:
            _LOGGER.error("Failed to update an agent session")
            raise AgentSessionsError(500, "internal_error", "操作失败，请查看本机诊断信息。") from None

    @app.delete("/api/agent/sessions/{session_id}")
    async def agent_sessions_delete(request: Request, session_id: str) -> dict[str, Any]:
        await _require_guard(request, require_chat_console)
        try:
            return _ok(agent_sessions.delete_session(session_id))
        except (AgentSessionsError, jobs.ManagerBusyError):
            raise
        except Exception:
            _LOGGER.error("Failed to delete an agent session")
            raise AgentSessionsError(500, "internal_error", "操作失败，请查看本机诊断信息。") from None
