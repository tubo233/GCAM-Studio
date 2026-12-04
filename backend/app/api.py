from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from copy import deepcopy
import inspect
import io
import ipaddress
import json
import logging
import shutil
import zipfile
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit
from typing import Any

from fastapi import Body, Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from lxml import etree
from pydantic import ValidationError

from .config import HOME, PATHS, SETTINGS, AppSettings, chat_template_file, env_for_tools, llm_api_key, load_settings, save_settings
from .hostnet import (
    AGENT_CLIENT_LOCAL,
    AGENT_CLIENT_LAN,
    HostPathError,
    classify_agent_client,
    is_local_client,
    is_trusted_server_host,
    list_directory,
    list_drives,
    network_status,
    normalize_client_host,
)
from .json_body import INVALID_UTF8_JSON_DETAIL, InvalidUtf8Json, Utf8JsonRoute, decode_json_bytes
from .db import connect, get_row, list_rows, utcnow
from .services import catalog as catalog_svc
from .services import chat as chat_svc
from .services import agent_assets as agent_svc
from .services import agent_export as export_svc
from .services import agent_previews
from .services import agent_reports
from .services import files as files_svc
from .services import component_detail, input_history, model_lineage, parameter_editor, gcam_run, jobs, preflight, policy_markets, profiles, provincial_integration, queries, r_build, scenario_config
from .services.data_migrate import DataMigrateError, migrate_data_dir, same_data_dir
from .services.processes import JobCancelled
from .services.diagnostics import tool_checks

# 版本号以仓库根目录 package.json 为准（启动器显示的也是它），免得多处各改一次。
# 打包成 exe 后没有 package.json，退回下面的固定值；发版时两处保持一致（有测试核对）。
FALLBACK_VERSION = "0.2.0"


def _studio_version() -> str:
    try:
        data = json.loads((Path(__file__).resolve().parents[2] / "package.json").read_text(encoding="utf-8"))
        version = str(data.get("version") or "").strip()
        return version or FALLBACK_VERSION
    except (OSError, ValueError):
        return FALLBACK_VERSION


@asynccontextmanager
async def _app_lifespan(_app: FastAPI):
    # One-shot, idempotent legacy import.  The service swallows and safely
    # logs its own failures so a missing legacy file or a bad migration record
    # never prevents the server from starting.
    try:
        await asyncio.to_thread(agent_svc.import_legacy_chat_template)
    except Exception:
        logging.getLogger(__name__).warning("Legacy chat template migration failed")
    yield


app = FastAPI(title="GCAM-China Studio API", version=_studio_version(), lifespan=_app_lifespan)
app.router.route_class = Utf8JsonRoute


class CodedHTTPException(Exception):
    def __init__(self, status_code: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail


@app.exception_handler(CodedHTTPException)
async def coded_http_error(request: Request, exc: CodedHTTPException):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail, "code": exc.code})


