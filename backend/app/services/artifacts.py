"""Pinned runtime/model artifact catalog, official hashes, and source policy normalization."""
from __future__ import annotations

import os
import re
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Mapping

from .. import config as _config
from . import download_trust
from .download_trust import DownloadError, UnknownArtifactError, validate_https_url, validate_proxy_url

COMPONENTS = ("java", "r", "gcam")
VALID_STRATEGIES = ("auto", "official", "mirror")

# Mirror policy from contract-v1.1.md (verified 2026-12-02 via 127.0.0.1:1080):
# - TUNA/USTC built-in mirrors are ONLY for R (TUNA JDK directory hosts Temurin, not Microsoft JDK).
# - Microsoft JDK 21 accepts fixed Microsoft official ZIP + byte-identical custom HTTPS mirror only.
# - GCAM-China v8 accepts fixed GitHub release asset + byte-identical custom HTTPS mirror only.
# - Zenodo 19471594 only hosts a source-code archive and is NEVER a fallback/mirror.
BUILTIN_MIRRORS_BY_COMPONENT: dict[str, tuple[str, ...]] = {
    "java": (),
    "r": ("tuna", "ustc"),
    "gcam": (),
}

SOURCE_LABELS: dict[str, str] = {
    "official": "官方源",
    "tuna": "清华 TUNA",
    "ustc": "中科大 USTC",
    "custom": "自定义镜像",
}

DEFAULT_DOWNLOAD_MIRRORS: dict[str, list[str]] = {
    "java": [],
    "r": ["tuna", "ustc"],
    "gcam": [],
}

DEFAULT_DOWNLOAD_CUSTOM_URLS: dict[str, str | None] = {
    "java": None,
    "r": None,
    "gcam": None,
}

# Verified provenance notes (2026-12-02):
# 1) java-ms-21.0.13.0.2-win-x64:
#    - Microsoft sha256sum.txt:
#      https://aka.ms/download-jdk/microsoft-jdk-21.0.13.0.2-windows-x64.zip.sha256sum.txt
#      -> c5706a9cf482ef1a0622a86eea5b13d557b07f04554572af061e2d02b58c0f99
# 2) r-4.4.0-win-x64:
#    - CRAN old/4.4.0 MD5: fa77aac9b7ca57f353a6505187741e91
#    - WinGet RProject.R.installer.yaml (4.4.0) SHA-256:
#      3de8dc70e0e1019422ba29e046b95e6a3501e0fe1a20150367f94547086ff5d2
#    - Verified 85,720,856 bytes & both digests against TUNA and USTC mirrors on 2026-12-02.
#    - Authenticode signer confirmed on 2026-12-02:
#      Valid, CN=Martyn Plummer, O=Martyn Plummer, S=West Midlands, C=GB
# 3) gcam-china-v8-win-x64:
#    - GitHub release tag gcam-china-v8 (expanded_assets/gcam-china-v8):
#      SHA-256 972a4b195d872664ea42151f985dfaa79f5790111a7c0ffe30943f3fb23ea774
_ARTIFACT_ORDER: tuple[str, ...] = (
    "java-ms-21.0.13.0.2-win-x64",
    "r-4.4.0-win-x64",
    "gcam-china-v8-win-x64",
)

