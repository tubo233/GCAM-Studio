"""Host runtime environment detection (Java, R, VC++ runtime, GCAM root, download catalog)."""
from __future__ import annotations

import copy
import errno
from itertools import islice
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .. import config as _config
from . import runtime_probe

_DETECT_CACHE: tuple[tuple[Any, ...], float, dict[str, Any]] | None = None
_DETECT_LOCK = threading.Lock()
_CACHE_TTL_SECONDS = 120.0
_MAX_CANDIDATES = 20
_MAX_DIR_SCAN = 80
_PROBE_TIMEOUT_SECONDS = 4.0
_DETECT_BUDGET_SECONDS = 12.0

_JAVA_VENDOR_DIRS = (
    "Microsoft",
    "Eclipse Adoptium",
    "AdoptOpenJDK",
    "Java",
    "Zulu",
    "BellSoft",
    "Amazon Corretto",
    "SapMachine",
    "Semeru",
    "OpenJDK",
)


def clear_cache() -> None:
    """Invalidate cached environment detection results."""
    global _DETECT_CACHE
    with _DETECT_LOCK:
        _DETECT_CACHE = None


def _get_winreg() -> Any | None:
    if os.name != "nt":
        return None
    try:
        import winreg
        return winreg
    except ImportError:
        return None


def _is_not_found_oserror(exc: OSError) -> bool:
    if isinstance(exc, FileNotFoundError):
        return True
    if getattr(exc, "errno", None) == errno.ENOENT:
        return True
    if getattr(exc, "winerror", None) in (2, 3):
        return True
    return False


def _read_reg_value(reg: Any, hive: Any, subkey: str, value_name: str, access: int) -> tuple[Any | None, bool]:
    """Return (value, restricted_error). Missing key/value returns (None, False)."""
    try:
        with reg.OpenKey(hive, subkey, 0, access) as key:
            val, _typ = reg.QueryValueEx(key, value_name)
            return val, False
    except OSError as exc:
        if _is_not_found_oserror(exc):
            return None, False
        return None, True


def _enum_reg_subkeys(reg: Any, hive: Any, subkey: str, access: int) -> tuple[list[str], bool]:
    """Return (subkey_names, restricted_error)."""
    try:
        with reg.OpenKey(hive, subkey, 0, access) as key:
            names: list[str] = []
            idx = 0
            while idx < 256:
                try:
                    names.append(reg.EnumKey(key, idx))
                    idx += 1
                except OSError as exc:
                    if getattr(exc, "winerror", None) == 259 or getattr(exc, "errno", None) == errno.ENOENT:
                        break
                    return names, True
            return names, False
    except OSError as exc:
        if _is_not_found_oserror(exc):
            return [], False
        return [], True


def _registry_views(reg: Any) -> list[int]:
    key_read = getattr(reg, "KEY_READ", 0x20019)
    wow64 = getattr(reg, "KEY_WOW64_64KEY", 0x0100)
    wow32 = getattr(reg, "KEY_WOW64_32KEY", 0x0200)
    return [key_read | wow64, key_read | wow32]


def _registry_hives(reg: Any) -> list[Any]:
    out: list[Any] = []
    for attr in ("HKEY_LOCAL_MACHINE", "HKEY_CURRENT_USER"):
        hive = getattr(reg, attr, None)
        if hive is not None:
            out.append(hive)
    return out


