from __future__ import annotations

import os
from pathlib import Path

from fastapi import Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Match

from .api import app
from .config import HOME
from .db import init_db
from .services.gcam_run import recover_interrupted_runs

init_db()
recover_interrupted_runs()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def web_dir() -> Path:
    env = os.environ.get("GCAM_STUDIO_WEB_DIR")
    if env:
        return Path(env)
    return HOME / "frontend" / "dist"


def _is_api_path(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    """Return the API's own 404 body only when routing itself found nothing.

    Business routes that deliberately answer 404 have ``scope["route"]`` set
    and must keep their original payload.
    """
    if (
        exc.status_code == 404
        and _is_api_path(request.url.path)
        and request.scope.get("route") is None
    ):
        return JSONResponse(status_code=404, content={"detail": "接口不存在", "code": "not_found"})
    return await http_exception_handler(request, exc)


class _SpaFallbackRoute(APIRoute):
    """Serve the SPA for page navigations, never for ``/api`` paths.

    Keeping API paths out of this route preserves Starlette's normal routing:
    a known path used with a wrong method still raises the framework 405 with
    its Allow header, and an unknown API path reaches the 404 handler above
    instead of returning an HTML page.
    """

    def matches(self, scope):
        if _is_api_path(scope.get("path", "")):
            return Match.NONE, {}
        return super().matches(scope)


_dist = web_dir()
if (_dist / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=str(_dist / "assets")), name="assets")


async def spa(full_path: str, request: Request):
    index = _dist / "index.html"
    if index.is_file():
        return FileResponse(str(index))
    return HTMLResponse(
        "<h1>GCAM-China Studio API</h1><p>前端尚未构建。请运行 <code>npm run build:web</code>，"
        "或在开发模式下访问 <code>http://127.0.0.1:5173</code>。</p>"
    )


app.router.add_api_route(
    "/{full_path:path}",
    spa,
    methods=["GET"],
    include_in_schema=False,
    name="spa",
    route_class_override=_SpaFallbackRoute,
)
