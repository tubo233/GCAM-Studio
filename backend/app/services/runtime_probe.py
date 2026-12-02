"""Reusable runtime binary, PE architecture, version, and lockfile probes."""
from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import subprocess
from pathlib import Path
from typing import Any, Callable

from ..config import (
    AppSettings,
    apply_java_env,
    env_for_tools,
    normalize_java_path,
    resolve_java_layout,
    strip_tool_path,
)

R_DEFAULT_RECOMMENDED = "4.4.0"
R_REQUIRED_PACKAGES = (
    "pkgload",
    "dplyr",
    "tidyr",
    "readr",
    "data.table",
    "stringr",
    "xml2",
    "assertthat",
)
R_PACKAGE_CHECK_SCRIPT = (
    'for(p in c("pkgload","dplyr","tidyr","readr","data.table","stringr","xml2","assertthat")) '
    'loadNamespace(p); cat("R packages OK")'
)

IMAGE_FILE_MACHINE_I386 = 0x014C
IMAGE_FILE_MACHINE_ARM = 0x01C0
IMAGE_FILE_MACHINE_THUMB = 0x01C2
IMAGE_FILE_MACHINE_ARMNT = 0x01C4
IMAGE_FILE_MACHINE_IA64 = 0x0200
IMAGE_FILE_MACHINE_AMD64 = 0x8664
IMAGE_FILE_MACHINE_ARM64 = 0xAA64

PE32_MAGIC = 0x010B
PE32_PLUS_MAGIC = 0x020B

_MACHINE_MAP: dict[int, tuple[str, int]] = {
    IMAGE_FILE_MACHINE_AMD64: ("x64", 64),
    IMAGE_FILE_MACHINE_I386: ("x86", 32),
    IMAGE_FILE_MACHINE_ARM64: ("arm64", 64),
    IMAGE_FILE_MACHINE_ARM: ("arm", 32),
    IMAGE_FILE_MACHINE_THUMB: ("arm", 32),
    IMAGE_FILE_MACHINE_ARMNT: ("arm", 32),
    IMAGE_FILE_MACHINE_IA64: ("ia64", 64),
}

_VENDOR_PATTERNS: tuple[tuple[str, str], ...] = (
    ("microsoft", "Microsoft"),
    ("temurin", "Eclipse Temurin"),
    ("adoptium", "Eclipse Temurin"),
    ("adoptopenjdk", "Eclipse Temurin"),
    ("corretto", "Amazon Corretto"),
    ("zulu", "Azul Zulu"),
    ("azul", "Azul Zulu"),
    ("liberica", "BellSoft Liberica"),
    ("bellsoft", "BellSoft Liberica"),
    ("sapmachine", "SapMachine"),
    ("graalvm", "GraalVM"),
    ("dragonwell", "Alibaba Dragonwell"),
    ("alibaba", "Alibaba Dragonwell"),
    ("kona", "Tencent Kona"),
    ("tencent", "Tencent Kona"),
    ("bisheng", "Huawei Bisheng"),
    ("huawei", "Huawei Bisheng"),
    ("semeru", "IBM Semeru"),
    ("ibm", "IBM Semeru"),
    ("red_hat", "Red Hat"),
    ("redhat", "Red Hat"),
    ("oracle", "Oracle"),
    ("java(tm)", "Oracle"),
    ("hotspot(tm)", "Oracle"),
    ("openjdk", "OpenJDK"),
)