_ARTIFACT_SPECS: dict[str, dict[str, Any]] = {
    "java-ms-21.0.13.0.2-win-x64": {
        "id": "java-ms-21.0.13.0.2-win-x64",
        "artifact_id": "java-ms-21.0.13.0.2-win-x64",
        "component": "java",
        "version": "21.0.13.0.2",
        "vendor": "Microsoft",
        "filename": "microsoft-jdk-21.0.13.0.2-windows-x64.zip",
        "package_type": "zip",
        "official_url": "https://aka.ms/download-jdk/microsoft-jdk-21.0.13.0.2-windows-x64.zip",
        "sha256_source_url": "https://aka.ms/download-jdk/microsoft-jdk-21.0.13.0.2-windows-x64.zip.sha256sum.txt",
        "mirrors": {},
        "sha256": "c5706a9cf482ef1a0622a86eea5b13d557b07f04554572af061e2d02b58c0f99",
        "md5": None,
        "archive_bytes": None,
        "archive_bytes_estimate": 205_000_000,
        "unpacked_bytes_estimate": 420_000_000,
        "requires_authenticode": False,
        "expected_signer_subject": None,
        "expected_signer_rdns": None,
        "supports_custom_mirror": True,
        "collapse_top_level_dir": True,
    },
    "r-4.4.0-win-x64": {
        "id": "r-4.4.0-win-x64",
        "artifact_id": "r-4.4.0-win-x64",
        "component": "r",
        "version": "4.4.0",
        "vendor": "R Project",
        "filename": "R-4.4.0-win.exe",
        "package_type": "exe",
        "official_url": "https://cran.r-project.org/bin/windows/base/old/4.4.0/R-4.4.0-win.exe",
        "mirrors": {
            "tuna": "https://mirrors.tuna.tsinghua.edu.cn/CRAN/bin/windows/base/old/4.4.0/R-4.4.0-win.exe",
            "ustc": "https://mirrors.ustc.edu.cn/CRAN/bin/windows/base/old/4.4.0/R-4.4.0-win.exe",
        },
        "sha256": "3de8dc70e0e1019422ba29e046b95e6a3501e0fe1a20150367f94547086ff5d2",
        "md5": "fa77aac9b7ca57f353a6505187741e91",
        "archive_bytes": 85_720_856,
        "archive_bytes_estimate": 85_720_856,
        "unpacked_bytes_estimate": 300_000_000,
        "requires_authenticode": True,
        "expected_signer_subject": "CN=Martyn Plummer, O=Martyn Plummer, S=West Midlands, C=GB",
        "expected_signer_rdns": {
            "CN": "Martyn Plummer",
            "O": "Martyn Plummer",
            "S": "West Midlands",
            "C": "GB",
        },
        "supports_custom_mirror": True,
        "collapse_top_level_dir": False,
    },
    "gcam-china-v8-win-x64": {
        "id": "gcam-china-v8-win-x64",
        "artifact_id": "gcam-china-v8-win-x64",
        "component": "gcam",
        "version": "v8",
        "vendor": "GCAM-China",
        "filename": "gcam-china-v8-Windows-Release-Package.zip",
        "package_type": "zip",
        "official_url": "https://github.com/umd-cgs/gcam-china/releases/download/gcam-china-v8/gcam-china-v8-Windows-Release-Package.zip",
        "release_assets_url": "https://github.com/umd-cgs/gcam-china/releases/expanded_assets/gcam-china-v8",
        "mirrors": {},
        "sha256": "972a4b195d872664ea42151f985dfaa79f5790111a7c0ffe30943f3fb23ea774",
        "md5": None,
        "archive_bytes": None,
        "archive_bytes_estimate": 2_000_000_000,
        "unpacked_bytes_estimate": 6_200_000_000,
        "requires_authenticode": False,
        "expected_signer_subject": None,
        "expected_signer_rdns": None,
        "supports_custom_mirror": True,
        "collapse_top_level_dir": True,
    },
}


def _get_setting(settings: Any, key: str, default: Any = None) -> Any:
    if settings is None:
        return default
    if isinstance(settings, Mapping):
        return settings.get(key, default)
    return getattr(settings, key, default)


def _studio_home(settings: Any = None) -> Path:
    env_home = os.environ.get("GCAM_STUDIO_HOME")
    if env_home:
        return Path(env_home).resolve()
    cfg_home = getattr(_config, "HOME", None)
    if cfg_home:
        return Path(cfg_home)
    data_dir = _get_setting(settings, "data_dir", None)
    if data_dir:
        return Path(str(data_dir)).parent
    return Path(_config.PATHS.data).parent


def _dir_looks_writable(path: Path) -> bool:
    cur = path
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur.is_dir() and os.access(cur, os.W_OK)


