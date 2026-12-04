from __future__ import annotations

import copy
import json
import os
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from lxml import etree
from pydantic import BaseModel, Field, PrivateAttr


def _app_home() -> Path:
    """Return the GCAM-Studio home directory (works in dev and packaged mode)."""
    env = os.environ.get("GCAM_STUDIO_HOME")
    if env:
        return Path(env).resolve()
    # backend/app/config.py -> backend/app -> backend -> GCAM-Studio
    return Path(__file__).resolve().parents[2]


HOME: Path = _app_home()

_SETTINGS_LOCK = threading.RLock()

DOWNLOAD_STRATEGIES: tuple[str, ...] = ("auto", "official", "mirror")
DOWNLOAD_COMPONENTS: tuple[str, ...] = ("java", "r", "gcam")
BUILTIN_MIRRORS_BY_COMPONENT: dict[str, tuple[str, ...]] = {
    "java": (),
    "r": ("tuna", "ustc"),
    "gcam": (),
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
FORBIDDEN_DISK_SECRET_KEYS: frozenset[str] = frozenset({
    "llm_api_key",
    "download_proxy_secret",
    "proxy_password",
    "proxy_credentials",
})


def _canonical_path(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(os.path.normpath(str(path))))


def strip_tool_path(value: str | Path | None) -> str:
    """Trim surrounding whitespace and matching quotes from a configured tool path."""
    text = str(value or "").strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    if os.name == "nt":
        text = text.strip('"').strip()
    return text


def normalize_java_path(value: str | Path | None) -> str:
    """Normalize a Java executable, bin directory, JDK home, or JRE home to java.exe."""
    text = strip_tool_path(value)
    if not text:
        return ""
    candidate = Path(text)
    exe_names = ("java.exe",) if os.name == "nt" else ("java", "java.exe")
    if candidate.is_dir():
        for base in (candidate, candidate / "bin", candidate / "jre" / "bin"):
            for name in exe_names:
                exe = base / name
                if exe.is_file():
                    return str(exe)
        return text
    if candidate.is_file():
        if candidate.name.lower() == "javaw.exe" and (candidate.parent / "java.exe").is_file():
            return str(candidate.parent / "java.exe")
        return str(candidate)
    return text


def normalize_rscript_path(value: str | Path | None) -> str:
    """Normalize an R home, bin directory, or Rscript executable path to Rscript.exe."""
    text = strip_tool_path(value)
    if not text:
        return ""
    candidate = Path(text)
    exe_names = ("Rscript.exe",) if os.name == "nt" else ("Rscript", "Rscript.exe")
    if candidate.is_dir():
        for base in (candidate, candidate / "bin", candidate / "bin" / "x64"):
            for name in exe_names:
                exe = base / name
                if exe.is_file():
                    return str(exe)
        return text
    if candidate.is_file():
        return str(candidate)
    return text


def resolve_java_layout(value: str | Path | None) -> dict[str, Any]:
    """Resolve Java home, jvm.dll location (JDK9+/JRE or JDK8), and child PATH entries."""
    normalized = normalize_java_path(value)
    if not normalized or not Path(normalized).is_file():
        return {
            "normalized": normalized,
            "executable": None,
            "home": None,
            "bin_dir": None,
            "jvm_dll": None,
            "jvm_dir": None,
            "dep_bin_dir": None,
            "layout": "missing",
            "path_entries": [],
        }
    exe = Path(normalized).resolve()
    bin_dir = exe.parent
    home = bin_dir.parent if bin_dir.name.lower() == "bin" else bin_dir
    modern_dll = bin_dir / "server" / "jvm.dll"
    jdk8_dll = home / "jre" / "bin" / "server" / "jvm.dll"
    if modern_dll.is_file():
        jvm_dll: Path | None = modern_dll
        layout = "bin_server"
    elif jdk8_dll.is_file():
        jvm_dll = jdk8_dll
        layout = "jre_bin_server"
    else:
        jvm_dll = None
        layout = "missing"

    if jvm_dll is not None:
        jvm_dir: Path | None = jvm_dll.parent
        dep_bin_dir: Path | None = jvm_dir.parent
        raw_entries = [bin_dir, dep_bin_dir, jvm_dir]
    else:
        jvm_dir = None
        dep_bin_dir = None
        raw_entries = [bin_dir]

    path_entries: list[str] = []
    seen: set[str] = set()
    for entry in raw_entries:
        entry_str = str(entry)
        key = entry_str.casefold() if os.name == "nt" else entry_str
        if key not in seen:
            seen.add(key)
            path_entries.append(entry_str)

    return {
        "normalized": normalized,
        "executable": exe,
        "home": home,
        "bin_dir": bin_dir,
        "jvm_dll": jvm_dll,
        "jvm_dir": jvm_dir,
        "dep_bin_dir": dep_bin_dir,
        "layout": layout,
        "path_entries": path_entries,
    }


def apply_java_env(env: dict[str, str], java_value: str | Path | None) -> dict[str, str]:
    """Populate JAVA_HOME and prepend Java bin / jvm.dll dirs onto child PATH."""
    layout = resolve_java_layout(java_value)
    if layout["executable"] is not None:
        env["JAVA_HOME"] = str(layout["home"])
        existing_path = env.get("PATH", "")
        parts = [*layout["path_entries"], *([existing_path] if existing_path else [])]
        env["PATH"] = os.pathsep.join(parts)
    return env


def _is_valid_xml_file(path: Path) -> bool:
    try:
        tree = etree.parse(str(path), etree.XMLParser(resolve_entities=False, no_network=True))
        root = tree.getroot()
        return root is not None and (root.tag == "modeltime" or root.find(".//modeltime") is not None)
    except (OSError, etree.XMLSyntaxError):
        return False


def validate_gcam_root(path: str | Path | None) -> dict[str, Any]:
    """Verify GCAM root has real exe, effective baseline_xml incl modeltime.xml, and ModelInterface.jar."""
    text = strip_tool_path(path)
    if not text:
        return {
            "root": "",
            "usable": False,
            "checks": {"exe": False, "baseline_xml": False, "model_interface": False},
        }
    root = Path(os.path.normpath(text))
    try:
        root_is_dir = root.is_absolute() and root.is_dir()
    except OSError:
        root_is_dir = False

    exe_ok = False
    baseline_ok = False
    jar_ok = False
    if root_is_dir:
        gcam_exe = root / "exe" / "gcam.exe"
        try:
            from .services.runtime_probe import inspect_pe

            exe_ok = inspect_pe(gcam_exe)["is_x64"]
        except OSError:
            exe_ok = False

        baseline_dir = root / "input" / "gcamdata" / "xml"
        modeltime = baseline_dir / "modeltime.xml"
        try:
            baseline_ok = (
                baseline_dir.is_dir()
                and modeltime.is_file()
                and modeltime.stat().st_size > 0
                and _is_valid_xml_file(modeltime)
            )
        except OSError:
            baseline_ok = False

        jar = root / "output" / "modelinterface" / "ModelInterface.jar"
        try:
            jar_ok = jar.is_file() and jar.stat().st_size > 0
        except OSError:
            jar_ok = False

    return {
        "root": str(root),
        "usable": bool(root_is_dir and exe_ok and baseline_ok and jar_ok),
        "checks": {
            "exe": bool(exe_ok),
            "baseline_xml": bool(baseline_ok),
            "model_interface": bool(jar_ok),
        },
    }


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = path.lstat()
    except OSError:
        return True
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)