def _scan_registry_java() -> list[str]:
    reg = _get_winreg()
    if reg is None:
        return []
    found: list[str] = []
    views = _registry_views(reg)
    hives = _registry_hives(reg)

    direct_subkey_specs: tuple[tuple[str, tuple[str, ...]], ...] = (
        (r"SOFTWARE\JavaSoft\JDK", ("JavaHome",)),
        (r"SOFTWARE\JavaSoft\Java Development Kit", ("JavaHome",)),
        (r"SOFTWARE\JavaSoft\Java Runtime Environment", ("JavaHome",)),
        (r"SOFTWARE\JavaSoft\JRE", ("JavaHome",)),
        (r"SOFTWARE\Azul Systems\Zulu", ("InstallationPath", "JavaHome")),
        (r"SOFTWARE\BellSoft\Liberica", ("InstallationPath", "JavaHome")),
        (r"SOFTWARE\Amazon\Corretto", ("JavaHome", "Path")),
    )
    msi_subkey_roots: tuple[str, ...] = (
        r"SOFTWARE\Microsoft\JDK",
        r"SOFTWARE\Eclipse Adoptium\JDK",
        r"SOFTWARE\Eclipse Adoptium\JRE",
        r"SOFTWARE\Eclipse Foundation\JDK",
        r"SOFTWARE\AdoptOpenJDK\JDK",
    )

    for hive in hives:
        for access in views:
            for base_key, value_names in direct_subkey_specs:
                subkeys, _ = _enum_reg_subkeys(reg, hive, base_key, access)
                for sub in subkeys:
                    sub_path = f"{base_key}\\{sub}"
                    for val_name in value_names:
                        val, _ = _read_reg_value(reg, hive, sub_path, val_name, access)
                        if isinstance(val, str) and val.strip():
                            found.append(val.strip())
                            break

            for base_key in msi_subkey_roots:
                subkeys, _ = _enum_reg_subkeys(reg, hive, base_key, access)
                for sub in subkeys:
                    for candidate_key in (f"{base_key}\\{sub}\\hotspot\\MSI", f"{base_key}\\{sub}"):
                        for val_name in ("Path", "JavaHome"):
                            val, _ = _read_reg_value(reg, hive, candidate_key, val_name, access)
                            if isinstance(val, str) and val.strip():
                                found.append(val.strip())
                                break
    return found


def _scan_registry_r() -> list[str]:
    reg = _get_winreg()
    if reg is None:
        return []
    found: list[str] = []
    views = _registry_views(reg)
    hives = _registry_hives(reg)
    roots = (
        r"SOFTWARE\R-core\R",
        r"SOFTWARE\R-core\R64",
        r"SOFTWARE\R-core\R32",
    )
    for hive in hives:
        for access in views:
            for base_key in roots:
                val, _ = _read_reg_value(reg, hive, base_key, "InstallPath", access)
                if isinstance(val, str) and val.strip():
                    found.append(val.strip())
                subkeys, _ = _enum_reg_subkeys(reg, hive, base_key, access)
                for sub in subkeys:
                    sub_val, _ = _read_reg_value(reg, hive, f"{base_key}\\{sub}", "InstallPath", access)
                    if isinstance(sub_val, str) and sub_val.strip():
                        found.append(sub_val.strip())
    return found


def _safe_subdirs(root: Path, *, limit: int = _MAX_DIR_SCAN) -> list[Path]:
    try:
        if not root.is_dir():
            return []
        entries: list[Path] = []
        for entry in sorted(islice(root.iterdir(), limit), key=lambda p: p.name.casefold()):
            try:
                if entry.is_dir():
                    entries.append(entry)
            except OSError:
                continue
        return entries
    except OSError:
        return []


def _common_java_roots(home: Path) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    managed_runtime = home / "runtime"
    for child in _safe_subdirs(managed_runtime):
        low = child.name.lower()
        if any(tok in low for tok in ("jdk", "java", "jre", "temurin", "corretto", "zulu")):
            items.append((str(child), "managed"))

    roots: list[Path] = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        val = os.environ.get(env_key, "").strip()
        if val:
            roots.append(Path(val))
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        roots.append(Path(local_app) / "Programs")

    seen_roots: set[str] = set()
    for base in roots:
        key = os.path.normcase(os.path.abspath(str(base)))
        if key in seen_roots:
            continue
        seen_roots.add(key)
        for vendor in _JAVA_VENDOR_DIRS:
            vdir = base / vendor
            for child in _safe_subdirs(vdir):
                items.append((str(child), "common_root"))

    legacy_dep = Path(r"F:\Environment Dependency")
    for child in _safe_subdirs(legacy_dep):
        if any(tok in child.name.lower() for tok in ("jdk", "java", "jre")):
            items.append((str(child), "common_root"))

    return items


def _common_r_roots(home: Path) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    managed_runtime = home / "runtime"
    for child in _safe_subdirs(managed_runtime):
        if child.name.lower().startswith("r-") or child.name.lower() == "r":
            items.append((str(child), "managed"))

    roots: list[Path] = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        val = os.environ.get(env_key, "").strip()
        if val:
            roots.append(Path(val) / "R")
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        roots.append(Path(local_app) / "Programs" / "R")
    roots.append(Path(r"C:\R"))

    seen_roots: set[str] = set()
    for r_base in roots:
        key = os.path.normcase(os.path.abspath(str(r_base)))
        if key in seen_roots:
            continue
        seen_roots.add(key)
        for child in _safe_subdirs(r_base):
            items.append((str(child), "common_root"))

    legacy_dep = Path(r"F:\Environment Dependency")
    for child in _safe_subdirs(legacy_dep):
        if child.name.lower().startswith("r-"):
            items.append((str(child), "common_root"))

    return items