_BUILD_LINE_RE = re.compile(r"(?i)\b(?:build|server vm|client vm|runtime environment)\b")
_JAVA_NAMED_QUOTED_RE = re.compile(r'(?i)(?:openjdk|java|jdk|jre)[^"\r\n]*"([0-9][^"\r\n]*)"')
_ANY_QUOTED_VERSION_RE = re.compile(r'"(\d+(?:[._u]\d+)*(?:[+-][0-9A-Za-z._-]+)?)"')
_UNQUOTED_JAVA_VER_RE = re.compile(
    r"(?i)\b(?:openjdk|java|jdk|jre)\b(?:\s+[^\d\r\n\"()]+)?\s+(\d+(?:[._u]\d+)*(?:[+-][0-9A-Za-z._-]+)?)\b"
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_R_LABELED_VER_RE = re.compile(
    r"(?i)(?:Rscript(?:\s*\([^)]*\))?|R(?:\s+scripting\s+front-end)?|version|版本|バージョン|버전)"
    r"\D{0,24}?(\d+\.\d+(?:\.\d+)?)\b"
)
_R_BARE_VER_RE = re.compile(r"\b(\d+\.\d+\.\d+)\b")


def inspect_pe(path: str | Path) -> dict[str, Any]:
    """Inspect a Windows PE binary and extract Machine, arch, bitness, and PE32/PE32+ format."""
    p = Path(path)
    if not p.is_file():
        return {
            "valid": False,
            "machine": None,
            "arch": None,
            "bits": None,
            "pe_format": None,
            "is_x64": False,
            "error": "文件不存在",
        }
    try:
        file_size = p.stat().st_size
        if file_size < 0x40:
            return {
                "valid": False,
                "machine": None,
                "arch": None,
                "bits": None,
                "pe_format": None,
                "is_x64": False,
                "error": "文件过小，不是有效的 Windows PE 文件",
            }
        with p.open("rb") as stream:
            dos = stream.read(0x40)
            if len(dos) < 0x40 or dos[:2] != b"MZ":
                return {
                    "valid": False,
                    "machine": None,
                    "arch": None,
                    "bits": None,
                    "pe_format": None,
                    "is_x64": False,
                    "error": "缺少 MZ 文件头",
                }
            e_lfanew = struct.unpack_from("<I", dos, 0x3C)[0]
            if e_lfanew < 0x40 or e_lfanew + 24 > file_size:
                return {
                    "valid": False,
                    "machine": None,
                    "arch": None,
                    "bits": None,
                    "pe_format": None,
                    "is_x64": False,
                    "error": "PE 头偏移无效",
                }
            stream.seek(e_lfanew)
            pe_hdr = stream.read(26)
    except OSError as exc:
        return {
            "valid": False,
            "machine": None,
            "arch": None,
            "bits": None,
            "pe_format": None,
            "is_x64": False,
            "error": f"无法读取文件：{exc}",
        }

    if len(pe_hdr) < 24 or pe_hdr[:4] != b"PE\x00\x00":
        return {
            "valid": False,
            "machine": None,
            "arch": None,
            "bits": None,
            "pe_format": None,
            "is_x64": False,
            "error": "缺少 PE 签名",
        }

    machine, _sections, _ts, _sym, _nsym, size_opt, _chars = struct.unpack_from("<HHIIIHH", pe_hdr, 4)
    pe_format: str | None = None
    if size_opt != 0:
        if size_opt < 2 or len(pe_hdr) < 26 or e_lfanew + 26 > file_size:
            return {
                "valid": False,
                "machine": machine,
                "arch": None,
                "bits": None,
                "pe_format": None,
                "is_x64": False,
                "error": "PE 可选头不完整",
            }
        magic = struct.unpack_from("<H", pe_hdr, 24)[0]
        if magic == PE32_MAGIC:
            pe_format = "PE32"
        elif magic == PE32_PLUS_MAGIC:
            pe_format = "PE32+"
        else:
            return {
                "valid": False,
                "machine": machine,
                "arch": None,
                "bits": None,
                "pe_format": None,
                "is_x64": False,
                "error": f"未知 PE 可选头格式 (0x{magic:04x})",
            }

    mapped = _MACHINE_MAP.get(machine)
    if mapped is None:
        return {
            "valid": False,
            "machine": machine,
            "arch": None,
            "bits": None,
            "pe_format": pe_format,
            "is_x64": False,
            "error": f"不支持的 PE 架构 (0x{machine:04x})",
        }
    arch, bits = mapped
    if pe_format == "PE32" and bits != 32:
        return {
            "valid": False,
            "machine": machine,
            "arch": arch,
            "bits": bits,
            "pe_format": pe_format,
            "is_x64": False,
            "error": "PE32 与 64 位 Machine 不一致",
        }
    if pe_format == "PE32+" and bits != 64:
        return {
            "valid": False,
            "machine": machine,
            "arch": arch,
            "bits": bits,
            "pe_format": pe_format,
            "is_x64": False,
            "error": "PE32+ 与 32 位 Machine 不一致",
        }

    return {
        "valid": True,
        "machine": machine,
        "arch": arch,
        "bits": bits,
        "pe_format": pe_format,
        "is_x64": machine == IMAGE_FILE_MACHINE_AMD64 and bits == 64,
        "error": None,
    }


def _detect_vendor(text: str, version: str | None = None) -> str | None:
    haystack = f"{version or ''}\n{text}".lower()
    for token, label in _VENDOR_PATTERNS:
        if token in haystack:
            return label
    return None


def _vendor_from_release_file(home: Path | None) -> str | None:
    if home is None:
        return None
    release_file = home / "release"
    if not release_file.is_file():
        return None
    try:
        content = release_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r'(?m)^IMPLEMENTOR="([^"]+)"', content)
    if not match:
        return None
    raw = match.group(1).strip()
    mapped = _detect_vendor(raw)
    return mapped or raw or None