def detect_gcam_root(home: Path | None = None) -> str:
    """Detect a verified GCAM root: env override (if valid), legacy parent, then HOME/models/*."""
    base_home = home or HOME
    env_val = strip_tool_path(os.environ.get("GCAM_STUDIO_GCAM_ROOT", ""))
    if env_val and validate_gcam_root(env_val)["usable"]:
        return str(Path(env_val))

    legacy_parent = base_home.parent
    if validate_gcam_root(legacy_parent)["usable"]:
        return str(legacy_parent)

    models_dir = base_home / "models"
    try:
        if models_dir.is_dir() and not _is_reparse_or_symlink(models_dir):
            children = [
                entry
                for entry in models_dir.iterdir()
                if entry.is_dir() and not _is_reparse_or_symlink(entry)
            ]
            children.sort(key=lambda p: (p.name.casefold() != "gcam-china-v8", p.name.casefold()))
            for child in children:
                if validate_gcam_root(child)["usable"]:
                    return str(child)
    except OSError:
        pass
    return ""


def _default_gcam_root() -> str:
    return detect_gcam_root()


def _default_data_dir() -> str:
    return os.environ.get("GCAM_STUDIO_DATA_DIR", str(HOME / "data"))


def is_valid_java_structural(value: str | Path | None) -> str:
    """Return normalized java.exe when PE x64 + jvm.dll layout checks pass, else empty string."""
    normalized = normalize_java_path(value)
    if not normalized:
        return ""
    layout = resolve_java_layout(normalized)
    exe: Path | None = layout["executable"]
    jvm_dll: Path | None = layout["jvm_dll"]
    if exe is None or jvm_dll is None or not exe.is_file() or not jvm_dll.is_file():
        return ""
    if os.name == "nt" or exe.suffix.lower() == ".exe":
        from .services.runtime_probe import inspect_pe

        exe_pe = inspect_pe(exe)
        dll_pe = inspect_pe(jvm_dll)
        if not (exe_pe["valid"] and exe_pe["is_x64"] and dll_pe["valid"] and dll_pe["is_x64"]):
            return ""
    return normalized