def _path_tool_candidates(exe_names: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    raw_path = os.environ.get("PATH", "")
    for segment in raw_path.split(os.pathsep):
        cleaned = _config.strip_tool_path(segment)
        if not cleaned:
            continue
        base = Path(cleaned)
        for name in exe_names:
            cand = base / name
            try:
                if cand.is_file():
                    out.append(str(cand))
            except OSError:
                continue
    return out


def _canonical_exe_key(path_text: str) -> str:
    cleaned = _config.strip_tool_path(path_text)
    if not cleaned:
        return ""
    p = Path(cleaned)
    try:
        resolved = p.resolve() if p.exists() else Path(os.path.abspath(os.path.normpath(cleaned)))
    except OSError:
        resolved = Path(os.path.abspath(os.path.normpath(cleaned)))
    return os.path.normcase(os.path.abspath(str(resolved)))


def discover_java_candidates(
    selected_path: str | None = None,
    *,
    which_fn: Callable[[str], str | None] | None = None,
    home: Path | None = None,
) -> list[dict[str, Any]]:
    """Collect deduplicated Java executable candidates with merged discovery sources."""
    which_cb = which_fn or shutil.which
    base_home = home or _config.HOME
    raw_entries: list[tuple[str, str]] = []

    sel_text = _config.strip_tool_path(selected_path)
    if sel_text:
        raw_entries.append((sel_text, "selected"))

    for env_key, src_tag in (
        ("GCAM_STUDIO_JAVA", "env"),
        ("JAVA_HOME", "java_home"),
        ("JDK_HOME", "env"),
        ("JRE_HOME", "env"),
    ):
        val = _config.strip_tool_path(os.environ.get(env_key, ""))
        if val:
            raw_entries.append((val, src_tag))

    which_java = which_cb("java")
    if which_java:
        raw_entries.append((which_java, "path"))
    exe_names = ("java.exe",) if os.name == "nt" else ("java", "java.exe")
    for item in _path_tool_candidates(exe_names):
        raw_entries.append((item, "path"))

    for reg_home in _scan_registry_java():
        raw_entries.append((reg_home, "registry"))

    raw_entries.extend(_common_java_roots(base_home))

    selected_norm = _config.normalize_java_path(sel_text) if sel_text else ""
    selected_key = _canonical_exe_key(selected_norm) if selected_norm else ""

    deduped: list[dict[str, Any]] = []
    by_key: dict[str, dict[str, Any]] = {}
    for raw, source in raw_entries:
        normalized = _config.normalize_java_path(raw)
        if not normalized:
            continue
        norm_path = Path(normalized)
        # Skip nonexistent paths unless explicitly selected or env-configured.
        if source not in ("selected",) and not norm_path.is_file():
            continue
        key = _canonical_exe_key(normalized)
        if not key:
            continue
        existing = by_key.get(key)
        if existing is not None:
            if source not in existing["sources"]:
                existing["sources"].append(source)
            continue
        entry = {
            "raw": normalized,
            "sources": [source],
            "selected": bool(selected_key and key == selected_key),
        }
        by_key[key] = entry
        deduped.append(entry)
    return deduped


def discover_r_candidates(
    selected_path: str | None = None,
    *,
    which_fn: Callable[[str], str | None] | None = None,
    home: Path | None = None,
) -> list[dict[str, Any]]:
    """Collect deduplicated Rscript candidates with merged discovery sources."""
    which_cb = which_fn or shutil.which
    base_home = home or _config.HOME
    raw_entries: list[tuple[str, str]] = []

    sel_text = _config.strip_tool_path(selected_path)
    if sel_text:
        raw_entries.append((sel_text, "selected"))

    for env_key in ("GCAM_STUDIO_RSCRIPT", "R_HOME"):
        val = _config.strip_tool_path(os.environ.get(env_key, ""))
        if val:
            raw_entries.append((val, "env"))

    which_r = which_cb("Rscript")
    if which_r:
        raw_entries.append((which_r, "path"))
    exe_names = ("Rscript.exe",) if os.name == "nt" else ("Rscript", "Rscript.exe")
    for item in _path_tool_candidates(exe_names):
        raw_entries.append((item, "path"))

    for reg_home in _scan_registry_r():
        raw_entries.append((reg_home, "registry"))

    raw_entries.extend(_common_r_roots(base_home))

    selected_norm = _config.normalize_rscript_path(sel_text) if sel_text else ""
    selected_key = _canonical_exe_key(selected_norm) if selected_norm else ""

    deduped: list[dict[str, Any]] = []
    by_key: dict[str, dict[str, Any]] = {}
    home_to_key: dict[str, str] = {}

    for raw, source in raw_entries:
        raw_cleaned = _config.strip_tool_path(raw)
        if not raw_cleaned:
            continue
        raw_path = Path(raw_cleaned)
        # If expanding an R home dir and a binary from that same R_HOME was already
        # registered (e.g. bin/x64/Rscript.exe from selected vs bin/Rscript.exe), merge sources.
        if raw_path.is_dir():
            home_key = _canonical_exe_key(str(raw_path))
            existing_key = home_to_key.get(home_key)
            if existing_key and existing_key in by_key:
                if source not in by_key[existing_key]["sources"]:
                    by_key[existing_key]["sources"].append(source)
                continue

        normalized = _config.normalize_rscript_path(raw_cleaned)
        if not normalized:
            continue
        norm_path = Path(normalized)
        if source not in ("selected",) and not norm_path.is_file():
            continue
        key = _canonical_exe_key(normalized)
        if not key:
            continue
        existing = by_key.get(key)
        if existing is not None:
            if source not in existing["sources"]:
                existing["sources"].append(source)
            continue

        entry = {
            "raw": normalized,
            "sources": [source],
            "selected": bool(selected_key and key == selected_key),
        }
        by_key[key] = entry
        deduped.append(entry)

        # Record associated R_HOME so directory discoveries merge cleanly.
        if norm_path.parent.name.lower() == "x64" and len(norm_path.parents) > 2:
            r_home_key = _canonical_exe_key(str(norm_path.parents[2]))
            home_to_key.setdefault(r_home_key, key)
        elif norm_path.parent.name.lower() == "bin" and len(norm_path.parents) > 1:
            r_home_key = _canonical_exe_key(str(norm_path.parents[1]))
            home_to_key.setdefault(r_home_key, key)

    return deduped


def detect_vc_runtime() -> dict[str, Any]:
    """Detect Microsoft VC++ 2015-2022 x64 Redistributable: installed|missing|unknown."""
    reg = _get_winreg()
    if reg is None:
        return {"status": "unknown", "version": None, "message": "无法读取运行库信息"}

    hklm = getattr(reg, "HKEY_LOCAL_MACHINE", None)
    if hklm is None:
        return {"status": "unknown", "version": None, "message": "无法读取运行库信息"}

    keys = (
        r"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64",
        r"SOFTWARE\Microsoft\DevDiv\VC\Servicing\14.0\RuntimeMinimum",
    )
    views = _registry_views(reg)
    restricted = False
    explicitly_zero = False

    for subkey in keys:
        for access in views:
            installed_val, err1 = _read_reg_value(reg, hklm, subkey, "Installed", access)
            if err1:
                restricted = True
                continue
            if installed_val is None:
                installed_val, err2 = _read_reg_value(reg, hklm, subkey, "Install", access)
                if err2:
                    restricted = True
                    continue
            if installed_val is not None:
                try:
                    is_installed = int(installed_val) == 1
                except (TypeError, ValueError):
                    is_installed = False
                if is_installed:
                    ver_raw, _ = _read_reg_value(reg, hklm, subkey, "Version", access)
                    ver_str: str | None = None
                    if isinstance(ver_raw, str) and ver_raw.strip():
                        ver_str = ver_raw.strip().lstrip("vV")
                    else:
                        maj, _ = _read_reg_value(reg, hklm, subkey, "Major", access)
                        min_, _ = _read_reg_value(reg, hklm, subkey, "Minor", access)
                        bld, _ = _read_reg_value(reg, hklm, subkey, "Bld", access)
                        if maj is not None and min_ is not None:
                            ver_str = f"{maj}.{min_}" + (f".{bld}" if bld is not None else "")
                    msg = f"Visual C++ 运行库已安装 ({ver_str})" if ver_str else "Visual C++ 运行库已安装"
                    return {"status": "installed", "version": ver_str, "message": msg}
                explicitly_zero = True

    if restricted:
        return {"status": "unknown", "version": None, "message": "无法读取运行库信息"}
    return {
        "status": "missing",
        "version": None,
        "message": "未检测到 Visual C++ x64 运行库，请安装 Microsoft VC++ 2015-2022 Redistributable (x64)。",
    }


def _load_downloads_catalog(settings: _config.AppSettings) -> list[dict[str, Any]]:
    from . import artifacts

    return artifacts.catalog(settings)


def _probe_candidates_bounded(
    candidates: list[dict[str, Any]],
    probe_fn: Callable[[dict[str, Any], float], dict[str, Any]],
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    started = time.monotonic()
    for item in candidates[:_MAX_CANDIDATES]:
        elapsed = time.monotonic() - started
        remaining = _DETECT_BUDGET_SECONDS - elapsed
        if remaining <= 0.1:
            results.append(
                {
                    "path": item["raw"],
                    "home": "",
                    "version": None,
                    "bits": None,
                    "vendor": None,
                    "sources": list(item["sources"]),
                    "selected": bool(item["selected"]),
                    "usable": False,
                    "status": "unknown",
                    "message": "环境扫描超时",
                }
            )
            continue
        per_timeout = min(_PROBE_TIMEOUT_SECONDS, max(0.5, remaining))
        results.append(probe_fn(item, per_timeout))
    results.sort(
        key=lambda entry: (
            not bool(entry.get("selected")),
            not bool(entry.get("usable")),
            entry.get("status") != "ok",
        )
    )
    return results


def _cache_key(settings: _config.AppSettings) -> tuple[Any, ...]:
    return (
        str(settings.java),
        str(settings.rscript),
        str(settings.gcam_root),
        runtime_probe.lockfile_signature(settings.gcam_root),
        str(_config.HOME),
        os.environ.get("GCAM_STUDIO_JAVA", ""),
        os.environ.get("JAVA_HOME", ""),
        os.environ.get("JDK_HOME", ""),
        os.environ.get("JRE_HOME", ""),
        os.environ.get("GCAM_STUDIO_RSCRIPT", ""),
        os.environ.get("R_HOME", ""),
        os.environ.get("PATH", ""),
    )


def detect_environment(*, refresh: bool = False) -> dict[str, Any]:
    """Scan local Java, R, VC++ runtime, GCAM root, packages, and download catalog."""
    global _DETECT_CACHE
    settings = _config.SETTINGS
    key = _cache_key(settings)

    with _DETECT_LOCK:
        cached = None
        if not refresh and _DETECT_CACHE is not None:
            c_key, c_ts, c_payload = _DETECT_CACHE
            if c_key == key and time.monotonic() - c_ts < _CACHE_TTL_SECONDS:
                cached = copy.deepcopy(c_payload)

    if cached is None:
        rec = runtime_probe.read_r_recommendation(settings.gcam_root)
        tool_env = _config.env_for_tools(settings)

        java_raw = discover_java_candidates(settings.java, which_fn=shutil.which, home=_config.HOME)
        java_list = _probe_candidates_bounded(
            java_raw,
            lambda item, t: runtime_probe.probe_java_candidate(
                item["raw"],
                sources=item["sources"],
                selected=item["selected"],
                timeout=t,
            ),
        )

        r_raw = discover_r_candidates(settings.rscript, which_fn=shutil.which, home=_config.HOME)
        r_list = _probe_candidates_bounded(
            r_raw,
            lambda item, t: runtime_probe.probe_r_candidate(
                item["raw"],
                recommended=rec["recommended"],
                gcam_root=settings.gcam_root,
                check_packages=False,
                sources=item["sources"],
                selected=item["selected"],
                base_env=tool_env,
                timeout=t,
            ),
        )

        vc_runtime = detect_vc_runtime()
        gcam_info = _config.validate_gcam_root(settings.gcam_root)
        payload = {
            "java": java_list,
            "r": r_list,
            "r_recommended": rec["recommended"],
            "r_recommendation_source": rec["source"],
            "vc_runtime": vc_runtime,
            "gcam": gcam_info,
            "packages": {
                "locked": rec["packages_locked"],
                "checked": False,
                "missing": None,
            },
        }
        with _DETECT_LOCK:
            _DETECT_CACHE = (key, time.monotonic(), copy.deepcopy(payload))
        cached = payload

    cached["downloads"] = _load_downloads_catalog(settings)
    return cached