def _extract_java_major(version: str | None) -> int | None:
    if not version:
        return None
    m_legacy = re.match(r"^1\.(\d+)(?:[._u+-]|$)", version)
    if m_legacy:
        return int(m_legacy.group(1))
    m_modern = re.match(r"^(\d+)(?:[._u+-]|[A-Za-z]|$)", version)
    if m_modern:
        return int(m_modern.group(1))
    return None


def parse_java_version_output(text: str) -> dict[str, Any]:
    """Parse Java version, major number, EA marker, and vendor from stdout/stderr text."""
    lines = [
        line.strip()
        for line in (text or "").splitlines()
        if line.strip() and not line.strip().lower().startswith(("picked up ", "note: picked up "))
    ]
    version: str | None = None

    for line in lines:
        m = _JAVA_NAMED_QUOTED_RE.search(line)
        if m and not _DATE_RE.match(m.group(1)):
            version = m.group(1).strip()
            break

    if version is None:
        preferred = [line for line in lines if not _BUILD_LINE_RE.search(line)]
        for pool in (preferred, lines):
            for line in pool:
                m = _ANY_QUOTED_VERSION_RE.search(line)
                if m and not _DATE_RE.match(m.group(1)):
                    version = m.group(1).strip()
                    break
            if version is not None:
                break

    if version is None:
        for line in lines:
            if _BUILD_LINE_RE.search(line):
                continue
            m = _UNQUOTED_JAVA_VER_RE.search(line)
            if m and not _DATE_RE.match(m.group(1)):
                version = m.group(1).strip()
                break

    major = _extract_java_major(version)
    early_access = bool(
        (version and re.search(r"(?i)(?:^|[-+_.])ea(?:$|[-+_.0-9])", version))
        or re.search(r"(?i)\bearly[\s-]*access\b", text or "")
    )
    vendor = _detect_vendor(text or "", version)
    return {
        "version": version,
        "major": major,
        "vendor": vendor,
        "early_access": early_access,
    }


def parse_r_version_output(text: str) -> str | None:
    """Parse an R version string such as 4.4.2 from Rscript --version output."""
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = _R_LABELED_VER_RE.search(line)
        if m:
            ver = m.group(1)
            if int(ver.split(".", 1)[0]) < 100:
                return ver
    m_bare = _R_BARE_VER_RE.search(text or "")
    if m_bare:
        ver = m_bare.group(1)
        if int(ver.split(".", 1)[0]) < 100:
            return ver
    return None


def parse_version_tuple(version: str | None) -> tuple[int, int] | None:
    """Return (major, minor) integer pair for a dotted version string."""
    if not version:
        return None
    m = re.match(r"^\s*(\d+)\.(\d+)(?:\.\d+)?", str(version))
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)))


def compare_r_version(actual: str | None, recommended: str | None) -> str:
    """Compare actual R version against recommended version: compatible|warning|unknown."""
    actual_mm = parse_version_tuple(actual)
    rec_mm = parse_version_tuple(recommended)
    if actual_mm is None or rec_mm is None:
        return "unknown"
    return "compatible" if actual_mm == rec_mm else "warning"


def active_lockfile_path(gcam_root: str | Path | None) -> Path | None:
    text = str(gcam_root or "").strip()
    if not text or text == ".":
        return None
    return Path(text) / "input" / "gcamdata" / "renv.lock"


def lockfile_signature(gcam_root: str | Path | None) -> tuple[Any, ...]:
    """Return a fast, content-sensitive cache signature for the active model's renv.lock."""
    lock_path = active_lockfile_path(gcam_root)
    if lock_path is None:
        return ("none",)
    try:
        if not lock_path.is_file():
            return (str(lock_path), False)
        st = lock_path.stat()
        digest: str | None = None
        if st.st_size <= 10 * 1024 * 1024:
            digest = hashlib.sha256(lock_path.read_bytes()).hexdigest()
        return (str(lock_path), True, st.st_size, st.st_mtime_ns, digest)
    except OSError as exc:
        return (str(lock_path), "error", str(exc))


