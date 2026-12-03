"""Small UTF-8 JSON helpers shared by the API body readers."""

from __future__ import annotations

import json
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException

INVALID_UTF8_JSON_DETAIL = "请求内容不是有效的 UTF-8 编码 JSON，无法解析。"


class InvalidUtf8Json(ValueError):
    """The request body bytes are not valid UTF-8, before any JSON parsing."""

    def __init__(self) -> None:
        super().__init__(INVALID_UTF8_JSON_DETAIL)


def _decode_utf8(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidUtf8Json() from exc


def decode_json_bytes(raw: bytes) -> Any:
    """Decode and parse a UTF-8 request body, keeping decode errors distinct."""
    return json.loads(_decode_utf8(raw))


class _Utf8JsonRequest(Request):
    async def body(self) -> bytes:
        raw = await super().body()
        if not self.headers.get("content-type"):
            # FastAPI versions differ on whether a missing header triggers JSON
            # parsing. Check encoding here without changing their body validation.
            _decode_utf8(raw)
        return raw

    async def json(self) -> Any:
        if not hasattr(self, "_json"):
            self._json = decode_json_bytes(await super().body())
        return self._json


class Utf8JsonRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        if self.body_field is None or self.body_field.field_info.media_type != "application/json":
            return handler

        async def handle(request: Request):
            try:
                return await handler(_Utf8JsonRequest(request.scope, request.receive))
            except HTTPException as exc:
                # FastAPI wraps failures from its body reader in a generic 400.
                if not isinstance(exc.__cause__, InvalidUtf8Json):
                    raise
                return JSONResponse(
                    status_code=400,
                    content={"detail": INVALID_UTF8_JSON_DETAIL, "code": "invalid_input"},
                )

        return handle