@app.exception_handler(ValueError)
async def invalid_input(request: Request, exc: ValueError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


# --------------------------------------------------------------------------- helpers
def _ok(data: Any = None, **extra: Any) -> dict[str, Any]:
    out = {"ok": True}
    if data is not None:
        out["data"] = data
    out.update(extra)
    return out


def _require_profile(pid: str) -> dict[str, Any]:
    try:
        return profiles.load_profile(pid)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# --------------------------------------------------------------------------- system
def _client_host(request: Request) -> str:
    return request.client.host if request.client else ""


def _normalized_request_host(value: str | None) -> str:
    text = normalize_client_host(value)
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    text = text.rstrip(".")
    if not text:
        return ""
    try:
        parsed = ipaddress.ip_address(text)
    except ValueError:
        return text
    return str(parsed)


def _trusted_agent_request_host(request: Request, local_ips: set[str] | None = None) -> bool:
    """Only ``localhost`` and addresses really owned by this host are trusted."""
    try:
        if request.url.username is not None or request.url.password is not None:
            return False
        port = request.url.port  # Validate any explicit port before trusting the Host.
        if port is not None and not 1 <= port <= 65535:
            return False
        hostname = request.url.hostname
    except (AttributeError, ValueError):
        return False
    return is_trusted_server_host(hostname, local_ips)


def _origin_matches_request(request: Request) -> bool:
    """Require an optional Origin to be same-scheme/host/effective-port as Host."""
    if "origin" not in request.headers:
        return True
    raw = (request.headers.get("origin") or "").strip()
    if not raw or raw.lower() == "null":
        return False
    try:
        parsed = urlsplit(raw)
        origin_host = _normalized_request_host(parsed.hostname)
        origin_port = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https") or not origin_host:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if origin_port is not None and not 1 <= origin_port <= 65535:
        return False
    request_scheme = request.url.scheme.lower()
    if parsed.scheme.lower() != request_scheme:
        return False
    try:
        request_host = _normalized_request_host(request.url.hostname)
        request_port = request.url.port
    except ValueError:
        return False
    if origin_host != request_host:
        return False
    if request_port is not None and not 1 <= request_port <= 65535:
        return False
    origin_effective = origin_port if origin_port is not None else (443 if parsed.scheme.lower() == "https" else 80)
    request_effective = request_port if request_port is not None else (443 if request_scheme == "https" else 80)
    return origin_effective == request_effective


def _agent_request_state(request: Request) -> tuple[str, bool]:
    """Return (peer class, trusted browser request) without raising."""
    scope = classify_agent_client(_client_host(request))
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    trusted = (
        sec_fetch_site != "cross-site"
        and _trusted_agent_request_host(request)
        and _origin_matches_request(request)
    )
    return scope, trusted


def _can_use_agent(request: Request) -> bool:
    scope, trusted = _agent_request_state(request)
    return trusted and scope in (AGENT_CLIENT_LOCAL, AGENT_CLIENT_LAN)


def _can_configure_agent(request: Request) -> bool:
    scope, trusted = _agent_request_state(request)
    return trusted and scope == AGENT_CLIENT_LOCAL


def _require_agent_access(request: Request) -> None:
    """Allow the local console and explicitly scoped private/link-local peers."""
    scope, trusted = _agent_request_state(request)
    if scope not in (AGENT_CLIENT_LOCAL, AGENT_CLIENT_LAN) or not trusted:
        raise HTTPException(403, "AI 智能体仅向本机及校园/局域网内部客户端开放。请使用运行模型的电脑的局域网地址访问。")


def _require_agent_config(request: Request) -> None:
    """Agent configuration stays on the computer running the Studio service."""
    if not _can_configure_agent(request):
        raise HTTPException(403, "AI 智能体配置只能在运行模型的电脑上修改。局域网同事仅可使用查询与问答功能。")


def _is_local_request(request: Request) -> bool:
    return is_local_client(_client_host(request))


def _require_local(request: Request) -> None:
    if not _is_local_request(request):
        raise HTTPException(403, "JDK、GCAM 等本机路径只能在运行模型的电脑上修改。")


_PARAMETER_HOST_ONLY_DETAIL = "只有运行模型的电脑可以修改模型参数。"


def _require_parameter_write(request: Request) -> None:
    """Parameter edits stay on the host and reject cross-site browser writes."""
    from .services import env_settings

    if not _is_local_request(request):
        raise HTTPException(403, _PARAMETER_HOST_ONLY_DETAIL)
    env_settings.check_browser_origin(request)


@app.get("/api/health")
def health(request: Request) -> dict[str, Any]:
    return _ok({
        **tool_checks(),
        "app": "GCAM-China Studio",
        "version": app.version,
        "home": str(HOME),
        "gcam_root": str(PATHS.root),
        "gcam_root_exists": PATHS.gcam_exe.is_file() and PATHS.baseline_xml.is_dir(),
        "gcam_exe": str(PATHS.gcam_exe),
        "gcam_exe_exists": PATHS.gcam_exe.is_file(),
        "java": SETTINGS.java,
        "java_exists": Path(SETTINGS.java).is_file() if SETTINGS.java else False,
        "rscript": SETTINGS.rscript,
        "rscript_exists": Path(SETTINGS.rscript).is_file() if SETTINGS.rscript else False,
        "model_interface": str(PATHS.model_interface_jar),
        "model_interface_exists": PATHS.model_interface_jar.is_file(),
        "profiles": len(profiles.list_profiles()),
        "can_edit_settings": is_local_client(_client_host(request)),
        "can_use_agent": _can_use_agent(request),
        "can_configure_agent": _can_configure_agent(request),
        "network": network_status(),
    })


@app.get("/api/settings")
def get_settings(request: Request) -> dict[str, Any]:
    from .services import env_settings

    include_local_only = is_local_client(_client_host(request))
    return _ok(env_settings.public_settings_dict(SETTINGS, include_local_only=include_local_only))


def _running_job() -> str | None:
    for job in jobs.MANAGER.jobs.values():
        if job.status in ("queued", "running"):
            return job.title or job.id
    return None


_PROFILE_BUSY_DETAIL = "该 Profile 有任务正在排队或运行，请结束后再修改输入或删除。"
_PARAMETER_BUSY_DETAIL = "当前情景有任务正在排队或运行，请在任务结束后保存参数。"


def _require_idle_profile(pid: str, detail: str = _PROFILE_BUSY_DETAIL) -> None:
    if any(j.status in ("queued", "running") and j.profile_id == pid for j in jobs.MANAGER.jobs.values()):
        raise HTTPException(409, detail)


@app.put("/api/settings")
async def put_settings(request: Request) -> dict[str, Any]:
    from .services import env_settings

    try:
        env_settings.require_local_write(request, _require_local)
        body = await env_settings.read_json_dict(request)
        if any(isinstance(key, str) and key.startswith("llm_") for key in body):
            _require_agent_config(request)
        payload = await asyncio.to_thread(env_settings.apply_settings_update, body, migrate_fn=migrate_data_dir)
        return _ok(payload)
    except env_settings.EnvSettingsError as exc:
        raise CodedHTTPException(exc.status_code, exc.code, exc.detail) from exc
    except (jobs.ManagerBusyError, HTTPException):
        raise
    except Exception as exc:
        logging.getLogger(__name__).error("Failed to update local settings")
        raise CodedHTTPException(500, "internal_error", "操作失败，请查看本机诊断信息。") from exc


from .env_api import register_env_routes as _register_env_routes

_register_env_routes(app, _require_local)


@app.get("/api/fs/drives")
def fs_drives(request: Request) -> dict[str, Any]:
    _require_local(request)
    return _ok(list_drives())


@app.get("/api/fs/list")
def fs_list(request: Request, path: str = Query(...)) -> dict[str, Any]:
    _require_local(request)
    try:
        return _ok(list_directory(path))
    except HostPathError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/stats")
def stats() -> dict[str, Any]:
    cat = catalog_svc.build_catalog()
    profs = profiles.list_profiles()
    runs = gcam_run.list_runs()
    return _ok(
        {
            "catalog": cat.get("stats", {}),
            "modules": cat.get("modules", []),
            "profiles": len(profs),
            "runs": len(runs),
            "recent_runs": runs[:5],
        }
    )


# --------------------------------------------------------------------------- profiles
@app.get("/api/profiles")
def api_list_profiles() -> dict[str, Any]:
    return _ok(profiles.list_profiles())


@app.post("/api/profiles")
def api_create_profile(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "名称不能为空")
    try:
        meta = profiles.create_profile(name, body.get("template") or "configuration_china.xml", body.get("description") or "")
    except FileNotFoundError as exc:
        raise HTTPException(400, f"找不到模型配置模板。请先把 GCAM 模型根目录设对。{exc}") from exc
    return _ok(meta)


@app.get("/api/profiles/{pid}")
def api_get_profile(pid: str) -> dict[str, Any]:
    meta = _require_profile(pid)
    meta["overlay"] = profiles.list_overlay(pid)
    meta["builds"] = [b.get("build_id") for b in _list_builds(pid)]
    meta["runs"] = gcam_run.list_runs(pid)[:20]
    return _ok(meta)


@app.patch("/api/profiles/{pid}")
def api_update_profile(pid: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    meta = _require_profile(pid)
    for key in ("name", "description", "notes", "tags"):
        if key in body:
            meta[key] = body[key]
    profiles.save_profile(meta)
    return _ok(meta)


@app.delete("/api/profiles/{pid}")
def api_delete_profile(pid: str) -> dict[str, Any]:
    _require_profile(pid)
    _require_idle_profile(pid)
    profiles.delete_profile(pid)
    return _ok()


@app.post("/api/profiles/{pid}/clone")
def api_clone_profile(pid: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _require_profile(pid)
    return _ok(profiles.clone_profile(pid, body.get("name") or "副本"))


@app.get("/api/profiles/{pid}/export")
def api_export_profile(pid: str) -> FileResponse:
    meta = _require_profile(pid)
    root = profiles.profile_dir(pid)
    out = PATHS.cache / f"profile-{pid}.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name in ("profile.json", "config.xml"):
            p = root / name
            if p.is_file():
                z.write(p, name)
        ov = root / "overlay"
        if ov.is_dir():
            for p in ov.rglob("*"):
                if p.is_file():
                    z.write(p, p.relative_to(root).as_posix())
    return FileResponse(str(out), filename=f"{meta.get('name', pid)}.zip")


@app.post("/api/profiles/import")
async def api_import_profile(file: UploadFile = File(...)) -> dict[str, Any]:
    import tempfile

    data = await file.read()
    with tempfile.TemporaryDirectory() as td:
        zpath = Path(td) / "profile.zip"
        zpath.write_bytes(data)
        with zipfile.ZipFile(zpath) as z:
            z.extractall(td)
        meta_path = Path(td) / "profile.json"
        if not meta_path.is_file():
            raise HTTPException(400, "不是有效的 Profile 压缩包（缺少 profile.json）")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        name = meta.get("name", "导入的 Profile") + " (导入)"
        cfg = Path(td) / "config.xml"
        new = profiles.create_profile(name, meta.get("base_config", "configuration_china.xml"), meta.get("description", ""),
                                      config_bytes=cfg.read_bytes() if cfg.is_file() else None)
        root = profiles.profile_dir(new["id"])
        ov = Path(td) / "overlay"
        if ov.is_dir():
            shutil.copytree(ov, root / "overlay", dirs_exist_ok=True)
        saved_intent = meta.get(provincial_integration.INTENT_KEY)
        if isinstance(saved_intent, dict):
            new[provincial_integration.INTENT_KEY] = saved_intent
            profiles.save_profile(new)
        return _ok(new)


@app.get("/api/profiles/{pid}/overlay")
def api_overlay(pid: str) -> dict[str, Any]:
    _require_profile(pid)
    return _ok(profiles.list_overlay(pid))


@app.post("/api/profiles/{pid}/snapshot")
def api_snapshot(pid: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    _require_profile(pid)
    return _ok({"path": profiles.snapshot(pid, body.get("label", "manual"))})


@app.get("/api/profiles/{pid}/diff")
def api_profile_diff(pid: str, kind: str = "data", path: str = "") -> dict[str, Any]:
    _require_profile(pid)
    if not path:
        raise HTTPException(400, "path 不能为空")
    return _ok(files_svc.diff(pid, kind, path))


# --------------------------------------------------------------------------- policies / markets
@app.get("/api/profiles/{pid}/policies")
def api_profile_policies(pid: str) -> dict[str, Any]:
    """List policy files usable by this profile and the find-path setting."""
    _require_profile(pid)
    return _ok(policy_markets.list_policies(pid))


@app.get("/api/profiles/{pid}/policies/series")
def api_profile_policy_series(pid: str, id: str = Query("", description="政策文件 id")) -> dict[str, Any]:
    """Return the explicitly declared tax/cap series from one policy file."""
    _require_profile(pid)
    if not id.strip():
        raise HTTPException(400, "政策 id 不能为空")
    try:
        data = policy_markets.policy_series(pid, id)
    except policy_markets.UnknownPolicyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _ok(data)


@app.get("/api/profiles/{pid}/markets")
def api_profile_markets(pid: str) -> dict[str, Any]:
    """Return active carbon/emission markets with declarations and consumers."""
    _require_profile(pid)
    return _ok(policy_markets.list_markets(pid))


# --------------------------------------------------------------------------- catalog
@app.get("/api/model/lineage")
def api_model_lineage(xml: str = "") -> dict[str, Any]:
    """Best-effort source lineage for a generated gcamdata XML file."""
    return _ok(model_lineage.lineage_for_xml(xml))


@app.get("/api/catalog")
def api_catalog(force: bool = False) -> dict[str, Any]:
    return _ok(catalog_svc.build_catalog(force=force))


@app.get("/api/catalog/files")
def api_catalog_files(
    module: str = "",
    search: str = "",
    china_only: bool = False,
    modified: str = "",
) -> dict[str, Any]:
    cat = catalog_svc.build_catalog()
    items = cat["files"]
    if module:
        items = [f for f in items if f["module"] == module]
    if china_only:
        items = [f for f in items if f.get("china_relevant")]
    if search:
        s = search.lower()
        items = [
            f
            for f in items
            if s in f["path"].lower()
            or s in (f.get("title") or "").lower()
            or any(s in str(c).lower() for c in f.get("columns", []))
        ]
    if modified:
        prof = profiles.load_profile(modified)
        ov = {f"{o['kind']}:{o['path']}" for o in profiles.list_overlay(prof["id"])}
        items = [f for f in items if f"data:{f['path']}" in ov]
    return _ok(items)


@app.get("/api/catalog/xml")
def api_catalog_xml(kind: str = "", category: str = "", search: str = "", profile_id: str = "") -> dict[str, Any]:
    cat = catalog_svc.build_catalog()
    items = [x for x in cat["xml"] if x["kind"] != "policy"]
    items.extend(catalog_svc.scan_xml_dir(PATHS.policy_dir, "policy", (x for x in cat["xml"] if x["kind"] == "policy")))
    if profile_id:
        _require_profile(profile_id)
        known = {item["id"] for item in items}
        for overlay in profiles.list_overlay(profile_id):
            file_kind, rel = overlay["kind"], overlay["path"]
            key = f"{file_kind}:{rel}"
            if file_kind in ("xml", "policy", "extra") and rel.lower().endswith(".xml") and key not in known:
                items.append({"id": key, "kind": file_kind, "path": rel, "name": Path(rel).stem,
                              "category": catalog_svc.classify_xml(Path(rel).name, file_kind),
                              "scenario_name": "", "size": overlay["size"]})
    if kind:
        items = [x for x in items if x["kind"] == kind]
    if category:
        items = [x for x in items if x["category"] == category]
    if search:
        s = search.lower()
        items = [x for x in items if s in x["name"].lower() or s in (x.get("scenario_name") or "").lower()]
    return _ok(items)


@app.get("/api/catalog/queries")
def api_catalog_queries() -> dict[str, Any]:
    cat = catalog_svc.build_catalog()
    flat = cat["queries"]
    return _ok({"flat": flat, "tree": catalog_svc.query_tree(flat), "count": len(flat)})


@app.get("/api/model/overview")
def api_model_overview(profile_id: str = "") -> dict[str, Any]:
    """Return the 2.2 model-atlas statistics for the baseline or one profile."""
    pid = ""
    if profile_id.strip():
        pid = _require_profile(profile_id.strip())["id"]
    from .services import model_overview as model_overview_svc

    return _ok(model_overview_svc.build_overview(pid or None))


# --------------------------------------------------------------------------- files
@app.get("/api/files/info")
def api_file_info(profile_id: str, kind: str, path: str) -> dict[str, Any]:
    _require_profile(profile_id)
    return _ok(files_svc.info(profile_id, kind, path))


@app.get("/api/files/page")
def api_file_page(
    profile_id: str,
    kind: str,
    path: str,
    offset: int = 0,
    limit: int = 200,
    search: str = "",
    sort_by: str = "",
    sort_desc: bool = False,
    filters: str = "",
) -> dict[str, Any]:
    _require_profile(profile_id)
    try:
        f = json.loads(filters) if filters else {}
    except Exception:
        f = {}
    return _ok(
        files_svc.page(
            profile_id, kind, path, offset=offset, limit=limit, filters=f, search=search or None,
            sort_by=sort_by or None, sort_desc=sort_desc,
        )
    )


@app.patch("/api/files/cells")
def api_file_cells(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    pid = body["profile_id"]
    _require_profile(pid)
    _require_idle_profile(pid)
    try:
        return _ok(files_svc.edit_cells(pid, body["kind"], body["path"], body.get("edits", [])))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/files/bulk")
def api_file_bulk(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    pid = body["profile_id"]
    _require_profile(pid)
    _require_idle_profile(pid)
    return _ok(
        files_svc.bulk(
            pid,
            body["kind"],
            body["path"],
            body["operation"],
            body["column"],
            value=body.get("value"),
            factor=body.get("factor"),
            filters=body.get("filters"),
            year_start=body.get("year_start"),
            year_end=body.get("year_end"),
        )
    )


@app.post("/api/files/revert")
def api_file_revert(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    pid = body["profile_id"]
    _require_profile(pid)
    _require_idle_profile(pid)
    files_svc.revert(pid, body["kind"], body["path"])
    return _ok()


@app.get("/api/files/export")
def api_file_export(profile_id: str, kind: str, path: str) -> FileResponse:
    _require_profile(profile_id)
    p = files_svc.export_path(profile_id, kind, path)
    if not p.is_file():
        raise HTTPException(404, "文件不存在")
    return FileResponse(str(p), filename=p.name)


@app.post("/api/files/import")
async def api_file_import(
    profile_id: str,
    kind: str,
    path: str,
    file: UploadFile = File(...),
) -> dict[str, Any]:
    _require_profile(profile_id)
    _require_idle_profile(profile_id)
    data = await file.read()
    return _ok(files_svc.import_file(profile_id, kind, path, data))


# --------------------------------------------------------------------------- XML / config
@app.get("/api/xml/content")
def api_xml_content(profile_id: str, kind: str, path: str, run_input: bool = False) -> dict[str, Any]:
    _require_profile(profile_id)
    kind, path = profiles.xml_editor_location(path) or (kind, path)
    p, is_overlay = profiles.resolve_file(profile_id, kind, path)
    source = "Profile 覆盖" if is_overlay else "模型文件"
    if run_input and kind == "xml" and not is_overlay:
        build = r_build.latest_build(profile_id)
        if build and not r_build.build_is_stale(profile_id, build):
            p = profiles.safe_relative(Path(build["xml_dir"]), path)
            source = "模型文件" if build.get("reused_baseline") else "当前 CSV 构建"
        elif r_build.has_data_overlay(profile_id):
            source = "模型文件（当前 CSV 尚未构建）"
    if not p.is_file():
        raise HTTPException(404, "文件不存在")
    text = p.read_text(encoding="utf-8", errors="replace")
    return _ok({"text": text, "is_overlay": is_overlay, "size": p.stat().st_size, "path": str(p), "source": source})


@app.put("/api/xml/content")
def api_xml_save(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    pid = body["profile_id"]
    _require_profile(pid)
    _require_idle_profile(pid)
    try:
        etree.fromstring(body["text"].encode("utf-8"))
    except etree.XMLSyntaxError as exc:
        raise HTTPException(400, f"XML 格式有误，未保存：{exc}") from exc
    path = body.get("path", "")
    kind, path = profiles.xml_editor_location(path) or (body.get("kind", ""), path)
    ov = profiles.overlay_path(pid, kind, path)
    ov.parent.mkdir(parents=True, exist_ok=True)
    scenario_config.write_config(ov, body["text"].encode("utf-8"))
    return _ok({"valid": True, "error": "", "path": str(ov)})


@app.post("/api/xml/validate")
def api_xml_validate(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        etree.fromstring(body["text"].encode("utf-8"))
        return _ok({"valid": True})
    except Exception as exc:
        return _ok({"valid": False, "error": str(exc)})


@app.put("/api/profiles/{pid}/config/import")
async def api_import_config(pid: str, file: UploadFile = File(...)) -> dict[str, Any]:
    _require_profile(pid)
    raw, repairs = scenario_config.imported_config(await file.read())
    raw, rebased = scenario_config.portable_import(raw, PATHS.root)
    _require_idle_profile(pid)
    scenario_config.write_config(profiles.profile_dir(pid) / "config.xml", raw)
    return _ok({"config_repairs": repairs, "rebased_inputs": rebased})


@app.post("/api/profiles/{pid}/config/template-components")
def api_template_components(pid: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _require_profile(pid)
    return _ok(scenario_config.apply_template(PATHS.exe_dir, body["template"], body["components"]))


@app.get("/api/profiles/{pid}/run-inputs")
def api_run_inputs(pid: str) -> dict[str, Any]:
    _require_profile(pid)
    raw = (profiles.profile_dir(pid) / "config.xml").read_bytes()
    info = scenario_config.summary(scenario_config.parse_config(raw))
    report = preflight.check_profile(pid)
    return _ok({
        **info,
        "revision": scenario_config.revision(raw),
        "preflight": report,
        "errors": report.get("error_messages", []),
        "warnings": report.get("warning_messages", []),
    })


@app.get("/api/profiles/{pid}/run-preflight")
def api_run_preflight(pid: str, fast_mode: bool = False) -> dict[str, Any]:
    """Check inputs without creating a run or starting R/GCAM."""
    _require_profile(pid)
    return _ok(preflight.check_profile(pid, fast_mode=fast_mode))


@app.get("/api/profiles/{pid}/provincial-coverage")
def api_get_provincial_coverage(pid: str) -> dict[str, Any]:
    """Return the saved intent plus the current effective coverage report."""
    _require_profile(pid)
    report = preflight.check_profile(pid, include_provincial=True)
    return _ok({
        "intent": provincial_integration.intent_from_meta(profiles.load_profile(pid)),
        "coverage": report.get("provincial_coverage") or {},
        "preflight": report,
    })


@app.put("/api/profiles/{pid}/provincial-coverage")
def api_put_provincial_coverage(pid: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Persist the user's provincial-coverage research assumption per Profile."""
    _require_profile(pid)
    mode = body.get("mode")
    if mode is None or not provincial_integration.valid_mode(mode):
        raise HTTPException(400, "省级覆盖模式无效。请选择自定义/试点或全国统一省级能源CO2碳价。")
    if body.get("start_year") is not None:
        try:
            year = int(body["start_year"])
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, "起始年必须是整数。") from exc
        if not 1975 <= year <= 2100:
            raise HTTPException(400, "起始年必须在 1975–2100 之间。")
    intent = provincial_integration.save_intent(pid, mode=mode, start_year=body.get("start_year"))
    return _ok({"intent": intent, "label": provincial_integration.MODE_LABELS[intent["mode"]]})


@app.post("/api/profiles/{pid}/provincial-coverage/preview")
def api_preview_provincial_coverage(pid: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Assess the draft/current config and preview the additive provincial XML.

    This is an explicit user action: the expensive province-by-province scan is
    not part of every ordinary config refresh.
    """
    _require_profile(pid)
    meta = profiles.load_profile(pid)
    intent = provincial_integration.intent_from_meta(meta)
    mode = body.get("mode") or intent["mode"]
    if not provincial_integration.valid_mode(mode):
        raise HTTPException(400, "省级覆盖模式无效。")
    draft_root, _ = provincial_integration.draft_config_root(pid, body.get("config"))
    resolved, _source, _warnings = preflight.resolve_active_tree(pid, draft=draft_root)
    result = provincial_integration.assess_config(
        resolved,
        mode=mode,
        start_year=body.get("start_year") if body.get("start_year") is not None else intent["start_year"],
    )
    if result.get("applicable") and result.get("missing"):
        name = body.get("scenario_name") or scenario_config.summary(resolved).get("scenario_name") or None
        plan = provincial_integration.generate_plan(result, scenario_name=name)
        result = provincial_integration.compact(result)
        result["preview_xml"] = plan["xml"].decode("utf-8", errors="replace")
        result["preview_filename"] = plan["filename"]
        result["generation_notes"] = plan["notes"]
        result["generation_validation"] = plan.get("validation") or {}
    else:
        result = provincial_integration.compact(result)
    return _ok(result)


@app.post("/api/profiles/{pid}/provincial-coverage/apply")
def api_apply_provincial_coverage(pid: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Atomically add the previewed provincial policy to the current Profile."""
    _require_profile(pid)
    _require_idle_profile(pid)
    meta = profiles.load_profile(pid)
    intent = provincial_integration.intent_from_meta(meta)
    mode = body.get("mode") or intent["mode"]
    if not provincial_integration.valid_mode(mode):
        raise HTTPException(400, "省级覆盖模式无效。")
    start_year = body.get("start_year") if body.get("start_year") is not None else intent["start_year"]
    if body.get("mode") is not None or body.get("start_year") is not None:
        intent = provincial_integration.save_intent(pid, mode=mode, start_year=start_year)
        mode = intent["mode"]
        start_year = intent["start_year"]
    current_raw = (profiles.profile_dir(pid) / "config.xml").read_bytes()
    current_revision = scenario_config.revision(current_raw)
    expected = body.get("revision")
    if expected and expected != current_revision:
        current_root = scenario_config.parse_config(current_raw)
        existing = [
            (node.text or "") for node in current_root.findall("./ScenarioComponents/Value")
            if (node.text or "").strip()
        ]
        if any(_provincial_component_year(value) is not None for value in existing):
            return _ok({
                "applied": False,
                "reason": "already_present",
                "revision": current_revision,
                "experimental": True,
                "economic_validation": False,
                "message": "当前情景已包含省级连接组件，未重复添加。",
            })
        raise HTTPException(409, "主配置在预览后已更新，请重新检查后再应用省级连接。")

    draft_root, _ = provincial_integration.draft_config_root(pid, body.get("config"))
    resolved, _source, _warnings = preflight.resolve_active_tree(pid, draft=draft_root)
    result = provincial_integration.assess_config(resolved, mode=mode, start_year=start_year)
    if not result.get("applicable"):
        return _ok({
            "applied": False,
            "reason": result.get("reason") or "not_applicable",
            "coverage": provincial_integration.compact(result),
            "experimental": True,
            "economic_validation": False,
        })
    plan = provincial_integration.generate_plan(result, scenario_name=scenario_config.summary(resolved).get("scenario_name") or None)
    if not plan["xml"]:
        skipped = list(plan.get("skipped") or [])
        return _ok({
            "applied": False,
            "reason": "generation_conflict" if skipped else "already_covered",
            "message": (
                "没有可安全生成的省级连接：这些地区已有用户自建的 CO2 政策声明、"
                "不同市场连接或现有结构限制，请人工核对后另行处理。"
                if skipped
                else "当前省级覆盖已完整，无需再加入连接。"
            ),
            "skipped": skipped,
            "coverage": provincial_integration.compact(result),
            "notes": plan["notes"],
            "experimental": True,
            "economic_validation": False,
        })
    try:
        applied = provincial_integration.apply_plan(
            pid,
            body.get("config"),
            xml=plan["xml"],
            filename=plan["filename"],
            year=int(result["target_year"]),
            expected_revision=expected or current_revision,
        )
    except scenario_config.ConfigChanged as exc:
        raise HTTPException(409, str(exc)) from exc
    preflight.clear_cache()
    skipped = list(plan.get("skipped") or [])
    response = {
        **applied,
        "coverage": provincial_integration.compact(result),
        "notes": plan["notes"],
        "skipped": skipped,
        "experimental": True,
        "economic_validation": False,
    }
    if applied.get("applied") and skipped:
        response["message"] = (
            f"已加入 {len(plan.get('provinces') or [])} 个省级地区；"
            f"{len(skipped)} 个地区因已有用户自建声明/连接或结构限制被跳过，请人工核对。"
        )
    return _ok(response)


def _provincial_component_year(value: str) -> int | None:
    import re

    name = (value or "").replace("\\", "/").rsplit("/", 1)[-1]
    match = re.fullmatch(r"provincial_co2_links_(\d{4})(?:_\d+)?\.xml", name, re.I)
    return int(match.group(1)) if match else None


@app.get("/api/profiles/{pid}/preflight")
def api_preflight(pid: str) -> dict[str, Any]:
    """Check the profile configuration before a run and report what to fix.

    Findings never block the run on their own; the UI presents them so the
    user can decide whether to proceed.
    """
    _require_profile(pid)
    raw = (profiles.profile_dir(pid) / "config.xml").read_bytes()
    tree = scenario_config.parse_config(raw)
    info = scenario_config.summary(tree)
    try:
        findings = scenario_config.preflight(tree, info, fast_mode=False, editor_profile_id=pid)
    except RuntimeError as exc:
        return _ok({"findings": [{"level": "blocker", "code": "missing_input",
                                   "message": str(exc), "hint": "", "components": [],
                                   "fixes": []}],
                    "inputs": info})
    return _ok({"findings": [f.as_dict() for f in findings], "inputs": info})


@app.get("/api/profiles/{pid}/config")
def api_get_config(pid: str) -> dict[str, Any]:
    _require_profile(pid)
    p = profiles.profile_dir(pid) / "config.xml"
    raw = p.read_bytes()
    root = scenario_config.parse_config(raw)
    out: dict[str, Any] = {"files": [], "components": [], "strings": [], "bools": [], "ints": [], "doubles": []}
    for v in root.findall("./Files/Value"):
        out["files"].append({"name": v.get("name", ""), "value": v.text or "", "write_output": v.get("write-output", ""), "append_scenario_name": v.get("append-scenario-name", "")})
    for v in root.findall("./ScenarioComponents/Value"):
        out["components"].append({"name": v.get("name", ""), "value": v.text or ""})
    for tag, key in (("Strings", "strings"), ("Bools", "bools"), ("Ints", "ints"), ("Doubles", "doubles")):
        for v in root.findall(f"./{tag}/Value"):
            out[key].append({"name": v.get("name", ""), "value": v.text or ""})
    out.update(inputs=scenario_config.summary(root), revision=scenario_config.revision(raw), model_root=str(PATHS.root),
               templates=sorted(p.name for p in PATHS.exe_dir.glob("configuration*.xml")),
               provincial_coverage_intent=provincial_integration.intent_from_meta(profiles.load_profile(pid)))
    return _ok(out)


@app.get("/api/profiles/{pid}/config/components/detail")
def api_config_component_detail(pid: str) -> dict[str, Any]:
    """Ordered component rows, including components disabled in comments."""
    _require_profile(pid)
    return _ok(component_detail.component_details(pid))


def _explicit_component_edit(components: list[Any]) -> bool:
    """True when the client sent the new full-edit protocol.

    The presence of a ``commented`` key (even ``false``) means the client
    knows about disabled rows and the list is authoritative.  Old clients omit
    the key entirely; their requests must keep existing comments untouched.
    """
    return any(
        isinstance(item, dict)
        and "commented" in item
        and item.get("commented") is not None
        for item in components
    )


def _normalise_components(components: Any) -> list[dict[str, Any]]:
    if not isinstance(components, list):
        raise HTTPException(400, "components 必须是由对象组成的列表。")
    rows: list[dict[str, Any]] = []
    for position, item in enumerate(components, 1):
        if not isinstance(item, dict):
            raise HTTPException(400, f"第 {position} 个组件条目无效：应为 JSON 对象。")
        name = item.get("name")
        value = item.get("value")
        if not isinstance(name, str) or not isinstance(value, str) or not value.strip():
            raise HTTPException(400, f"第 {position} 个组件条目无效：name 和 value 必须是非空字符串。")
        commented = item.get("commented", False)
        if isinstance(commented, str):
            lowered = commented.strip().lower()
            if lowered in ("1", "true", "yes", "on"):
                commented = True
            elif lowered in ("", "0", "false", "no", "off"):
                commented = False
            else:
                raise HTTPException(400, f"第 {position} 个组件的 commented 必须是布尔值。")
        elif isinstance(commented, int) and not isinstance(commented, bool):
            commented = bool(commented)
        elif not isinstance(commented, bool):
            raise HTTPException(400, f"第 {position} 个组件的 commented 必须是布尔值。")
        rows.append({"name": name, "value": value, "commented": bool(commented)})
    return rows


def _comment_text(element) -> str:
    """Serialise ``<Value ...>path</Value>`` as comment body ``Value ...>path</Value``."""
    raw = component_detail.disabled_value_markup(element)
    if raw.startswith("<") and raw.endswith(">"):
        return raw[1:-1]
    return raw


def _disabled_comment(name: str, value: str, attrs: dict[str, Any] | None = None) -> etree._Comment:
    element = etree.Element("Value")
    for key, attribute_value in (attrs or {}).items():
        element.set(key, str(attribute_value))
    element.set("name", name)
    element.text = value
    return etree.Comment(_comment_text(element))


def _component_entries(comps) -> tuple[list[dict[str, Any]], list[tuple[Any, int]]]:
    """Split ``ScenarioComponents`` children into components and explanations.

    Explanations keep the number of component entries that preceded them so a
    rewrite can restore them at the same relative position.
    """
    entries: list[dict[str, Any]] = []
    explanations: list[tuple[Any, int]] = []
    for node, entry in component_detail.iter_component_entries(comps):
        if entry is None:
            explanations.append((node, len(entries)))
        else:
            entries.append({"node": node, **entry})
    return entries, explanations


def _take_entry(entries: list[dict[str, Any]], used: set[int],
                row: dict[str, Any]) -> dict[str, Any] | None:
    """Reuse the same named component first, even when its state changed."""
    name, value, commented = row["name"], row["value"], row["commented"]

    def take(predicate) -> dict[str, Any] | None:
        for index, entry in enumerate(entries):
            if index not in used and predicate(entry):
                used.add(index)
                return entry
        return None

    return (
        take(lambda entry: entry["name"] == name and entry["value"] == value and entry["commented"] == commented)
        or take(lambda entry: entry["name"] == name and entry["value"] == value)
        or take(lambda entry: entry["value"] == value and entry["commented"] == commented)
        or take(lambda entry: entry["value"] == value)
        or (take(lambda entry: entry["name"] == name and entry["commented"] == commented)
            if name else None)
    )


def _node_for_row(row: dict[str, Any], entry: dict[str, Any] | None):
    name, value, commented = row["name"], row["value"], row["commented"]
    if not commented:
        if entry is not None and not entry["commented"]:
            node = deepcopy(entry["node"])
        else:
            node = etree.Element("Value")
            for key, attribute_value in ((entry or {}).get("attrs") or {}).items():
                node.set(key, str(attribute_value))
        node.set("name", name)
        node.text = value
        return node

    if entry is not None and entry["commented"] and entry["name"] == name and entry["value"] == value:
        return deepcopy(entry["node"])
    attrs = (entry or {}).get("attrs") or {}
    return _disabled_comment(name, value, attrs)


def _rebuild_component_nodes(comps, rows: list[dict[str, Any]]) -> None:
    """Write an explicit full component list in order, preserving everything else."""
    entries, explanations = _component_entries(comps)
    used: set[int] = set()
    built: list[Any] = []
    anchored: dict[int, list[Any]] = defaultdict(list)
    for comment, anchor in explanations:
        anchored[min(anchor, len(rows))].append(deepcopy(comment))
    for position in range(len(rows) + 1):
        built.extend(anchored.get(position, []))
        if position < len(rows):
            entry = _take_entry(entries, used, rows[position])
            built.append(_node_for_row(rows[position], entry))
    for child in list(comps):
        comps.remove(child)
    comps.text = None
    for node in built:
        node.tail = None
        comps.append(node)



@app.put("/api/profiles/{pid}/config", dependencies=[Depends(_require_local)])
def api_put_config(pid: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _require_profile(pid)
    _require_idle_profile(pid)
    p = profiles.profile_dir(pid) / "config.xml"
    raw = p.read_bytes()
    if body.get("revision") and body["revision"] != scenario_config.revision(raw):
        raise HTTPException(409, "此配置已更新，请重新加载后再保存。")
    root = scenario_config.parse_config(raw)
    file_group = root.find("Files")
    for item in body.get("files", []):
        if file_group is None:
            file_group = etree.SubElement(root, "Files")
        node = next((el for el in file_group.findall("Value") if el.get("name") == item["name"]), None)
        if node is None:
            node = etree.SubElement(file_group, "Value", name=item["name"])
        node.text = item["value"]
        for key, attr in (("write_output", "write-output"), ("append_scenario_name", "append-scenario-name")):
            if key in item:
                if item[key] != "":
                    node.set(attr, str(item[key]))
                else:
                    node.attrib.pop(attr, None)
    comps = root.find("./ScenarioComponents")
    if comps is None and body.get("components"):
        comps = etree.SubElement(root, "ScenarioComponents")
    if comps is not None and "components" in body:
        raw_components = body["components"]
        if not isinstance(raw_components, list):
            raise HTTPException(400, "components 必须是由对象组成的列表。")
        explicit = _explicit_component_edit(raw_components)
        rows = _normalise_components(raw_components)
        if explicit:
            _rebuild_component_nodes(comps, rows)
        else:
            existing = comps.findall("Value")
            by_path = defaultdict(deque)
            for el in existing:
                by_path[el.text or ""].append(el)
            ordered = []
            for item in rows:
                value = item["value"]
                el = deepcopy(by_path[value].popleft()) if by_path[value] else etree.Element("Value")
                el.set("name", item["name"])
                el.text = value
                ordered.append(el)
            for old, new in zip(existing, ordered):
                comps.replace(old, new)
            for old in existing[len(ordered):]:
                comps.remove(old)
            comps.extend(ordered[len(existing):])
    for tag, key in (("Strings", "strings"), ("Bools", "bools"), ("Ints", "ints"), ("Doubles", "doubles")):
        parent = root.find(f"./{tag}")
        if parent is None:
            parent = etree.SubElement(root, tag)
        for item in body.get(key, []):
            for v in parent.findall("Value"):
                if v.get("name") == item.get("name"):
                    v.text = str(item.get("value", ""))
                    break
            else:
                etree.SubElement(parent, "Value", name=item["name"]).text = str(item.get("value", ""))
    saved = etree.tostring(root.getroottree(), encoding="UTF-8", xml_declaration=True, pretty_print=True)
    intent = provincial_integration.intent_from_meta(profiles.load_profile(pid))
    if intent["mode"] == provincial_integration.MODE_NATIONAL:
        guard = preflight.check_profile(
            pid, draft=scenario_config.parse_config(saved), include_provincial=True,
        )
        coverage = guard.get("provincial_coverage") or {}
        if coverage.get("blocking"):
            raise HTTPException(
                409, detail=provincial_integration.blocking_detail(coverage, "保存配置"),
            )
    try:
        scenario_config.write_config(p, saved, expected_revision=scenario_config.revision(raw))
    except scenario_config.ConfigChanged as exc:
        raise HTTPException(409, str(exc)) from exc
    return _ok({"path": str(p), "revision": scenario_config.revision(saved)})


# --------------------------------------------------------------------------- builds / runs
def _list_builds(pid: str) -> list[dict[str, Any]]:
    root = profiles.profile_dir(pid) / "builds"
    out = []
    if root.is_dir():
        for d in sorted(root.iterdir(), key=lambda x: x.name, reverse=True):
            m = d / "manifest.json"
            if m.is_file():
                try:
                    data = json.loads(m.read_text(encoding="utf-8"))
                    data["build_dir"] = str(d)
                    out.append(data)
                except Exception:
                    pass
    return out


@app.get("/api/profiles/{pid}/builds")
def api_builds(pid: str) -> dict[str, Any]:
    _require_profile(pid)
    return _ok(_list_builds(pid))


@app.post("/api/profiles/{pid}/build")
def api_start_build(pid: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    from .storage_api import require_no_maintenance

    require_no_maintenance()
    try:
        _require_profile(pid)
    except Exception:
        require_no_maintenance()
        raise

    def fn(job: jobs.Job) -> Any:
        job.log(f"开始生成 XML：{pid}")
        job.check_cancelled()
        return r_build.run_build(pid, log_fn=job.log, process_cb=job.register_process, force_from_data=True)

    job = jobs.MANAGER.submit("build", f"生成 XML · {pid}", fn, profile_id=pid)
    return _ok(job.to_dict())


@app.post("/api/profiles/{pid}/run")
def api_start_run(pid: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    from .storage_api import require_no_maintenance

    require_no_maintenance()
    try:
        _require_profile(pid)
        for key in ("stop_year", "stop_period", "max_parallelism"):
            if body.get(key) is not None and (isinstance(body[key], bool) or not isinstance(body[key], int)):
                raise HTTPException(400, f"{key} 必须是整数。")
        if body.get("stop_year") is not None and not 1975 <= body["stop_year"] <= 2100:
            raise HTTPException(400, "停止年必须在 1975–2100 之间。")
        stop_on_nonconvergence = body.get("stop_on_nonconvergence", False)
        if not isinstance(stop_on_nonconvergence, bool):
            raise CodedHTTPException(400, "invalid_input", "stop_on_nonconvergence 必须是布尔值。")

        raw = (profiles.profile_dir(pid) / "config.xml").read_bytes()
        if body.get("config_revision") and body["config_revision"] != scenario_config.revision(raw):
            if not body.get("dry_run"):
                raise HTTPException(409, "主配置在预检后已更新，请重新检查后再提交正式运行。")
        build = None
        build_id = body.get("build_id")
        if build_id:
            for candidate in _list_builds(pid):
                if candidate.get("build_id") == build_id:
                    build = candidate
                    break
            if build is None:
                raise HTTPException(400, f"找不到指定的 XML 构建：{build_id}。")

        report = preflight.check_profile(
            pid, build=build, fast_mode=bool(body.get("fast_mode")), rebuild=bool(body.get("rebuild")),
        )
        if not body.get("dry_run") and report.get("blocking"):
            coverage = report.get("provincial_coverage") or {}
            if coverage.get("blocking"):
                raise HTTPException(
                    400, detail=provincial_integration.blocking_detail(coverage, "运行"),
                )
            raise HTTPException(400, preflight.block_message(report))
    except Exception:
        require_no_maintenance()
        raise

    def fn(job: jobs.Job) -> Any:
        job.check_cancelled()
        return gcam_run.run_gcam(
            pid,
            build=build,
            scenario_name=body.get("scenario_name") or None,
            stop_year=body.get("stop_year"),
            stop_period=body.get("stop_period"),
            max_parallelism=body.get("max_parallelism"),
            fast_mode=bool(body.get("fast_mode")),
            log_fn=job.log,
            process_cb=job.register_process,
            dry_run=bool(body.get("dry_run")),
            config_revision=body.get("config_revision"),
            rebuild=bool(body.get("rebuild")),
            stop_on_nonconvergence=stop_on_nonconvergence,
        )

    job = jobs.MANAGER.submit("run", f"运行 GCAM · {pid}", fn, profile_id=pid)
    return _ok(job.to_dict(), preflight=report)


_DIAGNOSTIC_NOTE = (
    "模型各计算期已全部求解完毕，结果数据库可用；但政策目标搜索未达标或未确认，"
    "仅可用于诊断分析，不能作为目标达标结论。"
)


def _run_scope_payload(run: dict[str, Any]) -> dict[str, Any]:
    usable = gcam_run.results_usable(run)
    raw_scope = agent_svc.run_scope(run)
    run_status = str(run.get("status") or "unknown")
    target_status = raw_scope["target_status"]
    allowed_uses = list(raw_scope["allowed_uses"])
    validation_only = bool(run.get("validation_only"))
    diagnostic = False
    if not usable:
        result_scope = "unavailable"
        result_status = "unavailable"
        allowed_uses = []
    elif run_status != "success" or target_status in ("not_achieved", "unconfirmed"):
        diagnostic = True
        result_scope = "diagnostic"
        result_status = "diagnostic"
        if "target_achieved_claim" in allowed_uses:
            allowed_uses.remove("target_achieved_claim")
    elif validation_only:
        diagnostic = True
        result_scope = "validation_only"
        result_status = "diagnostic"
    elif target_status == "achieved":
        result_scope = "target_achieved"
        result_status = "available"
    else:
        result_scope = "scenario_analysis"
        result_status = "available"

    result_note = str(run.get("result_note") or "")
    if usable and diagnostic and not result_note:
        result_note = (
            "本次为快速验证运行，结果仅限计算范围，不用于目标达标结论。"
            if validation_only and run_status == "success"
            else _DIAGNOSTIC_NOTE
        )

    return {
        "target_status": target_status,
        "allowed_uses": allowed_uses,
        "target_status_source": raw_scope.get("target_status_source"),
        "run_status": run_status,
        "results_available": usable,
        "result_scope": result_scope,
        "result_status": result_status,
        "scope": result_scope,
        "diagnostic": diagnostic,
        "result_note": result_note,
    }


def _scope_for_result(row: dict[str, Any], run_cache: dict[str, dict[str, Any] | None] | None = None) -> dict[str, Any]:
    rid = str(row.get("run_id") or "")
    run = None
    if rid:
        if run_cache is not None and rid in run_cache:
            run = run_cache[rid]
        else:
            try:
                run = gcam_run.find_run(rid)
            except FileNotFoundError:
                run = None
            if run_cache is not None:
                run_cache[rid] = run
    if run is not None:
        return _run_scope_payload(run)
    meta = row.get("meta")
    if isinstance(meta, dict) and meta.get("result_scope"):
        return {
            "target_status": meta.get("target_status", "unconfirmed"),
            "allowed_uses": list(meta.get("allowed_uses") or []),
            "target_status_source": meta.get("target_status_source"),
            "run_status": meta.get("run_status", "unknown"),
            "results_available": bool(meta.get("results_available", False)),
            "result_scope": meta.get("result_scope", "unavailable"),
            "result_status": meta.get("result_status", "unavailable"),
            "scope": meta.get("scope", meta.get("result_scope", "unavailable")),
            "diagnostic": bool(meta.get("diagnostic", False)),
            "result_note": str(meta.get("result_note") or ""),
        }
    return {
        "target_status": "unconfirmed",
        "allowed_uses": [],
        "target_status_source": None,
        "run_status": "unknown",
        "results_available": False,
        "result_scope": "unavailable",
        "result_status": "unavailable",
        "scope": "unavailable",
        "diagnostic": False,
        "result_note": "",
    }


def _enrich_results(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    run_cache: dict[str, dict[str, Any] | None] = {}
    return [{**row, **_scope_for_result(row, run_cache)} for row in rows]


@app.get("/api/runs")
def api_runs(profile_id: str = "") -> dict[str, Any]:
    runs = gcam_run.list_runs(profile_id or None)
    for item in runs:
        item.update(_run_scope_payload(item))
    return _ok(runs)


@app.get("/api/runs/{run_id}")
def api_run_detail(run_id: str) -> dict[str, Any]:
    try:
        data = gcam_run.find_run(run_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))
    data.update(_run_scope_payload(data))
    rows = list_rows("SELECT * FROM results WHERE run_id = ? ORDER BY created_at DESC", (run_id,))
    data["results"] = _enrich_results(rows)
    return _ok(data)


@app.get("/api/runs/{run_id}/results")
def api_run_results(run_id: str) -> dict[str, Any]:
    rows = list_rows("SELECT * FROM results WHERE run_id = ? ORDER BY created_at DESC", (run_id,))
    return _ok(_enrich_results(rows))


@app.post("/api/runs/{run_id}/query")
def api_run_query(run_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from .storage_api import require_no_maintenance

    require_no_maintenance()
    try:
        try:
            run = gcam_run.find_run(run_id)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc))
        query_ids = body.get("query_ids") or []
        name = body.get("name") or "查询结果"
        db_path = Path(run["db"]) if run.get("db") else None
        has_db = db_path is not None and db_path.is_dir() and any(db_path.glob("*.basex"))
        if not has_db:
            raise HTTPException(400, "该运行没有有效数据库。")
        # A run may have failed in the policy target search after the model body
        # already solved every period. Those results are sound and queryable; the
        # run is flagged as diagnostic and not meeting the climate target.
        if run.get("status") != "success" and not gcam_run.results_usable(run):
            raise HTTPException(400, "该运行尚未成功完成，或没有有效数据库。")

        scope_info = _run_scope_payload(run)
    except Exception:
        require_no_maintenance()
        raise

    def fn(job: jobs.Job) -> Any:
        job.check_cancelled()
        out_dir = Path(run["run_dir"]) / "results" / f"query-{uuid.uuid4().hex}"
        job.log(f"开始查询 {len(query_ids)} 条，数据库：{db_path}")
        res = queries.run_queries(run_id, db_path, query_ids, out_dir, log_fn=job.log,
                                  process_cb=job.register_process, stop_year=gcam_run.last_calculated_year(run))
        job.check_cancelled()
        result_id = f"{run_id}-{uuid.uuid4().hex[:12]}"
        res["result_id"] = result_id
        res.update(scope_info)
        with connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO results(id,run_id,query_set_id,name,path,rows,created_at,meta) VALUES(?,?,?,?,?,?,?,?)",
                (result_id, run_id, body.get("query_set_id", ""), name, res["csv"], res["rows"], jobs.utcnow(), json.dumps(res, ensure_ascii=False)),
            )
        return res

    job = jobs.MANAGER.submit("query", f"查询导出 · {run_id}", fn, profile_id=run["profile_id"])
    return _ok(job.to_dict())


# --------------------------------------------------------------------------- jobs
from . import env_download_api

env_download_api.register_env_download_routes(app, _require_local)


@app.get("/api/jobs")
def api_jobs(request: Request = None) -> dict[str, Any]:
    return _ok(env_download_api.serialize_job_list(is_local=env_download_api.is_local_request(request)))


@app.get("/api/jobs/{job_id}")
def api_job(job_id: str, include_logs: bool = True, request: Request = None) -> dict[str, Any]:
    job = jobs.MANAGER.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    return _ok(env_download_api.serialize_job(
        job, is_local=env_download_api.is_local_request(request), include_logs=include_logs,
    ))


@app.post("/api/jobs/{job_id}/cancel")
def api_job_cancel(job_id: str, request: Request = None) -> dict[str, Any]:
    return _ok(env_download_api.cancel_job_with_guard(job_id, request, _require_local))


@app.get("/api/jobs/{job_id}/events")
async def api_job_events(job_id: str, request: Request, after: int = -1):
    try:
        last_event_id = int(request.headers.get("last-event-id", "-1"))
    except ValueError:
        last_event_id = -1
    is_local = env_download_api.is_local_request(request)

    async def gen():
        idx = max(after + 1, last_event_id + 1, 0)
        while True:
            if await request.is_disconnected():
                break
            job = jobs.MANAGER.get(job_id)
            if not job:
                yield "event: error\ndata: not found\n\n"
                break
            idx, chunk = job.logs_since(idx)
            snapshot = env_download_api.serialize_job(job, is_local=is_local)
            for line in chunk:
                data = {"line": env_download_api.sanitize_sse_line(line, job=job, is_local=is_local),
                        "status": snapshot["status"], "progress": snapshot["progress"]}
                yield f"id: {idx}\ndata: " + json.dumps(data, ensure_ascii=False) + "\n\n"
                idx += 1
            if snapshot["status"] in ("success", "failed", "cancelled") and idx >= snapshot["log_count"]:
                yield "event: done\ndata: " + json.dumps(snapshot, ensure_ascii=False) + "\n\n"
                break
            await asyncio.sleep(0.4)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# --------------------------------------------------------------------------- results
@app.get("/api/results")
def api_results(run_id: str = "") -> dict[str, Any]:
    if run_id:
        rows = list_rows("SELECT * FROM results WHERE run_id = ? ORDER BY created_at DESC", (run_id,))
    else:
        rows = list_rows("SELECT * FROM results ORDER BY created_at DESC")
    return _ok(_enrich_results(rows))


@app.get("/api/results/{result_id}")
def api_result_detail(result_id: str) -> dict[str, Any]:
    row = get_row("SELECT * FROM results WHERE id = ?", (result_id,))
    if not row:
        raise HTTPException(404, "结果不存在")
    return _ok({**row, **_scope_for_result(row), "file_exists": Path(row["path"]).is_file()})


@app.get("/api/compare/results")
def api_compare_results(ids: str, section: str = "", group_by: str = "total", basis: str = "raw") -> dict[str, Any]:
    if basis not in ("raw", "corrected"):
        raise HTTPException(400, "basis 必须是 raw 或 corrected。")
    result_ids = [x for x in ids.split(",") if x]
    if len(result_ids) < 2:
        raise HTTPException(400, "至少选择两个结果")
    items: list[dict[str, Any]] = []
    for rid in result_ids:
        row = get_row("SELECT * FROM results WHERE id = ?", (rid,))
        if row:
            items.append(row)
    if len(items) < 2:
        raise HTTPException(404, "结果记录不足")
    data = queries.compare_result_files(items, section=section, group_by=group_by, basis=basis)
    run_cache: dict[str, dict[str, Any] | None] = {}
    item_scopes = [
        {"result_id": row["id"], "run_id": row["run_id"], "name": row.get("name", row["id"]), **_scope_for_result(row, run_cache)}
        for row in items
    ]
    any_diagnostic = any(s["diagnostic"] for s in item_scopes)
    all_available = all(s["results_available"] for s in item_scopes)
    all_achieved = all(s["target_status"] == "achieved" for s in item_scopes)
    any_not_achieved = any(s["target_status"] == "not_achieved" for s in item_scopes)
    common_uses = list(item_scopes[0]["allowed_uses"])
    for s in item_scopes[1:]:
        allowed_set = set(s["allowed_uses"])
        common_uses = [u for u in common_uses if u in allowed_set]
    if all_achieved:
        agg_target = "achieved"
    elif any_not_achieved:
        agg_target = "not_achieved"
    elif all(s["target_status"] == "not_applicable" for s in item_scopes):
        agg_target = "not_applicable"
    else:
        agg_target = "unconfirmed"
    if not all_available:
        agg_scope = "unavailable"
        agg_status = "unavailable"
    elif any_diagnostic:
        agg_scope = "diagnostic"
        agg_status = "diagnostic"
    elif all_achieved:
        agg_scope = "target_achieved"
        agg_status = "available"
    else:
        agg_scope = "scenario_analysis"
        agg_status = "available"
    notes = "；".join(dict.fromkeys(s["result_note"] for s in item_scopes if s.get("result_note")))
    data.update({
        "scopes": item_scopes,
        "scope": agg_scope,
        "result_scope": agg_scope,
        "result_status": agg_status,
        "target_status": agg_target,
        "allowed_uses": common_uses,
        "diagnostic": any_diagnostic,
        "results_available": all_available,
        "result_note": notes,
    })
    return _ok(data)


@app.get("/api/results/{result_id}/preview")
def api_result_preview(result_id: str, offset: int = 0, limit: int = 200) -> dict[str, Any]:
    row = get_row("SELECT * FROM results WHERE id = ?", (result_id,))
    if not row or not Path(row["path"]).is_file():
        raise HTTPException(404, "结果不存在")
    preview = queries.result_preview(Path(row["path"]), offset=offset, limit=limit)
    preview.update({"result_id": row["id"], "run_id": row["run_id"], "name": row.get("name", ""), **_scope_for_result(row)})
    return _ok(preview)


@app.get("/api/results/{result_id}/download")
def api_result_download(result_id: str) -> FileResponse:
    row = get_row("SELECT * FROM results WHERE id = ?", (result_id,))
    if not row or not Path(row["path"]).is_file():
        raise HTTPException(404, "结果文件不存在")
    return FileResponse(row["path"], filename=Path(row["path"]).name)


@app.get("/api/results/{result_id}/export.xlsx")
def api_result_export_xlsx(result_id: str) -> FileResponse:
    row = get_row("SELECT * FROM results WHERE id = ?", (result_id,))
    if not row or not Path(row["path"]).is_file():
        raise HTTPException(404, "结果文件不存在")
    from openpyxl import Workbook

    rows = queries.parse_result_csv(Path(row["path"]))
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("results")
    if rows:
        cols = [c for c in rows[0].keys() if c != "__section"]
        ws.append(cols)
        for r in rows:
            ws.append([r.get(c, "") for c in cols])
    out = Path(row["path"]).with_suffix(".xlsx")
    wb.save(out)
    return FileResponse(str(out), filename=out.name)


@app.get("/api/profiles/{pid}/input-changes")
def api_input_changes(pid: str):
    _require_profile(pid)
    return _ok(input_history.comparison(pid))


@app.get("/api/profiles/{pid}/input-changes/detail")
def api_input_change_detail(
    pid: str,
    source: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=250),
):
    _require_profile(pid)
    return _ok(input_history.detail(pid, source, offset, limit))


@app.get("/api/profiles/{pid}/parameter-rows")
def api_parameter_rows(
    pid: str,
    source: str | None = None,
    query: str = "",
    fields: str = "",
    offset: int = Query(0, ge=0),
    limit: int = Query(60, ge=1, le=250),
    region: str | None = None,
    supplysector: str | None = None,
    subsector: str | None = None,
    technology: str | None = None,
    node: str | None = None,
):
    from .services import sector_tree

    if source is None and node is None:
        raise RequestValidationError([
            {"type": "missing", "loc": ("query", "source"),
             "msg": "Field required", "input": None}
        ])
    _require_profile(pid)
    try:
        return _ok(
            parameter_editor.search_rows(
                pid,
                source,
                query,
                fields,
                offset,
                limit,
                region=region,
                supplysector=supplysector,
                subsector=subsector,
                technology=technology,
                node=node,
            )
        )
    except sector_tree.InvalidNode as exc:
        raise CodedHTTPException(400, "invalid_node", str(exc)) from exc
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"该文件需要在 XML 源码中编辑：{exc.msg}") from exc


@app.get("/api/profiles/{pid}/parameter-series")
def api_parameter_series(
    pid: str,
    source: str,
    row_id: str,
):
    from .services import parameter_series

    _require_profile(pid)
    try:
        return _ok(parameter_series.series(pid, source, row_id))
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"该文件需要在 XML 源码中编辑：{exc.msg}") from exc


@app.get("/api/profiles/{pid}/sectors")
def api_sectors(pid: str):
    from .services import sector_tree

    _require_profile(pid)
    return _ok({"nodes": sector_tree.sectors(pid)})


@app.put("/api/profiles/{pid}/parameter-rows", dependencies=[Depends(_require_parameter_write)])
def api_save_parameter_rows(pid: str, body: dict = Body(...)):
    from .storage_api import require_no_maintenance

    require_no_maintenance()
    _require_profile(pid)
    _require_idle_profile(pid, _PARAMETER_BUSY_DETAIL)
    parameter_editor.save_rows(
        pid, body["source"], body.get("updates", []), body.get("clear", False)
    )
    return _ok()


@app.post("/api/profiles/{pid}/input-advice")
def api_input_advice(pid: str, draft: dict = Body(...)):
    _require_profile(pid)
    root = scenario_config.parse_config(
        (profiles.profile_dir(pid) / "config.xml").read_bytes()
    )
    for key, group in [
        ("components", "ScenarioComponents"),
        ("files", "Files"),
        ("bools", "Bools"),
        ("ints", "Ints"),
    ]:
        if key not in draft:
            continue
        parent = root.find(group)
        if parent is None:
            parent = etree.SubElement(root, group)
        for node in parent.findall("Value"):
            parent.remove(node)
        for item in draft[key]:
            etree.SubElement(parent, "Value", name=item["name"]).text = item["value"]
    report = preflight.check_profile(pid, draft=root)
    info = scenario_config.summary(root)
    build = r_build.latest_build(pid)
    xml_dir = Path(build["xml_dir"]) if build else PATHS.baseline_xml
    selected = root.findall("ScenarioComponents/Value") + root.findall(
        "Files/Value[@name='xmlInputFileName']"
    )
    if info["find_path"]:
        selected += root.findall("Files/Value[@name='policy-target-file']")
    overrides = parameter_editor.edits(pid)
    paths, originals = {}, {}
    try:
        for node in selected:
            if node.text:
                key = parameter_editor.file_key(node.text)
                source = Path(gcam_run._resolve_component(node.text, xml_dir, pid))
                originals[key] = node.text
                paths[key] = parameter_editor.effective_file(pid, key, source, overrides)
    except (RuntimeError, ValueError, OSError):
        # The structured report already carries the actionable input error.
        paths, originals = {}, {}
    descriptions = [
        {"source": k, "file": originals[k], "description": v}
        for k, v in parameter_editor.summaries(paths).items()
    ]
    return _ok({
        # Keep the old string list usable by older pages; new callers can use
        # the structured error/warning/report fields below.
        "warnings": report.get("error_messages", []) + report.get("warning_messages", []),
        "errors": report.get("error_messages", []),
        "issues": report.get("issues", []),
        "preflight": report,
        "policies": descriptions,
    })


@app.get("/api/profiles/{pid}/parameter-sources")
def api_parameter_sources(pid: str, fields: str = ""):
    _require_profile(pid)
    return _ok(parameter_editor.list_sources(pid, fields))


@app.get("/api/profiles/{pid}/parameter-source")
def api_parameter_source(pid: str, source: str):
    _require_profile(pid)
    path = parameter_editor.source_for(pid, source)
    if path.suffix.lower() != ".xml":
        raise ValueError("此入口适用于 XML 组件。")
    return _ok(
        {
            "text": path.read_text("utf-8-sig"),
            "source": str(path),
            "path": Path(source).name,
            "kind": "xml",
            "overlay": False,
        }
    )


@app.put("/api/profiles/{pid}/parameter-source", dependencies=[Depends(_require_parameter_write)])
def api_update_parameter_source(pid: str, body: dict = Body(...)):
    from .storage_api import require_no_maintenance

    require_no_maintenance()
    _require_profile(pid)
    _require_idle_profile(pid, _PARAMETER_BUSY_DETAIL)
    key = body["source"]
    parameter_editor.source_for(pid, key)
    raw = body["text"].encode("utf-8")
    try:
        etree.fromstring(
            raw,
            etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True),
        )
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"XML 第 {exc.lineno} 行格式有误：{exc.msg}") from exc
    path = parameter_editor.raw_overlay(pid, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    scenario_config.write_config(path, raw)
    return _ok()


# --------------------------------------------------------------------------- data chat
_CHAT_HOSTS = {"127.0.0.1", "localhost", "::1"}
_MAX_CHAT_UPLOAD = 8 * 1024 * 1024


def _require_chat_console(request: Request) -> None:
    if not is_local_client(_client_host(request)) or request.url.hostname not in _CHAT_HOSTS:
        raise HTTPException(403, "AI 智能体仅在模型主机的本地网页开放。")
    origin = request.headers.get("origin")
    if origin:
        try:
            parsed_origin = urlsplit(origin)
            local_origin = parsed_origin.scheme in {"http", "https"} and parsed_origin.hostname in _CHAT_HOSTS
        except ValueError:
            local_origin = False
        if not local_origin or request.headers.get("sec-fetch-site") == "cross-site":
            raise HTTPException(403, "请从本机 Studio 页面使用 AI 智能体。")


from .agent_sessions_api import register_agent_session_routes as _register_agent_session_routes

_register_agent_session_routes(app, _require_agent_access)


from .services import local_secrets as _local_secrets
from .services.diagnostic_export import register_routes as _register_secret_diagnostic_routes


@app.get("/api/chat/status")
def chat_status(request: Request) -> dict[str, Any]:
    _require_agent_access(request)
    key_info = _local_secrets.llm_key_status()
    payload: dict[str, Any] = {
        "configured": chat_svc.configured(),
        "model": SETTINGS.llm_model,
        "api_key_configured": key_info["state"] == "set",
    }
    # Local configuration screens keep the detailed key state; shared LAN
    # clients only receive the non-secret fields needed to use the agent.
    if _can_configure_agent(request):
        payload["key"] = key_info
    return _ok(payload)


_register_secret_diagnostic_routes(
    app,
    require_local=_require_local,
    require_chat_console=_require_agent_config,
)


@app.post("/api/chat/models")
async def chat_models(request: Request) -> dict[str, Any]:
    _require_agent_access(request)
    raw = await request.body()
    if raw.strip():
        try:
            body = decode_json_bytes(raw)
        except InvalidUtf8Json:
            raise CodedHTTPException(400, "invalid_input", INVALID_UTF8_JSON_DETAIL) from None
        except (ValueError, UnicodeDecodeError):
            raise CodedHTTPException(400, "invalid_input", "请求参数无效，请检查后重试。") from None
        if not isinstance(body, dict) or body:
            raise CodedHTTPException(400, "invalid_input", "请求参数无效，请检查后重试。")
    try:
        return _ok(await chat_svc.list_models())
    except chat_svc.ModelListError as exc:
        raise CodedHTTPException(exc.status_code, exc.code, exc.detail) from None
    except Exception:
        raise CodedHTTPException(500, "internal_error", "操作失败，请查看本机诊断信息。") from None


@app.post("/api/chat/test")
async def chat_test(request: Request) -> dict[str, Any]:
    _require_agent_config(request)
    return _ok(await chat_svc.test_connection())


@app.post("/api/chat")
async def chat_answer(request: Request, body: dict[str, Any] = Body(...)) -> StreamingResponse:
    _require_agent_access(request)
    question = body.get("question")
    if not isinstance(question, str) or not question.strip() or len(question) > 12000:
        raise HTTPException(400, "请输入 1 至 12000 个字符的问题。")
    if not chat_svc.configured():
        raise HTTPException(400, "请先配置 AI 智能体的服务地址、模型和 API Key。")
    history = body.get("history")
    history = [item for item in history[-12:] if isinstance(item, dict)] if isinstance(history, list) else []
    pid = body.get("profile_id") or ""
    if not isinstance(pid, str):
        raise HTTPException(400, "情景 ID 无效。")
    if pid:
        pid = _require_profile(pid)["id"]

    raw_basis = body.get("basis")
    if "basis" not in body or raw_basis is None:
        basis = "raw"
    elif isinstance(raw_basis, str) and raw_basis.strip() in ("raw", "corrected"):
        basis = raw_basis.strip()
    else:
        raise HTTPException(400, "数据口径无效，请选择 raw 或 corrected。")

    raw_require_target = body.get("require_target")
    if "require_target" not in body or raw_require_target is None:
        require_target = False
    elif isinstance(raw_require_target, bool):
        require_target = raw_require_target
    else:
        raise HTTPException(400, "require_target 必须是布尔值。")

    raw_template_id = body.get("template_id")
    if "template_id" not in body or raw_template_id is None:
        template_id = ""
    elif isinstance(raw_template_id, str):
        template_id = raw_template_id.strip()
    else:
        raise HTTPException(400, "报告模板 ID 无效。")
    if template_id and agent_svc.load_template(template_id) is None:
        raise HTTPException(400, "所选报告模板不存在。")

    sig = inspect.signature(chat_svc.stream_answer)
    params = sig.parameters
    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    stream_kwargs: dict[str, Any] = {}
    if has_varkw or "basis" in params:
        stream_kwargs["basis"] = basis
    if has_varkw or "require_target" in params:
        stream_kwargs["require_target"] = require_target
    if has_varkw or "template_id" in params:
        stream_kwargs["template_id"] = template_id
    usage_tracker = chat_svc.UsageTracker()
    if has_varkw or "usage_tracker" in params:
        stream_kwargs["usage_tracker"] = usage_tracker

    def frame(event, payload):
        return f"event: {event}\ndata: " + json.dumps(chat_svc.json_safe(payload), ensure_ascii=False, allow_nan=False) + "\n\n"

    async def _generate_events():
        try:
            async for event, payload in chat_svc.stream_answer(question, history, pid, **stream_kwargs):
                if event == "done":
                    done_data = payload if isinstance(payload, dict) else {}
                    report_id = done_data.get("report_id")
                    if report_id:
                        report = agent_reports.load_report(str(report_id))
                        if (
                            report.get("basis") != basis
                            or (require_target and not report.get("require_target"))
                            or report.get("template_id") != template_id
                        ):
                            raise ValueError("报告参数与请求不一致。")
                        done_payload = {
                            **done_data,
                            "report_id": report["report_id"],
                            "report_url": done_data.get("report_url") or report["report_url"],
                            "answer": done_data["answer"] if "answer" in done_data else report["answer"],
                            "answer_source": done_data.get("answer_source") or report["answer_source"],
                            "artifacts": done_data["artifacts"] if "artifacts" in done_data else report["artifacts"],
                            "evidence": done_data["evidence"] if "evidence" in done_data else report["evidence"],
                            "tools": done_data["tools"] if "tools" in done_data else report["tools"],
                            "basis": report["basis"],
                            "require_target": report["require_target"],
                            "template_id": report["template_id"],
                            "template": report.get("template"),
                        }
                    else:
                        report = agent_reports.create_report(
                            question=question,
                            draft=str(done_data.get("answer") or ""),
                            evidence=done_data.get("evidence") or (),
                            trace=done_data.get("tools") or (),
                            template_id=template_id,
                            basis=basis,
                            require_target=require_target,
                        )
                        if report["artifacts"]:
                            yield frame("artifacts", {"items": report["artifacts"]})
                        done_payload = {
                            **done_data,
                            "report_id": report["report_id"],
                            "report_url": report["report_url"],
                            "answer": report["answer"],
                            "answer_source": report["answer_source"],
                            "artifacts": report["artifacts"],
                            "evidence": report["evidence"],
                            "tools": report["tools"],
                            "basis": report["basis"],
                            "require_target": report["require_target"],
                            "template_id": report["template_id"],
                            "template": report.get("template"),
                        }
                    yield frame("done", done_payload)
                else:
                    yield frame(event, payload)
        except (ValueError, FileNotFoundError) as exc:
            yield frame("error", {"message": str(exc)})
        except Exception:
            logging.getLogger(__name__).error("GCAM chat stream failed")
            yield frame("error", {"message": "AI 智能体异常中断，请重试。"})

    async def generate():
        try:
            async for item in _generate_events():
                yield item
        finally:
            if usage_tracker.started:
                try:
                    chat_svc.log_usage(_client_host(request), usage_tracker.snapshot())
                except Exception:
                    logging.getLogger(__name__).warning("Could not record chat usage")

    return StreamingResponse(generate(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/chat/template", deprecated=True)
def chat_template(request: Request) -> dict[str, Any]:
    _require_agent_access(request)
    path = chat_template_file()
    return _ok({"exists": path.is_file(), "name": path.name,
                "content": chat_svc.load_template()[:chat_svc.MAX_TEMPLATE_CHARS],
                "size": path.stat().st_size if path.is_file() else 0})


def _template_text(raw: bytes, suffix: str) -> str:
    if suffix in {".md", ".txt"}:
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return raw.decode("gb18030")
    from docx import Document

    # Limit the expanded Office package as well as the uploaded bytes.
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > 1000 or sum(entry.file_size for entry in entries) > 32 * 1024 * 1024:
            raise ValueError("范例文档展开后过大。")
    document = Document(io.BytesIO(raw))
    parts = [paragraph.text for paragraph in document.paragraphs]
    parts.extend("\t".join(cell.text for cell in row.cells) for table in document.tables for row in table.rows)
    return "\n".join(parts)


@app.post("/api/chat/template", deprecated=True)
async def chat_template_upload(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    _require_agent_config(request)
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in {".md", ".txt", ".docx"}:
        raise HTTPException(400, "请上传 .md、.txt 或 .docx 范例。")
    raw = await file.read(_MAX_CHAT_UPLOAD + 1)
    if len(raw) > _MAX_CHAT_UPLOAD:
        raise HTTPException(400, "范例文档不能超过 8 MB。")
    try:
        text = (await asyncio.to_thread(_template_text, raw, suffix)).strip()
    except Exception as exc:
        raise HTTPException(400, "无法解析范例文档。") from exc
    if not text:
        raise HTTPException(400, "范例文档内容为空。")
    text = text[:chat_svc.MAX_TEMPLATE_CHARS]
    path = chat_template_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return _ok({"name": path.name, "chars": len(text), "size": path.stat().st_size})


@app.delete("/api/chat/template", deprecated=True)
def chat_template_delete(request: Request) -> dict[str, Any]:
    _require_agent_config(request)
    chat_template_file().unlink(missing_ok=True)
    return _ok({"deleted": True})


# --------------------------------------------------------------------------- agent assets
# The correction library and the template library only ever feed the AI agent.
# They are read-only with respect to the model: no endpoint here writes to the
# model directory, to a profile overlay or to an exported result CSV.
_MAX_AGENT_UPLOAD = 20 * 1024 * 1024


def _agent_upload_name(file: UploadFile) -> str:
    name = Path(file.filename or "").name
    suffix = Path(name).suffix.lower()
    if suffix not in agent_svc.SUPPORTED_SUFFIXES:
        raise HTTPException(400, f"暂不支持的文件格式：{suffix or name}。请上传 Excel、Word、CSV、PDF 或文本文件。")
    return name


@app.get("/api/agent/corrections")
def agent_corrections_list(request: Request) -> dict[str, Any]:
    _require_agent_access(request)
    return _ok({"items": agent_svc.list_corrections()})


@app.post("/api/agent/corrections")
async def agent_corrections_upload(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    _require_agent_config(request)
    name = _agent_upload_name(file)
    raw = await file.read(_MAX_AGENT_UPLOAD + 1)
    if len(raw) > _MAX_AGENT_UPLOAD:
        raise HTTPException(400, "文件不能超过 20 MB。")
    if not raw:
        raise HTTPException(400, "文件内容为空。")
    try:
        payload = await asyncio.to_thread(agent_svc.add_correction, Path(name).stem, name, raw)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        logging.getLogger(__name__).exception("Could not parse the correction file")
        raise HTTPException(400, "解析校正文件失败，请确认表格含指标、年份、数值三列。") from exc
    return _ok({"id": payload["id"], "name": payload["name"], "rows": len(payload["rows"]),
                "notes": payload.get("notes", [])})


@app.post("/api/agent/corrections/{corr_id}/toggle")
def agent_corrections_toggle(request: Request, corr_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _require_agent_config(request)
    enabled = bool(body.get("enabled", True))
    try:
        item = agent_svc.toggle_correction(corr_id, enabled)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return _ok(item)


@app.delete("/api/agent/corrections/{corr_id}")
def agent_corrections_delete(request: Request, corr_id: str) -> dict[str, Any]:
    _require_agent_config(request)
    agent_svc.delete_correction(corr_id)
    return _ok({"deleted": True, "id": corr_id})


@app.get("/api/agent/templates")
def agent_templates_list(request: Request) -> dict[str, Any]:
    _require_agent_access(request)
    return _ok({"items": agent_svc.list_templates()})


@app.post("/api/agent/templates")
async def agent_templates_upload(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    _require_agent_config(request)
    name = _agent_upload_name(file)
    raw = await file.read(_MAX_AGENT_UPLOAD + 1)
    if len(raw) > _MAX_AGENT_UPLOAD:
        raise HTTPException(400, "文件不能超过 20 MB。")
    if not raw:
        raise HTTPException(400, "文件内容为空。")
    try:
        payload = await asyncio.to_thread(agent_svc.add_template, Path(name).stem, name, raw)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        logging.getLogger(__name__).exception("Could not parse the template file")
        raise HTTPException(400, "解析模板文件失败。") from exc
    return _ok({"id": payload["id"], "name": payload["name"], "modes": payload.get("modes", []),
                "sections": payload.get("sections", [])[:12]})


@app.delete("/api/agent/templates/{tpl_id}")
def agent_templates_delete(request: Request, tpl_id: str) -> dict[str, Any]:
    _require_agent_config(request)
    agent_svc.delete_template(tpl_id)
    return _ok({"deleted": True, "id": tpl_id})


@app.get("/api/agent/corrections/log")
def agent_corrections_log(request: Request, limit: int = Query(200, ge=1, le=2000)) -> dict[str, Any]:
    """Return the audit trail of the corrections that were applied."""
    # The audit trail can include model values from local conversations, so it
    # stays on the computer that runs the Studio service.
    _require_agent_config(request)
    path = agent_svc.agent_root() / "logs" / "corrections.log"
    if not path.is_file():
        return _ok({"exists": False, "text": ""})
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return _ok({"exists": False, "text": ""})
    lines = text.splitlines()
    return _ok({"exists": True, "text": "\n".join(lines[-limit:])})


@app.get("/api/agent/corrections/{corr_id}")
def agent_correction_detail(request: Request, corr_id: str) -> dict[str, Any]:
    _require_agent_access(request)
    payload = agent_svc.load_correction(corr_id)
    if payload is None:
        raise CodedHTTPException(404, "correction_not_found", "校正集不存在。")
    raw_rows = payload.get("rows")
    source = str(payload.get("source_file") or "")
    rows = []
    metrics: set[str] = set()
    regions: set[str] = set()
    years: set[int] = set()
    for raw in raw_rows if isinstance(raw_rows, list) else []:
        if not isinstance(raw, dict):
            continue
        metric = str(raw.get("metric") or "").strip()
        region = str(raw.get("region") or "").strip()
        year = agent_svc._to_year(raw.get("year"))
        if metric:
            metrics.add(agent_svc._norm_metric(metric))
        if region:
            regions.add(agent_svc._norm_metric(region))
        if year is not None:
            years.add(year)
        rows.append({
            "metric": metric,
            "region": region,
            "year": year if year is not None else raw.get("year"),
            "value": agent_svc._finite_number(raw.get("value")),
            "unit": agent_svc._norm_unit(raw.get("unit")),
            "source": source,
        })
    return _ok({
        "id": str(payload.get("id") or corr_id),
        "name": str(payload.get("name") or ""),
        "rows": rows,
        "coverage": {
            "metrics": len(metrics),
            "regions": len(regions),
            "years": sorted(years),
        },
    })


@app.get("/api/agent/corrections/{corr_id}/preview")
def agent_correction_preview(
    request: Request,
    corr_id: str,
    run_id: str = Query(...),
) -> dict[str, Any]:
    """Compare corrections with already-archived results; strictly read-only."""
    _require_agent_access(request)
    if not run_id.strip():
        raise CodedHTTPException(400, "invalid_input", "run_id 不能为空。")
    try:
        return _ok(agent_previews.preview_correction(corr_id, run_id.strip()))
    except agent_previews.PreviewError as exc:
        status = 404 if exc.code in {"correction_not_found", "run_not_found"} else 400
        raise CodedHTTPException(status, exc.code, exc.detail) from exc


@app.get("/api/agent/templates/{tpl_id}")
def agent_template_detail(request: Request, tpl_id: str) -> dict[str, Any]:
    _require_agent_access(request)
    payload = agent_svc.load_template(tpl_id)
    if payload is None:
        raise CodedHTTPException(404, "template_not_found", "模板不存在。")
    text = _template_preview_text(payload)
    schema = payload.get("table_schema")
    columns = schema.get("columns") if isinstance(schema, dict) else []
    sections = payload.get("sections")
    return _ok({
        "id": str(payload.get("id") or tpl_id),
        "name": str(payload.get("name") or ""),
        "sections": [str(item) for item in sections] if isinstance(sections, list) else [],
        "columns": [str(item) for item in columns] if isinstance(columns, list) else [],
        "text": text[:4000],
        "chars": len(text),
    })


def _template_preview_text(payload: dict[str, Any]) -> str:
    """Build preview text from the parsed payload without re-reading uploads."""
    text = str(payload.get("text_excerpt") or "")
    if text:
        return text
    parts: list[str] = []
    sections = payload.get("sections")
    if isinstance(sections, list):
        parts.extend(str(item) for item in sections if str(item))
    schema = payload.get("table_schema")
    if isinstance(schema, dict):
        columns = schema.get("columns")
        if isinstance(columns, list) and columns:
            parts.append("\t".join(str(item) for item in columns))
        sample_rows = schema.get("sample_rows")
        if isinstance(sample_rows, list):
            for row in sample_rows:
                if isinstance(row, list):
                    parts.append("\t".join(str(item) for item in row))
    style = str(payload.get("style_notes") or "")
    if style:
        parts.append(style)
    return "\n".join(parts)


@app.get("/api/agent/reports")
def agent_reports_list(request: Request, limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
    _require_agent_access(request)
    try:
        return _ok({"items": agent_reports.list_reports(limit=limit)})
    except Exception:
        logging.getLogger(__name__).error("Failed to list agent reports")
        raise HTTPException(500, "操作失败，请查看本机诊断信息。")


@app.get("/api/agent/reports/{report_id}")
def agent_report_get(request: Request, report_id: str) -> dict[str, Any]:
    _require_agent_access(request)
    try:
        report = agent_reports.load_report(report_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _ok(report)


@app.get("/api/agent/reports/{report_id}/evidence/{evidence_id}")
def agent_report_evidence_get(request: Request, report_id: str, evidence_id: str) -> dict[str, Any]:
    _require_agent_access(request)
    try:
        record = agent_reports.load_evidence(report_id, evidence_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _ok(record)


@app.post("/api/agent/export")
def agent_export(request: Request, body: Any = Body(...)) -> Response:
    _require_agent_access(request)
    if not isinstance(body, dict):
        raise HTTPException(400, "导出请求格式无效。")
    extra_keys = set(body) - {"report_id", "format", "template_id"}
    if extra_keys:
        raise HTTPException(400, "导出请求仅允许 report_id、format 和 template_id，禁止传入伪造内容。")
    report_id = body.get("report_id")
    fmt = body.get("format")
    if not isinstance(report_id, str) or not report_id.strip():
        raise HTTPException(400, "缺少有效的 report_id。")
    if not isinstance(fmt, str) or not fmt.strip():
        raise HTTPException(400, "缺少有效的导出格式。")
    if "template_id" in body and body["template_id"] is not None and not isinstance(body["template_id"], str):
        raise HTTPException(400, "模板 ID 无效。")
    template_id = body.get("template_id") if body.get("template_id") is not None else ""
    try:
        content, filename, media_type = export_svc.export_report(report_id.strip(), fmt, template_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    extension = Path(filename).suffix.lstrip(".") or "bin"
    unicode_name = f"GCAM-智能体报告-{report_id.strip()}.{extension}"
    disposition = (
        f'attachment; filename="{filename}"; '
        f"filename*=UTF-8''{quote(unicode_name, safe='')}"
    )
    # Generate the download in memory: shared LAN clients must not create files
    # or an exports directory on the model host.
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": disposition, "Cache-Control": "no-store"},
    )


from .storage_api import register_storage_routes

register_storage_routes(app, _require_local)