def is_valid_rscript_structural(value: str | Path | None) -> str:
    """Return normalized Rscript path when file and PE checks pass, else empty string."""
    normalized = normalize_rscript_path(value)
    if not normalized:
        return ""
    exe = Path(normalized)
    try:
        if not exe.is_file() or exe.stat().st_size <= 0:
            return ""
    except OSError:
        return ""
    if os.name == "nt" or exe.suffix.lower() == ".exe":
        from .services.runtime_probe import inspect_pe

        if not inspect_pe(exe)["valid"]:
            return ""
    return normalized


def detect_rscript() -> str:
    from .services import env_detect

    for cand in env_detect.discover_r_candidates(which_fn=shutil.which, home=HOME):
        valid = is_valid_rscript_structural(cand["raw"])
        if valid:
            return valid
    return ""


def detect_java() -> str:
    from .services import env_detect

    for cand in env_detect.discover_java_candidates(which_fn=shutil.which, home=HOME):
        valid = is_valid_java_structural(cand["raw"])
        if valid:
            return valid
    return ""


def split_proxy_url(raw_url: str | None) -> tuple[str, str | None]:
    """Validate and split a proxy URL into ``(masked_endpoint, userinfo_or_none)``."""
    if raw_url is None:
        return "", None
    if not isinstance(raw_url, str):
        raise ValueError("代理地址必须是字符串。")
    trimmed = raw_url.strip()
    if not trimmed:
        if raw_url:
            raise ValueError("代理地址不能为空白字符。")
        return "", None
    if any(ord(ch) < 32 or ch.isspace() for ch in trimmed):
        raise ValueError("代理地址格式无效。")
    try:
        parsed = urlsplit(trimmed)
    except ValueError as exc:
        raise ValueError("代理地址格式无效。") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("代理地址仅支持 HTTP 或 HTTPS。")
    if parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise ValueError("代理地址不能包含路径、查询参数或片段。")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("代理端口无效。") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("代理端口无效。")

    host = parsed.hostname
    host_text = f"[{host}]" if ":" in host else host
    host_lower = host_text.lower()
    netloc_clean = f"{host_lower}:{port}" if port is not None else host_lower
    masked = f"{scheme}://{netloc_clean}"

    if "@" in parsed.netloc:
        userinfo, _, _hostpart = parsed.netloc.rpartition("@")
        if not userinfo:
            raise ValueError("代理凭据格式无效。")
        return masked, userinfo
    return masked, None


def mask_proxy_url(raw_url: str | None) -> str:
    """Return a credential-free proxy endpoint, or empty string if invalid/unset."""
    if not raw_url or not isinstance(raw_url, str):
        return ""
    try:
        masked, _ = split_proxy_url(raw_url)
        return masked
    except ValueError:
        return ""