def _writable_runtime_base(settings: Any = None) -> Path:
    home = _studio_home(settings)
    home_runtime = home / "runtime"
    if _dir_looks_writable(home_runtime):
        return home_runtime
    data_dir = _get_setting(settings, "data_dir", None) or getattr(_config.PATHS, "data", None)
    if data_dir:
        alt = Path(str(data_dir)).parent / "runtime"
        if _dir_looks_writable(alt):
            return alt
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "GCAM-Studio" / "runtime"
    return home_runtime


def default_target_dir(artifact_id: str, settings: Any = None) -> str:
    """Return the default target installation directory for a known artifact."""
    spec = _ARTIFACT_SPECS.get(artifact_id)
    if spec is None:
        raise UnknownArtifactError(artifact_id)
    component = spec["component"]
    if component == "gcam":
        return str(_studio_home(settings) / "models" / "gcam-china-v8")
    runtime_base = _writable_runtime_base(settings)
    if component == "java":
        return str(runtime_base / "jdk-21.0.13.0.2")
    if component == "r":
        return str(runtime_base / "R-4.4.0")
    raise UnknownArtifactError(artifact_id)


def resolve_cache_dir(settings: Any = None) -> Path:
    """Resolve the download cache directory from settings or Studio data_dir."""
    cfg_source = _config.SETTINGS if settings is None else settings
    raw_cache = _get_setting(cfg_source, "download_cache_dir", None)
    if raw_cache is not None:
        if not isinstance(raw_cache, str):
            raise DownloadError(400, "invalid_input", "路径或下载设置无效：缓存目录格式无效。")
        trimmed = raw_cache.strip()
        if trimmed:
            return Path(trimmed)
    data_dir = _get_setting(cfg_source, "data_dir", None) or str(_config.PATHS.data)
    return Path(str(data_dir)) / "cache" / "downloads"


