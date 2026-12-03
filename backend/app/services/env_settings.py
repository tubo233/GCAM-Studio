"""Settings validation, proxy credential masking/forwarding, and tool activation."""
from __future__ import annotations

from contextlib import nullcontext
import copy
import os
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from .. import config as _config
from ..hostnet import is_local_client
from ..json_body import INVALID_UTF8_JSON_DETAIL, InvalidUtf8Json, decode_json_bytes
from . import chat as chat_svc
from . import diagnostics, env_detect, jobs, preflight, runtime_probe
from .data_migrate import DataMigrateError, migrate_data_dir, same_data_dir

_LOCAL_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})
_ALLOWED_FETCH_SITES = frozenset({"same-origin", "same-site", "none"})
_PROTECTED_KEYS = frozenset({
    "gcam_root",
    "java",
    "rscript",
    "data_dir",
    "max_builds",
    "max_runs_kept",
    "download_strategy",
    "download_mirrors",
    "download_custom_urls",
    "download_cache_dir",
    "download_proxy",
})

PUBLIC_SETTINGS_KEYS: tuple[str, ...] = (
    "gcam_root",
    "data_dir",
    "rscript",
    "java",
    "llm_base_url",
    "llm_model",
    "llm_temperature",
    "llm_max_tool_rounds",
    "llm_max_rows",
    "max_builds",
    "max_runs_kept",
    "theme",
    "language",
    "download_strategy",
    "download_mirrors",
    "download_custom_urls",
    "download_cache_dir",
    "download_proxy",
    "download_proxy_has_credentials",
)

LAN_HIDDEN_SETTINGS_KEYS: frozenset[str] = frozenset({
    "download_cache_dir",
    "download_custom_urls",
    "download_proxy",
    "download_proxy_has_credentials",
})