def validate_https_custom_url(url: str | None) -> str | None:
    """Validate an optional custom mirror HTTPS URL without embedded credentials or fragment."""
    if url is None:
        return None
    if not isinstance(url, str):
        raise ValueError("自定义下载地址必须是字符串。")
    raw = url.strip()
    if not raw:
        return None
    if any(ord(ch) < 32 or ch.isspace() for ch in raw):
        raise ValueError("自定义下载地址格式无效。")
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise ValueError("自定义下载地址格式无效。") from exc
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("自定义下载地址必须使用 HTTPS 协议。")
    if parsed.username is not None or parsed.password is not None or "?" in raw or "#" in raw:
        raise ValueError("自定义下载地址不能包含凭据、查询参数或片段。")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("自定义下载地址端口无效。") from exc
    return raw


def normalize_download_mirrors(
    value: Any,
    base: dict[str, list[str]] | None = None,
    *,
    strict: bool = False,
) -> dict[str, list[str]]:
    out = copy.deepcopy(base if base is not None else DEFAULT_DOWNLOAD_MIRRORS)
    for comp in DOWNLOAD_COMPONENTS:
        out.setdefault(comp, list(DEFAULT_DOWNLOAD_MIRRORS[comp]))
    if value is None:
        return out
    if not isinstance(value, dict):
        if strict:
            raise ValueError("镜像列表格式无效。")
        return out
    unknown = set(value) - set(DOWNLOAD_COMPONENTS)
    if unknown and strict:
        raise ValueError("包含未知组件镜像配置。")
    for comp in DOWNLOAD_COMPONENTS:
        if comp not in value:
            continue
        raw_list = value[comp]
        if raw_list is None:
            out[comp] = []
            continue
        if not isinstance(raw_list, list):
            if strict:
                raise ValueError(f"{comp} 镜像列表格式无效。")
            continue
        allowed = set(BUILTIN_MIRRORS_BY_COMPONENT[comp]) | {"custom"}
        cleaned: list[str] = []
        for entry in raw_list:
            if not isinstance(entry, str) or not entry.strip():
                if strict:
                    raise ValueError(f"{comp} 镜像项格式无效。")
                continue
            mid = entry.strip().lower()
            if mid not in allowed:
                if strict:
                    raise ValueError(f"{comp} 不支持镜像源。")
                continue
            if mid not in cleaned:
                cleaned.append(mid)
        out[comp] = cleaned
    return out


def normalize_download_custom_urls(
    value: Any,
    base: dict[str, str | None] | None = None,
    *,
    strict: bool = False,
) -> dict[str, str | None]:
    out = copy.deepcopy(base if base is not None else DEFAULT_DOWNLOAD_CUSTOM_URLS)
    for comp in DOWNLOAD_COMPONENTS:
        out.setdefault(comp, None)
    if value is None:
        return out
    if not isinstance(value, dict):
        if strict:
            raise ValueError("自定义镜像地址格式无效。")
        return out
    unknown = set(value) - set(DOWNLOAD_COMPONENTS)
    if unknown and strict:
        raise ValueError("包含未知组件的自定义下载地址。")
    for comp in DOWNLOAD_COMPONENTS:
        if comp not in value:
            continue
        raw_val = value[comp]
        try:
            out[comp] = validate_https_custom_url(raw_val)
        except ValueError:
            if strict:
                raise
            out[comp] = None
    return out