def read_r_recommendation(gcam_root: str | Path | None) -> dict[str, Any]:
    """Read recommended R version from <gcam_root>/input/gcamdata/renv.lock with 4.4.0 fallback."""
    lock_path = active_lockfile_path(gcam_root)
    if lock_path is None:
        return {
            "recommended": R_DEFAULT_RECOMMENDED,
            "source": "default",
            "lock_path": None,
            "lock_status": "missing",
            "packages_locked": None,
            "error": None,
        }
    if not lock_path.is_file():
        return {
            "recommended": R_DEFAULT_RECOMMENDED,
            "source": "default",
            "lock_path": str(lock_path),
            "lock_status": "missing",
            "packages_locked": None,
            "error": None,
        }
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {
            "recommended": R_DEFAULT_RECOMMENDED,
            "source": "default",
            "lock_path": str(lock_path),
            "lock_status": "invalid",
            "packages_locked": None,
            "error": str(exc),
        }

    if not isinstance(payload, dict):
        return {
            "recommended": R_DEFAULT_RECOMMENDED,
            "source": "default",
            "lock_path": str(lock_path),
            "lock_status": "invalid",
            "packages_locked": None,
            "error": "renv.lock 根节点不是对象",
        }

    r_section = payload.get("R")
    raw_ver = r_section.get("Version") if isinstance(r_section, dict) else None
    if not isinstance(raw_ver, str) or not raw_ver.strip():
        return {
            "recommended": R_DEFAULT_RECOMMENDED,
            "source": "default",
            "lock_path": str(lock_path),
            "lock_status": "invalid",
            "packages_locked": None,
            "error": "renv.lock 缺少 R.Version",
        }

    ver_match = re.match(r"^\s*(\d+\.\d+(?:\.\d+)?)", raw_ver)
    if not ver_match:
        return {
            "recommended": R_DEFAULT_RECOMMENDED,
            "source": "default",
            "lock_path": str(lock_path),
            "lock_status": "invalid",
            "packages_locked": None,
            "error": f"无法解析 R.Version：{raw_ver}",
        }

    packages = payload.get("Packages")
    packages_locked = len(packages) if isinstance(packages, dict) else None
    return {
        "recommended": ver_match.group(1),
        "source": "renv.lock",
        "lock_path": str(lock_path),
        "lock_status": "ok",
        "packages_locked": packages_locked,
        "error": None,
    }