def normalize_download_settings(settings: Any = None, *, strict: bool = True) -> dict[str, Any]:
    """Normalize and validate download policy settings from AppSettings, dict, or None."""
    src = _config.SETTINGS if settings is None else settings
    component_errors: dict[str, str] = {}

    raw_strategy = _get_setting(src, "download_strategy", "auto")
    if raw_strategy is None or raw_strategy == "":
        strategy = "auto"
    elif isinstance(raw_strategy, str) and raw_strategy.strip().lower() in VALID_STRATEGIES:
        strategy = raw_strategy.strip().lower()
    else:
        if strict:
            raise DownloadError(400, "invalid_input", "路径或下载设置无效：下载策略仅支持 auto、official 或 mirror。")
        strategy = "auto"
        for comp in COMPONENTS:
            component_errors[comp] = "下载策略配置无效。"

    raw_mirrors = _get_setting(src, "download_mirrors", None)
    if raw_mirrors is None:
        mirrors_in: Mapping[str, Any] = DEFAULT_DOWNLOAD_MIRRORS
    elif isinstance(raw_mirrors, Mapping):
        mirrors_in = raw_mirrors
    else:
        if strict:
            raise DownloadError(400, "invalid_input", "路径或下载设置无效：镜像列表格式错误。")
        mirrors_in = DEFAULT_DOWNLOAD_MIRRORS
        for comp in COMPONENTS:
            component_errors[comp] = "镜像列表配置格式无效。"

    if strict and isinstance(raw_mirrors, Mapping):
        unknown_comps = set(raw_mirrors.keys()) - set(COMPONENTS)
        if unknown_comps:
            raise DownloadError(400, "invalid_input", "路径或下载设置无效：包含未知组件镜像配置。")

    mirrors: dict[str, list[str]] = {}
    for comp in COMPONENTS:
        allowed = set(BUILTIN_MIRRORS_BY_COMPONENT[comp]) | {"custom"}
        raw_list = mirrors_in.get(comp, DEFAULT_DOWNLOAD_MIRRORS[comp])
        if raw_list is None:
            raw_list = []
        if not isinstance(raw_list, (list, tuple)):
            if strict:
                raise DownloadError(400, "invalid_input", f"路径或下载设置无效：{comp} 镜像列表格式错误。")
            component_errors.setdefault(comp, "镜像列表配置无效。")
            mirrors[comp] = []
            continue
        cleaned: list[str] = []
        for entry in raw_list:
            if not isinstance(entry, str) or not entry.strip():
                if strict:
                    raise DownloadError(400, "invalid_input", f"路径或下载设置无效：{comp} 镜像项格式无效。")
                component_errors.setdefault(comp, "镜像项格式无效。")
                continue
            mid = entry.strip().lower()
            if mid not in allowed:
                if strict:
                    raise DownloadError(
                        400,
                        "invalid_input",
                        f"路径或下载设置无效：{comp} 不支持镜像源「{entry.strip()}」。",
                    )
                component_errors.setdefault(comp, f"不支持镜像源「{entry.strip()}」。")
                continue
            if mid not in cleaned:
                cleaned.append(mid)
        mirrors[comp] = cleaned

    raw_customs = _get_setting(src, "download_custom_urls", None)
    if raw_customs is None:
        customs_in: Mapping[str, Any] = DEFAULT_DOWNLOAD_CUSTOM_URLS
    elif isinstance(raw_customs, Mapping):
        customs_in = raw_customs
    else:
        if strict:
            raise DownloadError(400, "invalid_input", "路径或下载设置无效：自定义镜像地址格式错误。")
        customs_in = DEFAULT_DOWNLOAD_CUSTOM_URLS
        for comp in COMPONENTS:
            component_errors.setdefault(comp, "自定义镜像地址格式错误。")

    if strict and isinstance(raw_customs, Mapping):
        unknown_comps = set(raw_customs.keys()) - set(COMPONENTS)
        if unknown_comps:
            raise DownloadError(400, "invalid_input", "路径或下载设置无效：包含未知组件的自定义下载地址。")

    custom_urls: dict[str, str | None] = {}
    for comp in COMPONENTS:
        val = customs_in.get(comp)
        if val is None or (isinstance(val, str) and not val.strip()):
            custom_urls[comp] = None
            continue
        if not isinstance(val, str):
            if strict:
                raise DownloadError(400, "invalid_input", f"路径或下载设置无效：{comp} 自定义下载地址必须是字符串。")
            component_errors.setdefault(comp, "自定义下载地址格式无效。")
            custom_urls[comp] = None
            continue
        try:
            custom_urls[comp] = validate_https_url(val, label=f"{comp} 自定义镜像地址")
        except DownloadError as exc:
            if strict:
                raise
            component_errors.setdefault(comp, exc.detail)
            custom_urls[comp] = None

    raw_proxy = _get_setting(src, "download_proxy", None)
    try:
        proxy_preview = validate_proxy_url(raw_proxy)
    except DownloadError:
        if strict:
            raise
        proxy_preview = None

    cache_dir: Path | None = None
    try:
        cache_dir = resolve_cache_dir(src)
    except DownloadError:
        if strict:
            raise

    return {
        "download_strategy": strategy,
        "download_mirrors": mirrors,
        "download_custom_urls": custom_urls,
        "download_cache_dir": cache_dir,
        "download_proxy": proxy_preview,
        "component_errors": component_errors,
    }


def resolve_artifact_sources(
    artifact_id: str,
    settings: Any = None,
    *,
    strict: bool = True,
) -> list[dict[str, str]]:
    """Resolve ordered download sources for ``artifact_id`` under ``settings``."""
    spec = _ARTIFACT_SPECS.get(artifact_id)
    if spec is None:
        raise UnknownArtifactError(artifact_id)

    cfg = normalize_download_settings(settings, strict=strict)
    component = spec["component"]
    strategy = cfg["download_strategy"]
    mirror_ids = cfg["download_mirrors"][component]
    custom_url = cfg["download_custom_urls"][component]

    sources: list[dict[str, str]] = []
    if strategy in ("auto", "official"):
        sources.append(
            {
                "id": "official",
                "label": SOURCE_LABELS["official"],
                "url": spec["official_url"],
                "kind": "official",
            }
        )

    if strategy in ("auto", "mirror"):
        for mid in mirror_ids:
            if mid == "custom":
                if not custom_url:
                    if strict:
                        raise DownloadError(
                            400,
                            "invalid_input",
                            "路径或下载设置无效：已选择 custom 镜像但未设置自定义 HTTPS 下载地址。",
                        )
                    continue
                sources.append(
                    {
                        "id": "custom",
                        "label": SOURCE_LABELS["custom"],
                        "url": custom_url,
                        "kind": "custom",
                    }
                )
            else:
                mirror_url = spec["mirrors"].get(mid)
                if mirror_url:
                    sources.append(
                        {
                            "id": mid,
                            "label": SOURCE_LABELS.get(mid, mid),
                            "url": mirror_url,
                            "kind": "builtin_mirror",
                        }
                    )

    if strict and not sources:
        raise DownloadError(
            400,
            "invalid_input",
            "路径或下载设置无效：当前下载策略下没有可用的下载源。",
        )
    return sources