class AppSettings(BaseModel):
    gcam_root: str = Field(default_factory=_default_gcam_root)
    data_dir: str = Field(default_factory=_default_data_dir)
    rscript: str = ""
    java: str = ""
    llm_base_url: str = ""
    llm_model: str = ""
    llm_temperature: float = Field(default=0.2, ge=0, le=2)
    llm_max_tool_rounds: int = Field(default=4, ge=1, le=8)
    llm_max_rows: int = Field(default=80, ge=20, le=200)
    max_builds: int = 3
    max_runs_kept: int = 20
    theme: str = "light"
    language: str = "zh-CN"
    download_strategy: str = "auto"
    download_mirrors: dict[str, list[str]] = Field(
        default_factory=lambda: copy.deepcopy(DEFAULT_DOWNLOAD_MIRRORS)
    )
    download_custom_urls: dict[str, str | None] = Field(
        default_factory=lambda: copy.deepcopy(DEFAULT_DOWNLOAD_CUSTOM_URLS)
    )
    download_cache_dir: str = ""
    download_proxy: str = ""
    _unknown_fields: dict[str, Any] = PrivateAttr(default_factory=dict)
    _unknown_fields_path: str = PrivateAttr(default="")

    def resolved(self) -> "AppSettings":
        dumped = copy.deepcopy(self.model_dump())
        data = AppSettings(**dumped)
        data._unknown_fields = copy.deepcopy(self._unknown_fields)
        data._unknown_fields_path = self._unknown_fields_path

        # settings.json may come from another machine (source zip handed to a
        # colleague); re-detect tools/roots whose saved path is missing or invalid here.
        valid_r = is_valid_rscript_structural(data.rscript)
        data.rscript = valid_r if valid_r else detect_rscript()

        valid_java = is_valid_java_structural(data.java)
        data.java = valid_java if valid_java else detect_java()

        gcam = validate_gcam_root(data.gcam_root)
        data.gcam_root = gcam["root"] if gcam["usable"] else detect_gcam_root()

        data.download_proxy = mask_proxy_url(data.download_proxy)
        data.download_mirrors = normalize_download_mirrors(data.download_mirrors, strict=False)
        data.download_custom_urls = normalize_download_custom_urls(data.download_custom_urls, strict=False)
        if str(data.download_strategy or "").strip().lower() in DOWNLOAD_STRATEGIES:
            data.download_strategy = str(data.download_strategy).strip().lower()
        else:
            data.download_strategy = "auto"
        data.download_cache_dir = strip_tool_path(data.download_cache_dir)
        return data


def require_file(path: str | Path, label: str) -> Path:
    """Raise a readable error when a configured tool or model file is missing."""
    text = str(path or "").strip()
    file_path = Path(text) if text else None
    if file_path is None or not file_path.is_file():
        shown = text or "未设置"
        raise RuntimeError(f"找不到{label}：{shown}。请在「设置」页填写本机实际路径后保存。")
    return file_path


def settings_path() -> Path:
    data = Path(os.environ.get("GCAM_STUDIO_DATA_DIR", str(HOME / "data")))
    return data / "settings.json"


