"""Safe R 4.4.0 user-scoped installation and renv.lock binary package restoration."""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
import uuid
import zipfile
from collections import deque
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import unquote, urlsplit, urlunsplit

from .. import config as _config
from . import jobs, runtime_probe, storage_safety
from .download_trust import DownloadError
from .processes import JobCancelled, terminate_tree

R_CRAN_OFFICIAL_ROOT = "https://cloud.r-project.org"
R_CRAN_MIRRORS: dict[str, str] = {
    "official": R_CRAN_OFFICIAL_ROOT,
    "tuna": "https://mirrors.tuna.tsinghua.edu.cn/CRAN",
    "ustc": "https://mirrors.ustc.edu.cn/CRAN",
}

BINARY_UNAVAILABLE_MSG = "没有匹配的 Windows 二进制包，编译该包可能需要 Rtools44"

BASE_R_PACKAGES = frozenset({
    "R",
    "base",
    "compiler",
    "datasets",
    "grDevices",
    "graphics",
    "grid",
    "methods",
    "parallel",
    "splines",
    "stats",
    "stats4",
    "tcltk",
    "tools",
    "utils",
})

_PKG_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9.]*$")
_PKG_VER_RE = re.compile(r"^[0-9]+(?:[.-][0-9]+)*$")
_SHA_HEX_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_WIN_RESERVED_RE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.IGNORECASE)
_URL_RE = re.compile(r"(https?|socks5h?)://[^\s\"'<>()]+", re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\"'<>|\r\n]+|\\\\[^\"'<>|\r\n]+")
_POSIX_USER_PATH_RE = re.compile(r"(?<!\w)/(?:Users|home|tmp)/[^\"'<>|\r\n]+")
_AUTH_HDR_RE = re.compile(
    r"(?i)\b(authorization|proxy-authorization|x-api-key)\s*[:=]\s*(?:bearer\s+)?[^\s,;\"']+(?:\s+[^\s,;\"']+)?"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{6,}")
_SECRET_KV_RE = re.compile(
    r"(?i)\b(api_key|apikey|token|secret|password|passwd|pwd|proxy_pass)\s*[:=]\s*[\"']?([^\s\"',;}{]+)[\"']?"
)
_PROXY_CREDS_RE = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)([^/@\s]+@)")

_MAX_LOCKFILE_BYTES = 20 * 1024 * 1024
_MAX_INDEX_BYTES = 32 * 1024 * 1024
_MAX_PKG_ZIP_BYTES = 256 * 1024 * 1024
_MAX_ZIP_ENTRIES = 20000
_MAX_ZIP_UNCOMPRESSED_BYTES = 512 * 1024 * 1024

_WIN_BINARY_INSTALL_R = (
    "args <- commandArgs(trailingOnly = TRUE); "
    'utils::install.packages(args[[1L]], lib = args[[2L]], repos = NULL, type = "win.binary", quiet = FALSE)'
)


def _strip_url_sensitive(raw_url: str) -> str:
    try:
        parts = urlsplit(raw_url)
        port = parts.port
    except ValueError:
        return "<URL>"
    host = parts.hostname or ""
    if not host:
        return "<URL>"
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urlunsplit((parts.scheme.lower(), netloc, parts.path or "", "", ""))