def artifact(artifact_id: str, settings: Any = None) -> dict[str, Any]:
    """Return pinned artifact metadata including official HTTPS URL, SHA-256, and estimates."""
    if not isinstance(artifact_id, str) or not artifact_id.strip():
        raise UnknownArtifactError(str(artifact_id or ""))
    spec = _ARTIFACT_SPECS.get(artifact_id.strip())
    if spec is None:
        raise UnknownArtifactError(artifact_id.strip())
    out = deepcopy(spec)
    out["default_target_dir"] = default_target_dir(out["id"], settings)
    return out


# Keep the last failure for the pinned R digest until a restart. Byte-identical
# mirrors cannot change the Authenticode result of a rejected release.
_r_signature_failure: tuple[str, str] | None = None


def record_signature_failure(spec: Mapping[str, Any], reason: str) -> None:
    global _r_signature_failure
    if spec.get("component") == "r" and spec.get("requires_authenticode"):
        _r_signature_failure = (str(spec["sha256"]), reason)


def _evaluate_trust_eligibility(
    spec: Mapping[str, Any],
    *,
    verifier_status_fn: Callable[[], tuple[bool, str | None]] | None = None,
) -> tuple[bool, str | None]:
    sha256 = str(spec.get("sha256") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        return False, "缺少可信 SHA-256，当前只能手动配置。"
    if spec.get("requires_authenticode"):
        if not spec.get("expected_signer_rdns"):
            return False, "缺少经核定的 R 官方签名发布者锚点，当前只能手动配置。"
        status_fn = verifier_status_fn or download_trust.authenticode_verifier_status
        try:
            ok, reason = status_fn()
        except Exception:
            return False, "数字签名校验器不可用，当前只能手动配置。"
        if not ok:
            return False, reason or "无法验证官方安装包数字签名，当前只能手动配置。"
        failure = _r_signature_failure
        if failure is not None and failure[0] == sha256:
            return False, failure[1]
    return True, None


def catalog(
    settings: Any = None,
    *,
    verifier_status_fn: Callable[[], tuple[bool, str | None]] | None = None,
) -> list[dict[str, Any]]:
    """Return contract-shaped download catalog entries for all pinned Studio artifacts."""
    cfg = normalize_download_settings(settings, strict=False)
    comp_errors = cfg["component_errors"]
    entries: list[dict[str, Any]] = []

    for artifact_id in _ARTIFACT_ORDER:
        spec = _ARTIFACT_SPECS[artifact_id]
        component = spec["component"]
        sources = resolve_artifact_sources(artifact_id, settings, strict=False)
        source_ids = [src["id"] for src in sources]

        available, reason = _evaluate_trust_eligibility(spec, verifier_status_fn=verifier_status_fn)
        if available and comp_errors.get(component):
            available = False
            reason = comp_errors[component]
        elif available and not source_ids:
            available = False
            reason = "当前下载策略为仅使用镜像，但未配置可用镜像源。"

        entries.append(
            {
                "artifact_id": artifact_id,
                "component": component,
                "version": spec["version"],
                "vendor": spec["vendor"],
                "available": available,
                "reason": reason if not available else None,
                "sources": source_ids,
                "default_target_dir": default_target_dir(artifact_id, settings),
                "archive_bytes": spec["archive_bytes"],
                "unpacked_bytes_estimate": spec["unpacked_bytes_estimate"],
            }
        )

    return entries