def _sanitize_loaded_raw(raw: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    known_keys = set(AppSettings.model_fields)
    unknown: dict[str, Any] = {}
    known: dict[str, Any] = {}
    migrated_proxy_secret: str | None = None

    for k, v in raw.items():
        if k in FORBIDDEN_DISK_SECRET_KEYS:
            continue
        if k not in known_keys:
            unknown[k] = copy.deepcopy(v)
            continue
        known[k] = copy.deepcopy(v)

    if "download_strategy" in known:
        strat = known["download_strategy"]
        if isinstance(strat, str) and strat.strip().lower() in DOWNLOAD_STRATEGIES:
            known["download_strategy"] = strat.strip().lower()
        else:
            known["download_strategy"] = "auto"

    if "download_mirrors" in known:
        known["download_mirrors"] = normalize_download_mirrors(known["download_mirrors"], strict=False)

    if "download_custom_urls" in known:
        known["download_custom_urls"] = normalize_download_custom_urls(known["download_custom_urls"], strict=False)

    if "download_cache_dir" in known:
        val = known["download_cache_dir"]
        known["download_cache_dir"] = strip_tool_path(val) if isinstance(val, str) else ""

    if "download_proxy" in known:
        val = known["download_proxy"]
        if isinstance(val, str) and val.strip():
            try:
                masked, userinfo = split_proxy_url(val)
                known["download_proxy"] = masked
                migrated_proxy_secret = userinfo
            except ValueError:
                known["download_proxy"] = mask_proxy_url(val)
        else:
            known["download_proxy"] = ""

    return known, unknown, migrated_proxy_secret


def load_settings() -> AppSettings:
    p = settings_path()
    if p.is_file():
        s: AppSettings | None = None
        migrated_proxy_secret: str | None = None
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                known, unknown, migrated_proxy_secret = _sanitize_loaded_raw(raw)
                s = AppSettings(**known).resolved()
                s._unknown_fields = unknown
                s._unknown_fields_path = _canonical_path(p)
        except Exception:
            s = None
        if s is not None:
            # A data_dir from another machine (e.g. G:\... absent here) would
            # crash PATHS.ensure(); fall back to the folder holding settings.json.
            if not Path(s.data_dir).is_dir():
                # In memory only: an unplugged drive must not rewrite the file.
                s.data_dir = str(p.parent)
                return s
            if migrated_proxy_secret:
                try:
                    from .services import local_secrets

                    local_secrets.set_proxy_secret(migrated_proxy_secret)
                    save_settings(s)
                except Exception:
                    pass
            return s
    s = AppSettings().resolved()
    save_settings(s)
    return s


def save_settings(s: AppSettings) -> None:
    with _SETTINGS_LOCK:
        p = settings_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        known_keys = set(AppSettings.model_fields)
        payload: dict[str, Any] = {}

        if p.is_file():
            try:
                existing = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(existing, dict):
                    for k, v in existing.items():
                        if k not in known_keys and k not in FORBIDDEN_DISK_SECRET_KEYS:
                            payload[k] = v
            except Exception:
                pass

        if s._unknown_fields and s._unknown_fields_path == _canonical_path(p):
            for k, v in s._unknown_fields.items():
                if k not in known_keys and k not in FORBIDDEN_DISK_SECRET_KEYS:
                    payload[k] = copy.deepcopy(v)

        dumped = s.model_dump()
        dumped["download_proxy"] = mask_proxy_url(dumped.get("download_proxy"))
        payload.update(dumped)

        text = json.dumps(payload, ensure_ascii=False, indent=2)
        tmp = p.with_name(f".{p.name}.{uuid.uuid4().hex}.tmp")
        try:
            with tmp.open("w", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
                stream.flush()
            os.replace(tmp, p)
        finally:
            tmp.unlink(missing_ok=True)


class Paths:
    """Convenience accessors bound to the current settings."""

    def __init__(self, settings: AppSettings):
        self.settings = settings
        self.root = Path(settings.gcam_root)
        self.data = Path(settings.data_dir)
        self.profiles = self.data / "profiles"
        self.cache = self.data / "cache"
        self.logs = self.data / "logs"

    def ensure(self) -> None:
        for p in (self.data, self.profiles, self.cache, self.logs):
            p.mkdir(parents=True, exist_ok=True)

    # Baseline locations -------------------------------------------------
    @property
    def gcamdata(self) -> Path:
        return self.root / "input" / "gcamdata"

    @property
    def extdata(self) -> Path:
        return self.gcamdata / "inst" / "extdata"

    @property
    def baseline_xml(self) -> Path:
        return self.gcamdata / "xml"

    @property
    def exe_dir(self) -> Path:
        return self.root / "exe"

    @property
    def gcam_exe(self) -> Path:
        return self.exe_dir / "gcam.exe"

    @property
    def model_interface_jar(self) -> Path:
        return self.root / "output" / "modelinterface" / "ModelInterface.jar"

    @property
    def main_queries(self) -> Path:
        return self.root / "output" / "queries" / "Main_queries.xml"

    @property
    def policy_dir(self) -> Path:
        return self.root / "input" / "policy"

    @property
    def extra_dir(self) -> Path:
        return self.root / "input" / "extra"

    @property
    def r_lib(self) -> Path:
        return HOME / "runtime" / "r-lib"


def env_for_tools(settings: AppSettings) -> dict[str, str]:
    """Environment for R / Java / gcam child processes."""
    env = os.environ.copy()
    if os.name == "nt":
        # Unix C.UTF-8 inherited from terminals is not a valid Windows R locale.
        # It makes existing packages under Unicode paths look missing.
        for key in list(env):
            if key.startswith("LC_") or key in ("LANG", "LANGUAGE"):
                env.pop(key)
        env["LC_ALL"] = "English_United States.utf8"
    apply_java_env(env, settings.java)
    rscript_text = normalize_rscript_path(settings.rscript)
    if rscript_text:
        rscript = Path(rscript_text)
        env["R_HOME"] = str(rscript.parents[2] if rscript.parent.name.lower() == "x64" else rscript.parent.parent)
    rlib = str(HOME / "runtime" / "r-lib")
    env["R_LIBS_USER"] = rlib
    env["R_LIBS"] = rlib
    env.setdefault("R_USER", str(HOME / "runtime"))
    return env


SETTINGS: AppSettings = load_settings()
PATHS: Paths = Paths(SETTINGS)
PATHS.ensure()

# GCAM (C++/Java) cannot reliably open paths containing Chinese characters.
# A SUBST drive is better than a junction: Java's File.getCanonicalPath() does not
# resolve SUBST mappings back to the Chinese real path.
MODEL_ALIAS = Path(os.environ.get("GCAM_STUDIO_MODEL_ALIAS", "R:/"))


def _needs_alias() -> bool:
    """Only Chinese/non-ASCII roots need the SUBST alias.

    On an ASCII root (for example D:\\GCAM_CHINA\\GCAM_TOOL) using the real path
    avoids application-control policies that do not resolve SUBST drives.
    """
    if os.environ.get("GCAM_STUDIO_FORCE_ALIAS") == "1":
        return True
    try:
        return any(ord(ch) > 127 for ch in str(PATHS.root))
    except Exception:
        return True


_ALIAS_CACHE: dict[str, Path] = {}


def _ensure_alias(root: Path, letters: list[str]) -> Path:
    import subprocess
    key = str(root.resolve()).casefold()
    cached = _ALIAS_CACHE.get(key)
    if cached:
        try:
            if os.path.samefile(cached, root):
                return cached
        except OSError:
            pass
    subst = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "subst.exe")
    for letter in dict.fromkeys(letters):
        candidate = Path(f"{letter.upper()}:/")
        if candidate.exists():
            try:
                if os.path.samefile(candidate, root):
                    _ALIAS_CACHE[key] = candidate
                    return candidate
            except OSError:
                pass
            continue
        proc = subprocess.run([subst, f"{letter.upper()}:", str(root)], capture_output=True, timeout=10,
                              creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            if proc.returncode == 0 and os.path.samefile(candidate, root):
                _ALIAS_CACHE[key] = candidate
                return candidate
        except OSError:
            pass
    raise RuntimeError(f"无法为中文目录建立英文盘符：{root}。请使用纯英文目录，或释放盘符 {', '.join(letters)}。")


def ensure_model_alias() -> None:
    if os.name == "nt" and _needs_alias() and PATHS.root.is_dir():
        globals()["MODEL_ALIAS"] = _ensure_alias(PATHS.root, [MODEL_ALIAS.drive.rstrip(":") or "R", "S", "T", "U"])


def alias_path(path: str | Path) -> Path:
    """Validate aliases against the current roots, including a separate data root."""
    p = Path(path).resolve()
    if os.name != "nt":
        return p
    for root, letters in ((PATHS.root, ["R", "S", "T", "U"]), (PATHS.data, ["V", "W", "X", "Y", "Z"])):
        if p.is_relative_to(root.resolve()) and (any(ord(ch) > 127 for ch in str(root)) or
                (root == PATHS.root and os.environ.get("GCAM_STUDIO_FORCE_ALIAS") == "1")):
            if not root.is_dir():
                raise RuntimeError(f"目录不存在：{root}")
            alias = _ensure_alias(root, letters)
            return alias / p.relative_to(root.resolve())
    if any(ord(ch) > 127 for ch in str(p)):
        raise RuntimeError(f"工具输入文件需要英文路径：{p}。请将该文件放入模型或 Studio 数据目录。")
    return p


def chat_template_file() -> Path:
    return PATHS.data / "chat" / "template.txt"


def llm_api_key() -> str:
    from .services.local_secrets import get_llm_key

    return get_llm_key()