def redact_sensitive(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub URL credentials/query strings, bearer tokens, API keys, and proxy secrets."""
    out = str(text or "")
    if not out:
        return ""
    out = _URL_RE.sub(lambda m: _strip_url_sensitive(m.group(0)), out)
    out = _PROXY_CREDS_RE.sub(r"\1", out)
    for secret in extra_secrets:
        if secret and len(secret) >= 3:
            out = out.replace(secret, "<redacted>")
    env_key = os.environ.get("GCAM_STUDIO_LLM_API_KEY", "").strip()
    if env_key:
        out = out.replace(env_key, "<redacted>")
    out = _AUTH_HDR_RE.sub(r"\1: <redacted>", out)
    out = _BEARER_RE.sub("Bearer <redacted>", out)
    out = _SECRET_KV_RE.sub(r"\1=<redacted>", out)
    return out


def sanitize_text_for_lan(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub secrets AND local filesystem paths/user directories for LAN output."""
    out = redact_sensitive(text, extra_secrets=extra_secrets)
    out = _URL_RE.sub("<本机地址>", out)
    out = _WIN_PATH_RE.sub("<本机路径>", out)
    out = _POSIX_USER_PATH_RE.sub("<本机路径>", out)
    return out


def resolve_proxy_url(settings: Any = None) -> str | None:
    """Use the same explicit proxy resolver as the artifact transport."""
    from .download_engine import effective_proxy_url

    return effective_proxy_url(settings)


def proxy_secret_tokens(settings: Any = None) -> list[str]:
    """Extract raw proxy URL and embedded user/password tokens for redaction."""
    tokens: list[str] = []
    candidates = [getattr(settings, "download_proxy", None)]
    try:
        candidates.append(resolve_proxy_url(settings))
    except DownloadError:
        # The engine reports invalid or unreadable proxy configuration at admission.
        pass
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        tokens.append(candidate.strip())
        try:
            parsed = urlsplit(candidate.strip())
        except ValueError:
            continue
        if parsed.username:
            tokens.extend((parsed.username, unquote(parsed.username)))
        if parsed.password:
            tokens.extend((parsed.password, unquote(parsed.password)))
    return sorted(set(tokens), key=len, reverse=True)


def r_library_dir(rscript: Path, *, home: Path | None = None) -> Path:
    """Keep restored packages private to the selected R installation."""
    r_root = r_home_for_script(rscript)
    key = hashlib.sha256(os.path.normcase(str(r_root.resolve())).encode("utf-8")).hexdigest()[:20]
    return (Path(home) if home is not None else _config.HOME) / "runtime" / "r-libs" / key


def r_home_for_script(rscript: Path) -> Path:
    return rscript.parents[2] if rscript.parent.name.lower() == "x64" else rscript.parent.parent


def select_r_library(settings: Any, *, home: Path | None = None) -> tuple[Path, bool]:
    """Return (effective library, restored_selected) for the explicitly configured Rscript."""
    rscript_text = _config.normalize_rscript_path(getattr(settings, "rscript", ""))
    if rscript_text:
        try:
            restored = r_library_dir(Path(rscript_text), home=home)
            if storage_safety.check_ancestors_no_reparse(restored)[0] and restored.is_dir():
                return restored, True
        except (OSError, IndexError):
            pass
    base_home = Path(home) if home is not None else _config.HOME
    return base_home / "runtime" / "r-lib", False


def r_library_env(
    settings: Any,
    env: dict[str, str] | None = None,
    *,
    home: Path | None = None,
) -> tuple[dict[str, str], Path, bool]:
    """Return (child env, effective library, restored_selected), leaving env intact on legacy fallback."""
    child_env = dict(env) if env is not None else _config.env_for_tools(settings)
    library, restored = select_r_library(settings, home=home)
    if restored:
        child_env.update(R_LIBS=str(library), R_LIBS_USER=str(library), R_LIBS_SITE="")
    return child_env, library, restored


def _require_clean_path(path: Path) -> None:
    if not storage_safety.check_ancestors_no_reparse(path)[0]:
        raise DownloadError(400, "invalid_target", "目标目录包含链接或重解析点，无法安全安装。")


def _check_empty_install_target(path: Path) -> None:
    _require_clean_path(path)
    if path.exists():
        if not path.is_dir():
            raise DownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。")
        if any(path.iterdir()):
            raise DownloadError(409, "target_not_empty", "目标目录非空，请选择空目录。")


def detect_installed_rscript(target_dir: Path) -> Path | None:
    """Locate Rscript.exe inside an installed R root directory."""
    for rel in (Path("bin") / "Rscript.exe", Path("bin") / "x64" / "Rscript.exe"):
        candidate = target_dir / rel
        if candidate.is_file():
            return candidate
    return None


def _isolated_r_env(r_home: Path, lib_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    if os.name == "nt":
        for key in list(env):
            if key.startswith("LC_") or key in ("LANG", "LANGUAGE"):
                env.pop(key, None)
        env["LC_ALL"] = "English_United States.utf8"
    for proxy_key in list(env):
        if proxy_key.lower() in {
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "no_proxy",
            "r_profile",
            "r_profile_user",
            "r_environ",
            "r_environ_user",
        }:
            env.pop(proxy_key, None)
    env["R_HOME"] = str(r_home)
    env["R_LIBS"] = str(lib_dir)
    env["R_LIBS_USER"] = str(lib_dir)
    env["R_LIBS_SITE"] = ""
    env["R_PROFILE_USER"] = ""
    env["R_ENVIRON_USER"] = ""
    env["R_USER"] = str(lib_dir.parent)
    return env


def validate_rscript(
    rscript: Path,
    *,
    expected_version: str | None = None,
    lib_dir: Path | None = None,
    runner: Callable[..., Any] | None = None,
    require_pe_x64: bool = True,
) -> dict[str, Any]:
    """Validate that an installed Rscript binary is executable, x64 PE, and matches expected version."""
    if not rscript.is_file():
        raise RuntimeError("未找到安装后的 Rscript.exe。")
    pe = runtime_probe.inspect_pe(rscript)
    if pe["valid"]:
        if not pe["is_x64"]:
            raise RuntimeError("安装的 Rscript 不是 64 位 (x64) 可执行文件。")
    elif require_pe_x64:
        raise RuntimeError(f"Rscript 可执行文件格式无效：{pe.get('error') or '非有效 PE 文件'}")

    r_home = rscript.parents[2] if rscript.parent.name.lower() == "x64" else rscript.parent.parent
    isolated = lib_dir or (r_home.parent / ".empty-probe-lib")
    probe = runtime_probe.probe_r_candidate(
        rscript,
        recommended=expected_version,
        check_packages=False,
        base_env=_isolated_r_env(r_home, isolated),
        runner=runner,
        timeout=15.0,
    )
    if not probe.get("usable"):
        raise RuntimeError(f"Rscript 启动校验失败：{probe.get('message') or '无法运行'}")
    actual_ver = probe.get("version")
    if expected_version:
        if actual_ver != expected_version:
            raise DownloadError(
                500, "install_failed",
                f"R 版本校验不匹配：期望 {expected_version}，实际 {actual_ver or '未知'}。",
            )
    return probe


def safe_rmtree(path: Path, *, retries: int = 4, delay: float = 0.08) -> str | None:
    """Delete a staging directory with brief retries, returning a sanitized warning on failure."""
    if not storage_safety.check_ancestors_no_reparse(path)[0]:
        return "临时目录路径已变化，未执行清理。"
    if not path.exists():
        return None
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            shutil.rmtree(path)
            return None
        except FileNotFoundError:
            return None
        except OSError as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(delay)
    return f"临时目录清理未完成（{type(last_exc).__name__}）"


def install_r_installer(
    installer_path: Path,
    target_dir: Path,
    *,
    job: jobs.Job,
    expected_version: str = "4.4.0",
    runner: Callable[..., Any] | None = None,
    probe_runner: Callable[..., Any] | None = None,
    require_pe_x64: bool = True,
    timeout: float = 600.0,
) -> tuple[Path, Path, dict[str, Any]]:
    """Run R Windows installer under user-owned staging, validate Rscript, and swap atomically."""
    job.check_cancelled()
    if not installer_path.is_file():
        raise RuntimeError("R 安装程序文件不存在。")

    _check_empty_install_target(target_dir)
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    _require_clean_path(target_dir.parent)
    staging_root = target_dir.parent / f".rs-{uuid.uuid4().hex[:8]}"
    staging_dir = staging_root / "app"
    staging_root.mkdir()

    removed_empty_target = False
    staged_identity = None
    try:
        cmd = [
            str(installer_path),
            "/CURRENTUSER",
            "/VERYSILENT",
            "/SUPPRESSMSGBOXES",
            "/NORESTART",
            "/NOICONS",
            f"/DIR={staging_dir}",
        ]
        job.set_download_progress(phase="installing")
        job.log("正在以当前用户模式静默安装 R 4.4.0…")

        if runner is not None:
            proc = runner(cmd, staging_dir=staging_dir, job=job, timeout=timeout)
            if isinstance(proc, int):
                returncode = proc
            else:
                returncode = int(getattr(proc, "returncode", 0))
        else:
            creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            proc = subprocess.Popen(
                cmd,
                cwd=str(staging_root),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            try:
                job.register_process(proc)
                returncode = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError("R 安装程序执行超时。") from exc
            finally:
                if proc.poll() is None:
                    terminate_tree(proc)
                    proc.wait(timeout=10)
                if job.process is proc:
                    job.process = None

        job.check_cancelled()
        if returncode != 0:
            raise RuntimeError(f"R 安装程序退出异常（退出码 {returncode}）。")

        staged_rscript = detect_installed_rscript(staging_dir)
        if staged_rscript is None:
            raise RuntimeError("R 安装完成后未找到 Rscript.exe。")

        _require_clean_path(staged_rscript)
        validate_rscript(
            staged_rscript,
            expected_version=expected_version,
            runner=probe_runner,
            require_pe_x64=require_pe_x64,
        )
        job.check_cancelled()

        _check_empty_install_target(target_dir)
        if target_dir.exists():
            target_dir.rmdir()
            removed_empty_target = True

        staged_identity = staging_dir.stat()
        os.rename(staging_dir, target_dir)
        final_rscript = target_dir / staged_rscript.relative_to(staging_dir)
        _require_clean_path(final_rscript)
        probe = validate_rscript(
            final_rscript,
            expected_version=expected_version,
            runner=probe_runner,
            require_pe_x64=require_pe_x64,
        )
        job.check_cancelled()
        return target_dir, final_rscript, probe
    except Exception:
        try:
            _require_clean_path(target_dir)
            if staged_identity is not None and target_dir.is_dir() and os.path.samestat(staged_identity, target_dir.stat()):
                _require_clean_path(staging_dir)
                os.rename(target_dir, staging_dir)
            if removed_empty_target:
                target_dir.mkdir(exist_ok=True)
        except (OSError, DownloadError):
            warning = "无法安全回滚 R 安装目标目录。"
            job.log(warning)
            job.set_download_progress(cleanup_warnings=[*((job.download or {}).get("cleanup_warnings") or []), warning])
        raise
    finally:
        warn = safe_rmtree(staging_root)
        if warn:
            job.log(f"清理警告：{warn}")
            existing = list((job.download or {}).get("cleanup_warnings") or [])
            existing.append(warn)
            job.set_download_progress(cleanup_warnings=existing)


def parse_renv_lock(
    lock_path: Path,
    *,
    expected_r_major_minor: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Strictly parse a renv.lock JSON file without executing any user code."""
    if not lock_path.is_file():
        return {
            "status": "lockfile_missing",
            "r_version": None,
            "repositories": [],
            "packages": {},
            "message": "未找到模型 renv.lock，无法恢复 R 依赖包。",
        }
    try:
        st = lock_path.stat()
    except OSError as exc:
        return {
            "status": "lockfile_invalid",
            "r_version": None,
            "repositories": [],
            "packages": {},
            "message": f"无法读取 renv.lock：{exc}",
        }
    if st.st_size > _MAX_LOCKFILE_BYTES:
        return {
            "status": "lockfile_invalid",
            "r_version": None,
            "repositories": [],
            "packages": {},
            "message": "renv.lock 文件过大，已拒绝解析。",
        }
    try:
        raw = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {
            "status": "lockfile_invalid",
            "r_version": None,
            "repositories": [],
            "packages": {},
            "message": f"renv.lock 格式无效：{exc}",
        }
    if not isinstance(raw, dict):
        return {
            "status": "lockfile_invalid",
            "r_version": None,
            "repositories": [],
            "packages": {},
            "message": "renv.lock 根节点必须为对象。",
        }

    r_sec = raw.get("R")
    r_ver = r_sec.get("Version") if isinstance(r_sec, dict) else None
    r_tuple = runtime_probe.parse_version_tuple(r_ver) if isinstance(r_ver, str) else None
    if r_tuple is None:
        return {
            "status": "lockfile_invalid",
            "r_version": None,
            "repositories": [],
            "packages": {},
            "message": "renv.lock 缺少有效的 R.Version。",
        }
    if expected_r_major_minor is not None and r_tuple != expected_r_major_minor:
        return {
            "status": "r_version_incompatible",
            "r_version": str(r_ver).strip(),
            "repositories": [],
            "packages": {},
            "message": (
                f"renv.lock 锁定 R {r_ver}，与当前恢复目标 R "
                f"{expected_r_major_minor[0]}.{expected_r_major_minor[1]} 不兼容。"
            ),
        }

    repos_out: list[dict[str, str]] = []
    raw_repos = r_sec.get("Repositories") if isinstance(r_sec, dict) else None
    if isinstance(raw_repos, list):
        for item in raw_repos:
            if not isinstance(item, dict):
                continue
            r_name = str(item.get("Name") or "").strip()
            r_url = str(item.get("URL") or "").strip()
            if r_name and r_url and _is_allowed_repo_url(r_url):
                repos_out.append({"name": r_name, "url": r_url.rstrip("/")})

    raw_pkgs = raw.get("Packages")
    if not isinstance(raw_pkgs, dict):
        return {
            "status": "lockfile_invalid",
            "r_version": str(r_ver).strip(),
            "repositories": repos_out,
            "packages": {},
            "message": "renv.lock 缺少 Packages 映射。",
        }

    validated: dict[str, dict[str, Any]] = {}
    for key, entry in raw_pkgs.items():
        if not isinstance(key, str) or not _PKG_NAME_RE.match(key) or not isinstance(entry, dict):
            return {
                "status": "lockfile_invalid",
                "r_version": str(r_ver).strip(),
                "repositories": repos_out,
                "packages": {},
                "message": "renv.lock 包含非法的包名或条目格式，已拒绝执行。",
            }
        pkg_field = entry.get("Package", key)
        if not isinstance(pkg_field, str) or pkg_field != key:
            return {
                "status": "lockfile_invalid",
                "r_version": str(r_ver).strip(),
                "repositories": repos_out,
                "packages": {},
                "message": f"renv.lock 包声明不一致：{key}",
            }
        version = entry.get("Version")
        if not isinstance(version, str) or not _PKG_VER_RE.match(version):
            return {
                "status": "lockfile_invalid",
                "r_version": str(r_ver).strip(),
                "repositories": repos_out,
                "packages": {},
                "message": f"renv.lock 包 {key} 的版本号无效。",
            }
        reqs_raw = entry.get("Requirements") or []
        if not isinstance(reqs_raw, list):
            return {
                "status": "lockfile_invalid",
                "r_version": str(r_ver).strip(),
                "repositories": repos_out,
                "packages": {},
                "message": f"renv.lock 包 {key} 的依赖格式无效。",
            }
        reqs: list[str] = []
        for req in reqs_raw:
            if not isinstance(req, str) or not _PKG_NAME_RE.match(req):
                return {
                    "status": "lockfile_invalid",
                    "r_version": str(r_ver).strip(),
                    "repositories": repos_out,
                    "packages": {},
                    "message": f"renv.lock 包 {key} 包含非法依赖名。",
                }
            reqs.append(req)
        validated[key] = {
            "Package": key,
            "Version": version,
            "Source": str(entry.get("Source") or "Repository").strip(),
            "Repository": str(entry.get("Repository") or "").strip(),
            "Requirements": reqs,
            "Hash": str(entry.get("Hash") or "").strip(),
            "RemoteType": str(entry.get("RemoteType") or "").strip(),
            "RemoteHost": str(entry.get("RemoteHost") or "").strip(),
            "RemoteUsername": str(entry.get("RemoteUsername") or "").strip(),
            "RemoteRepo": str(entry.get("RemoteRepo") or "").strip(),
            "RemoteRef": str(entry.get("RemoteRef") or "").strip(),
            "RemoteSha": str(entry.get("RemoteSha") or "").strip(),
            "RemoteUrl": str(entry.get("RemoteUrl") or "").strip(),
        }

    return {
        "status": "ok",
        "r_version": str(r_ver).strip(),
        "repositories": repos_out,
        "packages": validated,
        "message": "",
    }


def topological_package_order(packages: dict[str, dict[str, Any]]) -> list[str]:
    """Return dependency-first installation order with deterministic alphabetical tie-breaking."""
    indegree: dict[str, int] = {name: 0 for name in packages}
    dependents: dict[str, list[str]] = {name: [] for name in packages}
    for name, meta in packages.items():
        seen_deps: set[str] = set()
        for req in meta.get("Requirements") or ():
            if req in packages and req != name and req not in seen_deps:
                seen_deps.add(req)
                indegree[name] += 1
                dependents[req].append(name)

    ready = sorted(name for name, deg in indegree.items() if deg == 0)
    queue: deque[str] = deque(ready)
    ordered: list[str] = []
    visited: set[str] = set()

    while len(ordered) < len(packages):
        if not queue:
            remaining = sorted(name for name in packages if name not in visited)
            if not remaining:
                break
            queue.append(remaining[0])
        current = queue.popleft()
        if current in visited:
            continue
        visited.add(current)
        ordered.append(current)
        newly_ready: list[str] = []
        for dep in dependents[current]:
            indegree[dep] -= 1
            if indegree[dep] <= 0 and dep not in visited:
                newly_ready.append(dep)
        if newly_ready:
            merged = sorted(set(queue) | set(newly_ready))
            queue = deque(merged)
    return ordered


def parse_dcf_stanzas(text: str) -> list[dict[str, str]]:
    """Parse CRAN PACKAGES or DESCRIPTION DCF format cleanly."""
    stanzas: list[dict[str, str]] = []
    current: dict[str, str] = {}
    last_key: str | None = None
    for raw_line in (text or "").splitlines():
        line = raw_line.rstrip("\r\n")
        if not line.strip():
            if current:
                stanzas.append(current)
                current = {}
                last_key = None
            continue
        if line[0].isspace() and last_key is not None:
            current[last_key] = f"{current[last_key]} {line.strip()}".strip()
            continue
        if ":" in line:
            key, val = line.split(":", 1)
            k = key.strip()
            current[k] = val.strip()
            last_key = k
    if current:
        stanzas.append(current)
    return stanzas


def parse_cran_packages_dcf(text: str) -> dict[str, dict[str, dict[str, str]]]:
    """Return {Package: {Version: stanza}} from a CRAN PACKAGES index."""
    index: dict[str, dict[str, dict[str, str]]] = {}
    for stanza in parse_dcf_stanzas(text):
        pkg = stanza.get("Package", "").strip()
        ver = stanza.get("Version", "").strip()
        if pkg and ver:
            index.setdefault(pkg, {})[ver] = stanza
    return index


def _read_description(lib_dir: Path, pkg_name: str) -> dict[str, str] | None:
    pkg_dir = lib_dir / pkg_name
    desc = pkg_dir / "DESCRIPTION"
    try:
        if pkg_dir.is_symlink() or desc.is_symlink() or not desc.is_file():
            return None
        stanzas = parse_dcf_stanzas(desc.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    return stanzas[0] if stanzas else None


def _is_package_present(
    pkg_name: str,
    meta: dict[str, Any],
    *,
    isolated_lib: Path,
    r_base_lib: Path | None,
) -> bool:
    expected_ver = meta["Version"]
    expected_sha = (meta.get("RemoteSha") or "").strip().lower()
    search_libs = [isolated_lib]
    if r_base_lib is not None and r_base_lib.is_dir():
        search_libs.append(r_base_lib)
    for lib in search_libs:
        desc = _read_description(lib, pkg_name)
        if not desc:
            continue
        if desc.get("Package") != pkg_name or desc.get("Version") != expected_ver:
            continue
        if expected_sha:
            actual_sha = (desc.get("RemoteSha") or desc.get("GithubSHA1") or "").strip().lower()
            if actual_sha != expected_sha:
                continue
        return True
    return False


def _is_allowed_repo_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme == "https" and host:
        return True
    if scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return True
    return False


def resolve_cran_repos(settings: Any, lock_info: dict[str, Any] | None = None) -> list[tuple[str, str]]:
    """Resolve ordered [(source_id, repo_root_url)] honoring strategy and configured mirrors."""
    strategy = str(getattr(settings, "download_strategy", "auto") or "auto").strip().lower()
    mirrors_cfg = getattr(settings, "download_mirrors", None) or {}
    r_mirrors_raw = mirrors_cfg.get("r", []) if isinstance(mirrors_cfg, dict) else []
    r_mirrors = [str(m).strip().lower() for m in r_mirrors_raw if isinstance(m, str) and m.strip()]

    candidates: list[str] = []
    if strategy == "official":
        candidates = ["official"]
    elif strategy == "mirror":
        candidates = [m for m in r_mirrors if m in R_CRAN_MIRRORS and m != "official"]
    else:
        candidates = ["official", *[m for m in r_mirrors if m in R_CRAN_MIRRORS and m != "official"]]

    ordered: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    for cid in candidates:
        if cid in seen_ids:
            continue
        seen_ids.add(cid)
        ordered.append((cid, R_CRAN_MIRRORS[cid].rstrip("/")))
    return ordered


def _build_opener(proxy_url: str | None) -> urllib.request.OpenerDirector:
    if proxy_url:
        handler = urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    else:
        handler = urllib.request.ProxyHandler({})
    return urllib.request.build_opener(handler)


def _default_fetch_bytes(
    url: str,
    *,
    proxy_url: str | None,
    timeout: float = 15.0,
    max_bytes: int = _MAX_INDEX_BYTES,
) -> bytes:
    if not _is_allowed_repo_url(url):
        raise ValueError("不允许非 HTTPS 仓库地址。")
    opener = _build_opener(proxy_url)
    req = urllib.request.Request(url, headers={"User-Agent": "GCAM-Studio/0.2.0"})
    with opener.open(req, timeout=timeout) as resp:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("仓库索引响应超过安全限制。")
            chunks.append(chunk)
        return b"".join(chunks)


def _default_download_to_part(
    url: str,
    part_path: Path,
    *,
    proxy_url: str | None,
    job: jobs.Job | None,
    timeout: float = 30.0,
    max_bytes: int = _MAX_PKG_ZIP_BYTES,
) -> None:
    if not _is_allowed_repo_url(url):
        raise ValueError("不允许非 HTTPS 包下载地址。")
    opener = _build_opener(proxy_url)
    req = urllib.request.Request(url, headers={"User-Agent": "GCAM-Studio/0.2.0"})
    part_path.parent.mkdir(parents=True, exist_ok=True)
    with opener.open(req, timeout=timeout) as resp, part_path.open("wb") as out:
        total = 0
        while True:
            if job is not None:
                job.check_cancelled()
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("依赖包压缩文件超过大小限制。")
            out.write(chunk)


def verify_windows_binary_zip(zip_path: Path, pkg_name: str, expected_version: str) -> None:
    """Validate zip path safety and exact DESCRIPTION Package/Version inside a Windows binary .zip."""
    if not zip_path.is_file():
        raise ValueError("二进制包文件不存在。")
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if not infos or len(infos) > _MAX_ZIP_ENTRIES:
            raise ValueError("二进制包内文件数量异常。")
        total_unpacked = 0
        found_desc = False
        for info in infos:
            name = info.filename
            if not name or name.startswith(("/", "\\")) or "\x00" in name or ":" in name or "\\" in name:
                raise ValueError("二进制包包含非法路径。")
            parts = name.rstrip("/").split("/")
            if any(p in ("", ".", "..") or p.endswith((" ", ".")) or _WIN_RESERVED_RE.match(p) for p in parts if p):
                if name.endswith("/") and parts == [""]:
                    continue
                raise ValueError("二进制包包含不安全路径名。")
            mode = (info.external_attr >> 16) & 0xFFFF
            if (mode & 0o170000) == 0o120000:
                raise ValueError("二进制包包含禁止的符号链接。")
            total_unpacked += max(0, info.file_size)
            if total_unpacked > _MAX_ZIP_UNCOMPRESSED_BYTES:
                raise ValueError("二进制包展开体积超出限制。")
            if parts[0] != pkg_name:
                raise ValueError(f"二进制包目录结构与包名 {pkg_name} 不符。")
            if name == f"{pkg_name}/DESCRIPTION" and not info.is_dir():
                desc_bytes = zf.read(info)
                stanzas = parse_dcf_stanzas(desc_bytes.decode("utf-8", errors="replace"))
                if not stanzas:
                    raise ValueError("二进制包 DESCRIPTION 为空。")
                desc = stanzas[0]
                if desc.get("Package") != pkg_name or desc.get("Version") != expected_version:
                    raise ValueError(
                        f"二进制包版本不匹配：期望 {pkg_name}=={expected_version}，"
                        f"实际 {desc.get('Package')}=={desc.get('Version')}"
                    )
                found_desc = True
        if not found_desc:
            raise ValueError(f"二进制包缺少 {pkg_name}/DESCRIPTION。")


def _install_binary_zip_with_r(
    rscript: Path,
    r_home: Path,
    zip_path: Path,
    lib_dir: Path,
    cwd_dir: Path,
    *,
    job: jobs.Job | None,
    timeout: float = 120.0,
) -> None:
    cmd = [str(rscript), "--vanilla", "-e", _WIN_BINARY_INSTALL_R, str(zip_path), str(lib_dir)]
    env = _isolated_r_env(r_home, lib_dir)
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd_dir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )
    if job is not None:
        job.register_process(proc)
    try:
        proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        terminate_tree(proc)
        raise TimeoutError("R 包安装超时。")
    finally:
        if job is not None and job.process is proc:
            job.process = None
    if job is not None:
        job.check_cancelled()
    if proc.returncode != 0:
        raise RuntimeError(f"二进制包安装失败（退出码 {proc.returncode}）。")


def _validate_external_source(meta: dict[str, Any]) -> tuple[bool, str, str]:
    """Validate whether an external/GitHub package in renv.lock has verifiable pinned metadata."""
    source = (meta.get("Source") or "").strip()
    low = source.lower()
    if low == "github" or (meta.get("RemoteType") or "").lower() == "github":
        host = (meta.get("RemoteHost") or "api.github.com").strip().lower()
        user = (meta.get("RemoteUsername") or "").strip()
        repo = (meta.get("RemoteRepo") or "").strip()
        sha = (meta.get("RemoteSha") or "").strip()
        if host not in ("api.github.com", "github.com") or not user or not repo or not _SHA_HEX_RE.match(sha):
            return False, "untrusted_source", "GitHub 外部包缺少可信来源或锁定提交校验信息，已跳过安装。"
        return True, "binary_unavailable", BINARY_UNAVAILABLE_MSG

    if low in ("gitlab", "bitbucket", "git", "url", "local", "bioconductor"):
        remote_url = (meta.get("RemoteUrl") or "").strip()
        sha = (meta.get("RemoteSha") or "").strip()
        if low == "local" or not remote_url or not _is_allowed_repo_url(remote_url) or not _SHA_HEX_RE.match(sha):
            return False, "untrusted_source", "外部包无可信 HTTPS 来源或锁定校验信息，无法核对锁定版本。"
        return True, "binary_unavailable", BINARY_UNAVAILABLE_MSG

    return False, "untrusted_source", f"外部包来源 {source or 'unknown'} 无法核对锁定版本，已跳过安装。"


def _md5_file(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def restore_r_packages(
    rscript: Path,
    gcam_root: Path,
    *,
    r_version: str | None = None,
    settings: Any = None,
    job: jobs.Job | None = None,
    home: Path | None = None,
    lib_dir: Path | None = None,
    index_fetcher: Callable[[str, str | None], bytes] | None = None,
    archive_downloader: Callable[[str, Path, str | None, jobs.Job | None], None] | None = None,
    package_installer: Callable[[Path, Path, Path, Path, Path, jobs.Job | None], None] | None = None,
    progress_base: float = 0.65,
    progress_span: float = 0.30,
) -> dict[str, Any]:
    """Restore pinned packages from <gcam_root>/input/gcamdata/renv.lock into an isolated R library.

    Never executes user lockfile commands or unapproved source/Rtools builds.
    """
    s = settings if settings is not None else _config.SETTINGS
    proxy_url = resolve_proxy_url(s)

    r_home = rscript.parents[2] if rscript.parent.name.lower() == "x64" else rscript.parent.parent
    r_base_lib = r_home / "library"
    actual_mm = runtime_probe.parse_version_tuple(r_version)
    target_lib = Path(lib_dir) if lib_dir is not None else r_library_dir(rscript, home=home)

    lock_path = runtime_probe.active_lockfile_path(gcam_root)
    if lock_path is None:
        return {
            "outcome": "partial",
            "lock_status": "lockfile_missing",
            "library_dir": str(target_lib),
            "requested": 0,
            "installed": 0,
            "already_present": 0,
            "failed": [],
            "skipped": 0,
            "installed_packages": [],
            "missing_packages": [],
            "outcomes": {},
            "message": "未配置 GCAM 模型根目录，无法读取 renv.lock 恢复 R 依赖包。",
        }

    lock_info = parse_renv_lock(lock_path, expected_r_major_minor=actual_mm)
    if lock_info["status"] != "ok":
        return {
            "outcome": "partial",
            "lock_status": lock_info["status"],
            "library_dir": str(target_lib),
            "requested": 0,
            "installed": 0,
            "already_present": 0,
            "failed": [],
            "skipped": 0,
            "installed_packages": [],
            "missing_packages": [],
            "outcomes": {},
            "message": lock_info["message"],
        }

    packages: dict[str, dict[str, Any]] = lock_info["packages"]
    total = len(packages)
    _require_clean_path(target_lib)
    if total == 0:
        target_lib.mkdir(parents=True, exist_ok=True)
        return {
            "outcome": "complete",
            "lock_status": "ok",
            "library_dir": str(target_lib),
            "requested": 0,
            "installed": 0,
            "already_present": 0,
            "failed": [],
            "skipped": 0,
            "installed_packages": [],
            "missing_packages": [],
            "outcomes": {},
            "message": "renv.lock 未列出需要恢复的 R 包。",
        }

    target_lib.mkdir(parents=True, exist_ok=True)
    pkg_staging_dir = target_lib.parent / f".pkg-stage-{uuid.uuid4().hex[:8]}"
    pkg_staging_dir.mkdir()

    mm_str = f"{actual_mm[0]}.{actual_mm[1]}" if actual_mm is not None else "4.4"
    repos = resolve_cran_repos(s, lock_info)
    fetch_fn = index_fetcher or (lambda url, pxy: _default_fetch_bytes(url, proxy_url=pxy))
    download_fn = archive_downloader or (
        lambda url, part, pxy, j: _default_download_to_part(url, part, proxy_url=pxy, job=j)
    )
    install_fn = package_installer or (
        lambda rs, rh, zp, ld, cd, j: _install_binary_zip_with_r(rs, rh, zp, ld, cd, job=j)
    )

    repo_indexes: list[tuple[str, str, dict[str, dict[str, dict[str, str]]]]] = []
    indexes_fetched = False
    index_errors = 0

    def _ensure_indexes() -> None:
        nonlocal indexes_fetched, index_errors
        if indexes_fetched:
            return
        indexes_fetched = True
        for source_id, root_url in repos:
            if job is not None:
                job.check_cancelled()
            base_contrib = f"{root_url}/bin/windows/contrib/{mm_str}"
            parsed_index: dict[str, dict[str, dict[str, str]]] | None = None
            for suffix, is_gz in (("PACKAGES.gz", True), ("PACKAGES", False)):
                try:
                    raw_bytes = fetch_fn(f"{base_contrib}/{suffix}", proxy_url)
                    if is_gz:
                        with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as compressed:
                            raw_bytes = compressed.read(_MAX_INDEX_BYTES + 1)
                    if len(raw_bytes) > _MAX_INDEX_BYTES:
                        raise ValueError("仓库索引展开体积超过安全限制。")
                    text = raw_bytes.decode("utf-8", errors="replace")
                    parsed_index = parse_cran_packages_dcf(text)
                    break
                except Exception:
                    if job is not None:
                        job.check_cancelled()
                    if suffix == "PACKAGES":
                        index_errors += 1
                        if job is not None:
                            job.log(f"无法读取 R 二进制索引（{source_id}）。")
                    continue
            if parsed_index is not None:
                repo_indexes.append((source_id, base_contrib, parsed_index))

    order = topological_package_order(packages)
    installed_count = 0
    already_present_count = 0
    skipped_count = 0
    failed_entries: list[dict[str, str]] = []
    installed_packages: list[dict[str, str]] = []
    missing_packages: list[dict[str, str]] = []
    outcomes: dict[str, str] = {}
    unready_set: set[str] = set()

    try:
        for idx, pkg_name in enumerate(order):
            if job is not None:
                job.check_cancelled()
                frac = progress_base + (progress_span * idx / max(1, total))
                job.set_download_progress(
                    phase="restoring_packages",
                    progress=frac,
                    packages_done=idx,
                    packages_total=total,
                    current_package=pkg_name,
                )

            meta = packages[pkg_name]
            ver = meta["Version"]

            if _is_package_present(pkg_name, meta, isolated_lib=target_lib, r_base_lib=r_base_lib):
                already_present_count += 1
                outcomes[pkg_name] = "already_present"
                installed_packages.append({"name": pkg_name, "version": ver, "status": "already_present"})
                continue

            bad_deps = [
                req
                for req in (meta.get("Requirements") or ())
                if req in packages and req in unready_set
            ]
            if bad_deps:
                skipped_count += 1
                unready_set.add(pkg_name)
                outcomes[pkg_name] = "skipped"
                missing_packages.append({
                    "name": pkg_name,
                    "version": ver,
                    "status": "skipped",
                    "reason": "dependency_failed",
                    "message": f"依赖包 {', '.join(bad_deps[:3])} 未就绪，已跳过。",
                })
                continue

            source = (meta.get("Source") or "Repository").strip()
            repo_name = (meta.get("Repository") or "").strip()
            if source.lower() != "repository" or (repo_name and repo_name.upper() != "CRAN"):
                _trusted, reason_code, msg = _validate_external_source(meta)
                unready_set.add(pkg_name)
                outcomes[pkg_name] = "missing"
                failed_entries.append({"name": pkg_name, "version": ver, "reason": reason_code})
                missing_packages.append({
                    "name": pkg_name,
                    "version": ver,
                    "status": "missing",
                    "reason": reason_code,
                    "message": msg,
                })
                continue

            _ensure_indexes()
            matched_sources: list[tuple[str, str, dict[str, str]]] = []
            for source_id, base_contrib, idx_map in repo_indexes:
                stanza = idx_map.get(pkg_name, {}).get(ver)
                if stanza is not None:
                    matched_sources.append((source_id, base_contrib, stanza))

            if not matched_sources:
                unready_set.add(pkg_name)
                if not repo_indexes and (not repos or index_errors > 0):
                    reason_code = "source_unavailable"
                    msg = "无法获取 R 二进制包仓库索引，请检查网络或代理设置。"
                    outcomes[pkg_name] = "failed"
                else:
                    reason_code = "binary_unavailable"
                    msg = BINARY_UNAVAILABLE_MSG
                    outcomes[pkg_name] = "missing"
                failed_entries.append({
                    "name": pkg_name,
                    "version": ver,
                    "reason": reason_code,
                })
                missing_packages.append({
                    "name": pkg_name,
                    "version": ver,
                    "status": outcomes[pkg_name],
                    "reason": reason_code,
                    "message": msg,
                })
                continue

            pkg_installed = False
            last_reason = "install_failed"
            last_msg = "二进制包安装失败"
            for _source_id, base_contrib, stanza in matched_sources:
                if job is not None:
                    job.check_cancelled()
                zip_name = f"{pkg_name}_{ver}.zip"
                dl_url = f"{base_contrib}/{zip_name}"
                part_path = pkg_staging_dir / f"{zip_name}.{uuid.uuid4().hex[:6]}.part"
                zip_path = pkg_staging_dir / zip_name
                try:
                    download_fn(dl_url, part_path, proxy_url, job)
                    if job is not None:
                        job.check_cancelled()
                    expected_md5 = (stanza.get("MD5sum") or "").strip().lower()
                    if expected_md5 and _md5_file(part_path) != expected_md5:
                        last_reason = "checksum_mismatch"
                        last_msg = "二进制包校验和与仓库索引不一致。"
                        continue
                    part_path.replace(zip_path)
                    verify_windows_binary_zip(zip_path, pkg_name, ver)
                    _require_clean_path(target_lib / pkg_name)
                    install_fn(rscript, r_home, zip_path, target_lib, pkg_staging_dir, job)
                    if not _is_package_present(pkg_name, meta, isolated_lib=target_lib, r_base_lib=None):
                        last_reason = "install_failed"
                        last_msg = "安装后未检测到预期版本。"
                        continue
                    pkg_installed = True
                    break
                except JobCancelled:
                    raise
                except Exception as exc:
                    if job is not None and job.cancel_requested:
                        raise JobCancelled("任务已取消") from exc
                    last_reason = "install_failed"
                    last_msg = "二进制包安装失败。"
                finally:
                    part_path.unlink(missing_ok=True)
                    zip_path.unlink(missing_ok=True)

            if pkg_installed:
                installed_count += 1
                outcomes[pkg_name] = "installed"
                installed_packages.append({"name": pkg_name, "version": ver, "status": "installed"})
            else:
                unready_set.add(pkg_name)
                outcomes[pkg_name] = "failed"
                failed_entries.append({
                    "name": pkg_name,
                    "version": ver,
                    "reason": last_reason,
                })
                missing_packages.append({
                    "name": pkg_name,
                    "version": ver,
                    "status": "failed",
                    "reason": last_reason,
                    "message": last_msg,
                })

        if job is not None:
            job.set_download_progress(
                phase="restoring_packages",
                progress=progress_base + progress_span,
                packages_done=total,
                packages_total=total,
                current_package=None,
            )
    finally:
        warn = safe_rmtree(pkg_staging_dir)
        if warn and job is not None:
            job.log(f"清理警告：{warn}")
            existing = list((job.download or {}).get("cleanup_warnings") or [])
            existing.append(warn)
            job.set_download_progress(cleanup_warnings=existing)

    is_complete = len(failed_entries) == 0 and skipped_count == 0
    return {
        "outcome": "complete" if is_complete else "partial",
        "lock_status": "ok",
        "library_dir": str(target_lib),
        "requested": total,
        "installed": installed_count,
        "already_present": already_present_count,
        "failed": failed_entries,
        "skipped": skipped_count,
        "installed_packages": installed_packages,
        "missing_packages": missing_packages,
        "outcomes": outcomes,
        "message": "" if is_complete else "R 已安装，部分依赖未就绪",
    }