def _run_tool_command(
    args: list[str],
    *,
    env: dict[str, str],
    timeout: float,
    runner: Callable[..., Any] | None = None,
) -> str:
    run_fn = runner or subprocess.run
    proc = run_fn(
        args,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    parts = [part.strip() for part in (proc.stdout or "", proc.stderr or "") if part and part.strip()]
    text = "\n".join(parts)
    if proc.returncode:
        raise RuntimeError(text[-800:] or f"退出码 {proc.returncode}")
    return text


def probe_java_candidate(
    path_or_home: str | Path,
    *,
    sources: list[str] | None = None,
    selected: bool = False,
    base_env: dict[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Probe a single Java candidate (PE x64, DLL layout, child env, version >= 8)."""
    raw_text = strip_tool_path(path_or_home)
    layout = resolve_java_layout(path_or_home)
    exe: Path | None = layout["executable"]
    home: Path | None = layout["home"]
    jvm_dll: Path | None = layout["jvm_dll"]
    src_list = list(sources or [])

    def _result(
        *,
        usable: bool,
        status: str,
        message: str,
        version: str | None = None,
        major: int | None = None,
        bits: int | None = None,
        arch: str | None = None,
        vendor: str | None = None,
        early_access: bool = False,
    ) -> dict[str, Any]:
        return {
            "path": str(exe) if exe is not None else (layout["normalized"] or raw_text),
            "home": str(home) if home is not None else "",
            "version": version,
            "major": major,
            "bits": bits,
            "arch": arch,
            "vendor": vendor,
            "early_access": early_access,
            "sources": src_list,
            "selected": bool(selected),
            "usable": usable,
            "status": status,
            "message": message,
            "jvm_dll": str(jvm_dll) if jvm_dll is not None else None,
            "layout": layout["layout"],
            "path_entries": list(layout["path_entries"]),
        }

    if not raw_text:
        return _result(usable=False, status="unknown", message="未配置 Java")
    if exe is None or not exe.is_file():
        return _result(usable=False, status="error", message=f"找不到 Java 可执行文件：{raw_text}")

    exe_pe = inspect_pe(exe)
    if not exe_pe["valid"]:
        return _result(
            usable=False,
            status="error",
            message=f"Java 可执行文件不是有效的 Windows PE：{exe_pe['error']}",
        )
    if not exe_pe["is_x64"]:
        if exe_pe["bits"] == 32:
            msg = "检测到 32 位 Java，GCAM 需要 64 位 (x64) Java 8 或更高版本。"
        else:
            msg = f"检测到 {exe_pe['arch']} 架构 Java，GCAM 需要 64 位 (x64) Java 8 或更高版本。"
        return _result(
            usable=False,
            status="error",
            message=msg,
            bits=exe_pe["bits"],
            arch=exe_pe["arch"],
        )

    if jvm_dll is None or not jvm_dll.is_file():
        return _result(
            usable=False,
            status="error",
            message="Java 目录缺少 server/jvm.dll（已检查 bin/server 与 jre/bin/server），请选择完整 64 位 JDK 或 JRE 8+。",
            bits=exe_pe["bits"],
            arch=exe_pe["arch"],
        )

    dll_pe = inspect_pe(jvm_dll)
    if not dll_pe["valid"]:
        return _result(
            usable=False,
            status="error",
            message=f"jvm.dll 不是有效的 Windows PE：{dll_pe['error']}",
            bits=exe_pe["bits"],
            arch=exe_pe["arch"],
        )
    if not dll_pe["is_x64"]:
        return _result(
            usable=False,
            status="error",
            message=f"jvm.dll 不是 64 位 x64（当前为 {dll_pe['arch'] or dll_pe['bits']}）。",
            bits=dll_pe["bits"],
            arch=dll_pe["arch"],
        )

    if base_env is not None:
        child_env = dict(base_env)
        expected_prefix = os.pathsep.join(layout["path_entries"])
        cur_path = child_env.get("PATH", "")
        if child_env.get("JAVA_HOME") != str(home) or (
            expected_prefix and not cur_path.startswith(expected_prefix)
        ):
            child_env.pop("JAVA_HOME", None)
            apply_java_env(child_env, exe)
    else:
        child_env = env_for_tools(AppSettings(java=str(exe)))

    try:
        output = _run_tool_command([str(exe), "-version"], env=child_env, timeout=timeout, runner=runner)
    except subprocess.TimeoutExpired:
        return _result(
            usable=False,
            status="error",
            message=f"Java 版本检测超时（>{timeout:g}s）。",
            bits=exe_pe["bits"],
            arch=exe_pe["arch"],
        )
    except Exception as exc:
        return _result(
            usable=False,
            status="error",
            message=str(exc) or "Java 无法启动",
            bits=exe_pe["bits"],
            arch=exe_pe["arch"],
        )

    parsed = parse_java_version_output(output)
    vendor = parsed["vendor"]
    if vendor is None or vendor == "OpenJDK":
        release_vendor = _vendor_from_release_file(home)
        if release_vendor:
            vendor = release_vendor

    version = parsed["version"]
    major = parsed["major"]
    if version is None or major is None:
        return _result(
            usable=False,
            status="error",
            message=f"无法识别 Java 版本输出：{output[:250]}",
            bits=exe_pe["bits"],
            arch=exe_pe["arch"],
            vendor=vendor,
            early_access=parsed["early_access"],
        )

    if major < 8:
        return _result(
            usable=False,
            status="error",
            message=f"需要 64 位 Java 8 或更高版本，当前为 Java {major}（{version}）。",
            version=version,
            major=major,
            bits=exe_pe["bits"],
            arch=exe_pe["arch"],
            vendor=vendor,
            early_access=parsed["early_access"],
        )

    return _result(
        usable=True,
        status="ok",
        message=f"Java {major} x64 ({version})" if version != str(major) else f"Java {major} x64",
        version=version,
        major=major,
        bits=exe_pe["bits"],
        arch=exe_pe["arch"],
        vendor=vendor,
        early_access=parsed["early_access"],
    )


def probe_r_candidate(
    path: str | Path,
    *,
    recommended: str | None = None,
    gcam_root: str | Path | None = None,
    check_packages: bool = False,
    sources: list[str] | None = None,
    selected: bool = False,
    base_env: dict[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
    timeout: float = 5.0,
    package_timeout: float = 15.0,
) -> dict[str, Any]:
    """Probe a single Rscript candidate (version, recommendation comparison, optional packages)."""
    raw_text = strip_tool_path(path)
    src_list = list(sources or [])
    if recommended is None:
        rec_info = read_r_recommendation(gcam_root)
        rec_ver = rec_info["recommended"]
    else:
        rec_ver = recommended

    def _result(
        *,
        usable: bool,
        status: str,
        message: str,
        exe_path: str = raw_text,
        r_home: str = "",
        version: str | None = None,
        version_status: str = "unknown",
        bits: int | None = None,
        arch: str | None = None,
        packages_ok: bool | None = None,
        packages_message: str | None = None,
    ) -> dict[str, Any]:
        return {
            "path": exe_path,
            "home": r_home,
            "version": version,
            "bits": bits,
            "arch": arch,
            "vendor": "R Project",
            "sources": src_list,
            "selected": bool(selected),
            "usable": usable,
            "status": status,
            "message": message,
            "recommended": rec_ver,
            "version_status": version_status,
            "packages_ok": packages_ok,
            "packages_message": packages_message,
        }

    if not raw_text:
        return _result(usable=False, status="unknown", message="未配置 Rscript")

    exe = Path(raw_text)
    if not exe.is_file():
        return _result(usable=False, status="error", message=f"找不到 Rscript：{raw_text}")

    resolved_exe = exe.resolve()
    if resolved_exe.parent.name.lower() == "x64" and len(resolved_exe.parents) > 2:
        r_home_path = resolved_exe.parents[2]
    elif len(resolved_exe.parents) > 1:
        r_home_path = resolved_exe.parent.parent
    else:
        r_home_path = resolved_exe.parent
    r_home = str(r_home_path)

    pe = inspect_pe(resolved_exe)
    bits = pe["bits"] if pe["valid"] else None
    arch = pe["arch"] if pe["valid"] else None

    if base_env is not None:
        child_env = dict(base_env)
        child_env["R_HOME"] = r_home
    else:
        child_env = env_for_tools(AppSettings(rscript=str(resolved_exe)))

    try:
        ver_output = _run_tool_command([str(exe), "--version"], env=child_env, timeout=timeout, runner=runner)
    except subprocess.TimeoutExpired:
        return _result(
            usable=False,
            status="error",
            message=f"R 版本检测超时（>{timeout:g}s）。",
            exe_path=str(exe),
            r_home=r_home,
            bits=bits,
            arch=arch,
        )
    except Exception as exc:
        return _result(
            usable=False,
            status="error",
            message=str(exc) or "Rscript 无法启动",
            exe_path=str(exe),
            r_home=r_home,
            bits=bits,
            arch=arch,
        )

    r_version = parse_r_version_output(ver_output)
    version_status = compare_r_version(r_version, rec_ver)

    packages_ok: bool | None = None
    packages_message: str | None = None
    if check_packages:
        try:
            _run_tool_command(
                [str(exe), "--vanilla", "-e", R_PACKAGE_CHECK_SCRIPT],
                env=child_env,
                timeout=package_timeout,
                runner=runner,
            )
            packages_ok = True
        except subprocess.TimeoutExpired:
            packages_ok = False
            packages_message = f"R 依赖包检查超时（>{package_timeout:g}s）。"
        except Exception as exc:
            packages_ok = False
            packages_message = str(exc) or "R 依赖包加载失败"

        if not packages_ok:
            return _result(
                usable=False,
                status="error",
                message=packages_message or "R 依赖包检查失败",
                exe_path=str(exe),
                r_home=r_home,
                version=r_version,
                version_status=version_status,
                bits=bits,
                arch=arch,
                packages_ok=False,
                packages_message=packages_message,
            )

    if r_version:
        if version_status == "warning":
            status = "warning"
            message = f"R {r_version}（推荐 {rec_ver}）"
        elif version_status == "compatible":
            status = "ok"
            message = f"R {r_version}"
        else:
            status = "unknown"
            message = f"R {r_version}"
    else:
        status = "unknown"
        first_line = next((line.strip() for line in ver_output.splitlines() if line.strip()), "")
        message = first_line or "R 版本未知（依赖包可用）"

    return _result(
        usable=True,
        status=status,
        message=message,
        exe_path=str(exe),
        r_home=r_home,
        version=r_version,
        version_status=version_status,
        bits=bits,
        arch=arch,
        packages_ok=packages_ok,
        packages_message=packages_message,
    )