class EnvSettingsError(ValueError):
    """Structured error mapped cleanly to HTTP JSON responses or job failures."""

    def __init__(self, status_code: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status_code = int(status_code)
        self.code = str(code)
        self.detail = str(detail)


def _is_trusted_origin_host(host: str | None) -> bool:
    if not host:
        return False
    low = host.strip().lower()
    if low in _LOCAL_HOSTNAMES:
        return True
    return is_local_client(low)


def check_browser_origin(request: Request) -> None:
    """Verify local browser origin/referer/fetch-site on local write requests."""
    sec_fetch_site = request.headers.get("sec-fetch-site")
    if sec_fetch_site is not None:
        if sec_fetch_site.strip().lower() not in _ALLOWED_FETCH_SITES:
            raise EnvSettingsError(403, "local_only", "此操作只能在运行模型的电脑上进行。")

    req_host = (request.url.hostname or "").strip().lower()
    if req_host and req_host != "testserver" and not _is_trusted_origin_host(req_host):
        raise EnvSettingsError(403, "local_only", "此操作只能在运行模型的电脑上进行。")

    if "origin" in request.headers:
        raw_origin = (request.headers.get("origin") or "").strip()
        if not raw_origin or raw_origin.lower() == "null":
            raise EnvSettingsError(403, "local_only", "此操作只能在运行模型的电脑上进行。")
        try:
            parsed = urlsplit(raw_origin)
        except ValueError as exc:
            raise EnvSettingsError(403, "local_only", "此操作只能在运行模型的电脑上进行。") from exc
        if parsed.scheme.lower() not in ("http", "https") or not _is_trusted_origin_host(parsed.hostname):
            raise EnvSettingsError(403, "local_only", "此操作只能在运行模型的电脑上进行。")
    elif "referer" in request.headers:
        raw_ref = (request.headers.get("referer") or "").strip()
        if not raw_ref:
            raise EnvSettingsError(403, "local_only", "此操作只能在运行模型的电脑上进行。")
        try:
            parsed = urlsplit(raw_ref)
        except ValueError as exc:
            raise EnvSettingsError(403, "local_only", "此操作只能在运行模型的电脑上进行。") from exc
        if parsed.scheme.lower() not in ("http", "https") or not _is_trusted_origin_host(parsed.hostname):
            raise EnvSettingsError(403, "local_only", "此操作只能在运行模型的电脑上进行。")


def require_local_write(request: Request, require_local: Callable[[Request], Any]) -> None:
    try:
        require_local(request)
    except HTTPException as exc:
        if exc.status_code == 403:
            raise EnvSettingsError(403, "local_only", "此操作只能在运行模型的电脑上进行。") from exc
        raise
    check_browser_origin(request)


async def read_json_dict(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        parsed = decode_json_bytes(raw)
    except InvalidUtf8Json as exc:
        raise EnvSettingsError(400, "invalid_input", INVALID_UTF8_JSON_DETAIL) from exc
    except Exception as exc:
        raise EnvSettingsError(400, "invalid_input", "请求参数无效，请检查后重试。") from exc
    if not isinstance(parsed, dict):
        raise EnvSettingsError(400, "invalid_input", "请求参数无效，请检查后重试。")
    return parsed




def proxy_has_credentials(settings: _config.AppSettings | None = None) -> bool:
    s = _config.SETTINGS if settings is None else settings
    if not _config.mask_proxy_url(s.download_proxy):
        return False
    from . import local_secrets

    try:
        return local_secrets.proxy_secret_status()["state"] == "set"
    except Exception:
        return False


def effective_proxy_url(settings: _config.AppSettings | None = None) -> str | None:
    """Resolve the network client's proxy, using DPAPI only for the saved endpoint."""
    from . import local_secrets

    with _config._SETTINGS_LOCK:
        current = _config.SETTINGS
        saved_endpoint = _config.mask_proxy_url(current.download_proxy)
        s = current if settings is None else settings
        masked = _config.mask_proxy_url(getattr(s, "download_proxy", current.download_proxy))
        if not masked:
            return None
        if saved_endpoint and masked != saved_endpoint:
            return masked
        try:
            state = local_secrets.proxy_secret_status()["state"]
            if state == "unset":
                return masked
            if state == "set":
                secret = local_secrets.get_proxy_secret()
                if secret:
                    parsed = urlsplit(masked)
                    return f"{parsed.scheme}://{secret}@{parsed.netloc}"
        except Exception as exc:
            raise EnvSettingsError(503, "secret_store_unavailable", "无法使用本机密钥保护服务。") from exc
        raise EnvSettingsError(503, "secret_store_unavailable", "已保存的代理凭据无法读取，请重新填写。")


def public_settings_dict(
    settings: _config.AppSettings | None = None,
    *,
    include_local_only: bool = True,
) -> dict[str, Any]:
    """Serialize only allowed public settings keys, masking proxy credentials."""
    s = _config.SETTINGS if settings is None else settings
    out: dict[str, Any] = {}
    for key in PUBLIC_SETTINGS_KEYS:
        if not include_local_only and key in LAN_HIDDEN_SETTINGS_KEYS:
            continue
        if key == "download_proxy_has_credentials":
            out[key] = proxy_has_credentials(s)
        elif key == "download_proxy":
            out[key] = _config.mask_proxy_url(s.download_proxy)
        elif key == "download_mirrors":
            out[key] = copy.deepcopy(s.download_mirrors)
        elif key == "download_custom_urls":
            out[key] = copy.deepcopy(s.download_custom_urls)
        else:
            out[key] = getattr(s, key)
    return out


def _clear_runtime_caches(*, clear_preflight: bool = False) -> None:
    diagnostics.clear_cache()
    env_detect.clear_cache()
    if clear_preflight:
        preflight.clear_cache()


def _validate_body_fields(body: dict[str, Any]) -> dict[str, Any]:
    """Validate incoming fields after admission and before taking the settings lock."""
    parsed: dict[str, Any] = {}

    for rkey in ("max_builds", "max_runs_kept"):
        if rkey in body:
            rval = body[rkey]
            if isinstance(rval, bool) or not isinstance(rval, int) or rval < 0:
                raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
            parsed[rkey] = rval

    if "llm_base_url" in body:
        val = body["llm_base_url"]
        if not isinstance(val, str):
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
        cleaned = val.strip()
        if cleaned and not chat_svc.valid_base_url(cleaned):
            raise EnvSettingsError(400, "invalid_input", "AI 智能体地址须为 HTTP 或 HTTPS，不能包含凭据、查询参数或片段。")
        parsed["llm_base_url"] = cleaned

    if "llm_model" in body:
        val = body["llm_model"]
        if not isinstance(val, str):
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
        parsed["llm_model"] = val.strip()

    if "llm_temperature" in body:
        val = body["llm_temperature"]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not (0 <= float(val) <= 2):
            raise EnvSettingsError(400, "invalid_input", "设置字段格式无效。")
        parsed["llm_temperature"] = float(val)

    if "llm_max_tool_rounds" in body:
        val = body["llm_max_tool_rounds"]
        if isinstance(val, bool) or not isinstance(val, int) or not (1 <= val <= 8):
            raise EnvSettingsError(400, "invalid_input", "设置字段格式无效。")
        parsed["llm_max_tool_rounds"] = val

    if "llm_max_rows" in body:
        val = body["llm_max_rows"]
        if isinstance(val, bool) or not isinstance(val, int) or not (20 <= val <= 200):
            raise EnvSettingsError(400, "invalid_input", "设置字段格式无效。")
        parsed["llm_max_rows"] = val

    for skey in ("theme", "language"):
        if skey in body:
            val = body[skey]
            if not isinstance(val, str) or not val.strip():
                raise EnvSettingsError(400, "invalid_input", "设置字段格式无效。")
            parsed[skey] = val.strip()

    if "download_strategy" in body:
        val = body["download_strategy"]
        if not isinstance(val, str) or val.strip().lower() not in _config.DOWNLOAD_STRATEGIES:
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
        parsed["download_strategy"] = val.strip().lower()

    if "download_mirrors" in body:
        val = body["download_mirrors"]
        if not isinstance(val, dict):
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
        try:
            _config.normalize_download_mirrors(val, strict=True)
        except ValueError as exc:
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。") from exc
        parsed["download_mirrors_raw"] = copy.deepcopy(val)

    if "download_custom_urls" in body:
        val = body["download_custom_urls"]
        if not isinstance(val, dict):
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
        try:
            _config.normalize_download_custom_urls(val, strict=True)
        except ValueError as exc:
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。") from exc
        parsed["download_custom_urls_raw"] = copy.deepcopy(val)

    if "download_cache_dir" in body:
        val = body["download_cache_dir"]
        if val is None or val == "":
            parsed["download_cache_dir"] = ""
        elif isinstance(val, str):
            cleaned = _config.strip_tool_path(val)
            if not cleaned or "\x00" in cleaned:
                raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
            p = Path(cleaned)
            if not p.is_absolute() or p.is_file():
                raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
            parsed["download_cache_dir"] = cleaned
        else:
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")

    if "download_proxy" in body:
        val = body["download_proxy"]
        if val is None or val == "":
            parsed["download_proxy_spec"] = ("", None, True)
        elif isinstance(val, str):
            try:
                masked, userinfo = _config.split_proxy_url(val)
            except ValueError as exc:
                raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。") from exc
            parsed["download_proxy_spec"] = (masked, userinfo, False)
        else:
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")

    if "data_dir" in body:
        val = body["data_dir"]
        if not isinstance(val, str):
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
        cleaned = _config.strip_tool_path(val)
        if not cleaned or "\x00" in cleaned or not Path(cleaned).is_absolute():
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
        parsed["data_dir"] = cleaned

    if "gcam_root" in body:
        val = body["gcam_root"]
        if not isinstance(val, str):
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
        cleaned = _config.strip_tool_path(val)
        if not cleaned or "\x00" in cleaned or not Path(cleaned).is_absolute():
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
        parsed["gcam_root"] = cleaned

    if "java" in body:
        val = body["java"]
        if val is None or val == "":
            parsed["java"] = ""
        elif isinstance(val, str):
            cleaned = _config.strip_tool_path(val)
            if not cleaned or "\x00" in cleaned:
                raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
            norm = _config.normalize_java_path(cleaned)
            if not norm or not Path(norm).is_absolute():
                raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
            parsed["java"] = norm
        else:
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")

    if "rscript" in body:
        val = body["rscript"]
        if val is None or val == "":
            parsed["rscript"] = ""
        elif isinstance(val, str):
            cleaned = _config.strip_tool_path(val)
            if not cleaned or "\x00" in cleaned:
                raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
            norm = _config.normalize_rscript_path(cleaned)
            if not norm or not Path(norm).is_absolute():
                raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
            parsed["rscript"] = norm
        else:
            raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")

    return parsed


def _resolve_patch_and_secret_op(
    parsed: dict[str, Any],
    current: _config.AppSettings,
) -> tuple[dict[str, Any], tuple[str, str | None]]:
    patch: dict[str, Any] = {}
    for key in (
        "max_builds",
        "max_runs_kept",
        "llm_base_url",
        "llm_model",
        "llm_temperature",
        "llm_max_tool_rounds",
        "llm_max_rows",
        "theme",
        "language",
        "download_strategy",
        "download_cache_dir",
        "data_dir",
        "gcam_root",
        "java",
        "rscript",
    ):
        if key in parsed:
            patch[key] = parsed[key]

    if "download_mirrors_raw" in parsed:
        patch["download_mirrors"] = _config.normalize_download_mirrors(
            parsed["download_mirrors_raw"],
            base=current.download_mirrors,
            strict=True,
        )

    if "download_custom_urls_raw" in parsed:
        patch["download_custom_urls"] = _config.normalize_download_custom_urls(
            parsed["download_custom_urls_raw"],
            base=current.download_custom_urls,
            strict=True,
        )

    secret_op: tuple[str, str | None] = ("keep", None)
    if "download_proxy_spec" in parsed:
        masked, userinfo, explicit_clear = parsed["download_proxy_spec"]
        patch["download_proxy"] = masked
        if explicit_clear:
            secret_op = ("clear", None)
        elif userinfo is not None:
            secret_op = ("set", userinfo)
        else:
            current_masked = _config.mask_proxy_url(current.download_proxy)
            if masked == current_masked:
                secret_op = ("keep", None)
            else:
                secret_op = ("clear", None)

    return patch, secret_op


def _execute_commit(
    parsed: dict[str, Any],
    *,
    migrate_fn: Callable[[Path, Path], dict[str, str] | None] | None,
) -> dict[str, Any]:
    """Validate target components and publish settings after a successful save."""
    from . import local_secrets

    with _config._SETTINGS_LOCK:
        current = _config.SETTINGS
        patch, secret_op = _resolve_patch_and_secret_op(parsed, current)

        if "gcam_root" in patch:
            gcam_check = _config.validate_gcam_root(patch["gcam_root"])
            if not gcam_check["usable"]:
                raise EnvSettingsError(400, "invalid_component", "目标目录缺少 GCAM 必需文件。")
            patch["gcam_root"] = gcam_check["root"]

        if "java" in patch and patch["java"]:
            j_probe = runtime_probe.probe_java_candidate(patch["java"], selected=True)
            if not j_probe["usable"]:
                raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
            patch["java"] = j_probe["path"]

        if "rscript" in patch and patch["rscript"]:
            gcam_for_r = patch.get("gcam_root", current.gcam_root)
            r_probe = runtime_probe.probe_r_candidate(
                patch["rscript"],
                gcam_root=gcam_for_r,
                check_packages=False,
                selected=True,
            )
            if not r_probe["usable"]:
                raise EnvSettingsError(400, "invalid_input", "路径或下载设置无效。")
            patch["rscript"] = r_probe["path"]

        migration_info: dict[str, str] | None = None
        if "data_dir" in patch and not same_data_dir(current.data_dir, patch["data_dir"]):
            fn = migrate_fn or migrate_data_dir
            try:
                migration_info = fn(Path(current.data_dir), Path(patch["data_dir"]))
            except DataMigrateError as exc:
                raise EnvSettingsError(400, "invalid_input", exc.public_detail) from exc

        updated = current.model_copy(update=patch)
        roots_updated = bool({"gcam_root", "data_dir"}.intersection(patch))
        if roots_updated:
            _config.Paths(updated).ensure()
        _config.save_settings(updated)
        if secret_op[0] != "keep":
            try:
                if secret_op[0] == "set":
                    local_secrets.set_proxy_secret(secret_op[1])
                else:
                    local_secrets.clear_proxy_secret()
            except local_secrets.LocalSecretError as exc:
                # The live endpoint remains unchanged until its secret is saved.
                _config.save_settings(current)
                raise EnvSettingsError(503, "secret_store_unavailable", "无法更新本机代理凭据。") from exc
        for key, value in patch.items():
            setattr(current, key, value)
        if roots_updated:
            _config.PATHS.__init__(current)
        if any(k in patch for k in ("gcam_root", "data_dir", "java", "rscript")):
            _clear_runtime_caches(clear_preflight=any(k in patch for k in ("gcam_root", "data_dir")))

        out = public_settings_dict(current, include_local_only=True)
        out["migration"] = migration_info
        return out


def apply_settings_update(
    body: dict[str, Any],
    *,
    migrate_fn: Callable[[Path, Path], dict[str, str] | None] | None = None,
) -> dict[str, Any]:
    """Validate and apply a partial settings update with scoped mutual exclusion."""
    # Payload keys identify protected write requests before we touch settings or
    # run filesystem/tool validation. The gate both checks and reserves admission.
    gate = nullcontext()
    if _PROTECTED_KEYS.intersection(body):
        gate = jobs.MANAGER.maintenance_gate("settings", "更新设置")
    with gate:
        parsed = _validate_body_fields(body)
        return _execute_commit(parsed, migrate_fn=migrate_fn)


def activate_tool(
    component: str,
    target_dir: str | Path,
    *,
    lease_token: str,
) -> dict[str, Any]:
    """Validate and persist an installed component (java|r|gcam) under a download job lease."""
    if not isinstance(lease_token, str) or not lease_token.strip():
        raise jobs.ManagerBusyError("环境维护租约无效或已过期。")
    comp = str(component or "").strip().lower()
    if comp not in ("java", "r", "gcam"):
        raise EnvSettingsError(400, "invalid_input", "不支持的组件类型。")

    target_text = _config.strip_tool_path(target_dir)
    if not target_text or "\x00" in target_text or not Path(target_text).is_absolute():
        raise EnvSettingsError(400, "invalid_target", "请选择有效的绝对路径。")

    with jobs.MANAGER.maintenance_gate("settings", f"激活 {comp}", lease_token=lease_token):
        with _config._SETTINGS_LOCK:
            current = _config.SETTINGS
            if comp == "gcam":
                gcam_check = _config.validate_gcam_root(target_text)
                if not gcam_check["usable"]:
                    raise EnvSettingsError(400, "invalid_component", "目标目录缺少 GCAM 必需文件。")
                new_root = gcam_check["root"]
                _config.save_settings(current.model_copy(update={"gcam_root": new_root}))
                current.gcam_root = new_root
                _config.PATHS.__init__(current)
                _clear_runtime_caches(clear_preflight=True)
                return {
                    "component": "gcam",
                    "setting": "gcam_root",
                    "path": current.gcam_root,
                    "gcam": gcam_check,
                }

            if comp == "java":
                norm = _config.normalize_java_path(target_text)
                probe = runtime_probe.probe_java_candidate(norm, selected=True)
                if not probe["usable"]:
                    raise EnvSettingsError(400, "invalid_component", f"Java 校验失败：{probe['message']}")
                _config.save_settings(current.model_copy(update={"java": probe["path"]}))
                current.java = probe["path"]
                _clear_runtime_caches()
                return {
                    "component": "java",
                    "setting": "java",
                    "path": current.java,
                    "probe": probe,
                }

            norm = _config.normalize_rscript_path(target_text)
            probe = runtime_probe.probe_r_candidate(
                norm,
                gcam_root=current.gcam_root,
                check_packages=False,
                selected=True,
            )
            if not probe["usable"]:
                raise EnvSettingsError(400, "invalid_component", f"R 校验失败：{probe['message']}")
            _config.save_settings(current.model_copy(update={"rscript": probe["path"]}))
            current.rscript = probe["path"]
            _clear_runtime_caches()
            return {
                "component": "r",
                "setting": "rscript",
                "path": current.rscript,
                "probe": probe,
            }
