"""Safe ZIP validation, MAX_PATH/Windows path guards, disk checks, and atomic staged extraction."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as w
import errno
import os
import re
import shutil
import stat
import unicodedata
import uuid
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..config import validate_gcam_root
from .download_trust import DownloadError
from .processes import JobCancelled

_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_BIDI_CHARS = frozenset(
    {
        "\u202a",
        "\u202b",
        "\u202c",
        "\u202d",
        "\u202e",
        "\u2066",
        "\u2067",
        "\u2068",
        "\u2069",
    }
)
_INVALID_WIN_CHARS = frozenset('<>:"/\\|?*')
_RESERVED_WIN_RE = re.compile(
    r"^(?:con|prn|aux|nul|conin\$|conout\$|clock\$|com[0-9\u00b2\u00b3\u00b9]|lpt[0-9\u00b2\u00b3\u00b9])(?:\.|$)",
    re.IGNORECASE,
)

MAX_TARGET_DIR_UTF16 = 200
MAX_WIN_FILE_PATH_UTF16 = 259
MAX_WIN_DIR_PATH_UTF16 = 247
MAX_ARCHIVE_ENTRIES = 100_000
MAX_SINGLE_FILE_BYTES = 2 * 1024 * 1024 * 1024
MAX_UNPACKED_BYTES_BY_COMPONENT: dict[str, int] = {
    "java": 2 * 1024 * 1024 * 1024,
    "gcam": 20 * 1024 * 1024 * 1024,
}
MAX_COMPRESSION_RATIO = 250
RATIO_CHECK_MIN_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class _ZipMemberPlan:
    info: zipfile.ZipInfo
    parts: tuple[str, ...]
    rel_posix: str
    is_dir: bool


def utf16_len(text: str) -> int:
    """Return Windows WCHAR (UTF-16 code unit) length of ``text``."""
    return len(text.encode("utf-16-le")) // 2


def is_reparse_point(path: Path) -> bool:
    """Return True for symlinks, Windows NTFS junctions, or any reparse point."""
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None and isjunction(path):
        return True
    st = os.lstat(path)
    if getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    return False


def check_ancestors_no_reparse(path: Path, *, error_code: str = "invalid_target") -> None:
    """Ensure ``path`` and all existing ancestors up to drive/root contain no reparse points."""
    cur = Path(os.path.abspath(str(path)))
    for ancestor in (cur, *cur.parents):
        try:
            os.lstat(ancestor)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise DownloadError(400, error_code, f"无法访问路径：{ancestor}") from exc
        try:
            if is_reparse_point(ancestor):
                raise DownloadError(400, error_code, f"路径包含符号链接或重解析点，已拒绝：{ancestor}")
        except OSError as exc:
            raise DownloadError(400, error_code, f"无法校验路径安全属性：{ancestor}") from exc


def _validate_segment_text(segment: str, *, context: str) -> None:
    if not segment or segment in (".", ".."):
        raise DownloadError(400, "unsafe_archive" if context == "archive" else "invalid_target", "路径包含非法目录项。")
    if any(ord(ch) < 32 or ch in _BIDI_CHARS or ch in _INVALID_WIN_CHARS for ch in segment):
        raise DownloadError(
            400,
            "unsafe_archive" if context == "archive" else "invalid_target",
            f"路径包含非法字符：{segment}",
        )
    if segment.endswith(" ") or segment.endswith("."):
        raise DownloadError(
            400,
            "unsafe_archive" if context == "archive" else "invalid_target",
            f"路径不能以空格或点结尾：{segment}",
        )
    nfkc = unicodedata.normalize("NFKC", segment)
    if _RESERVED_WIN_RE.match(segment) or _RESERVED_WIN_RE.match(nfkc):
        raise DownloadError(
            400,
            "unsafe_archive" if context == "archive" else "invalid_target",
            f"路径包含 Windows 保留设备名：{segment}",
        )


def _deepest_existing_ancestor(path: Path) -> Path:
    cur = Path(os.path.abspath(str(path)))
    while not os.path.lexists(cur):
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return cur


def check_dir_writable(path: Path, *, code: str = "invalid_target", label: str = "目录") -> None:
    """Verify the existing anchor directory for ``path`` is a real writable directory."""
    anchor = _deepest_existing_ancestor(path)
    try:
        st = os.lstat(anchor)
    except OSError as exc:
        raise DownloadError(400, code, f"{label}不可访问。") from exc
    if is_reparse_point(anchor) or not stat.S_ISDIR(st.st_mode):
        raise DownloadError(400, code, f"{label}不是有效的普通文件夹。")

    probe = anchor / f".gcam-write-probe-{uuid.uuid4().hex[:10]}.tmp"
    identity = None
    try:
        with probe.open("xb") as stream:
            st = os.fstat(stream.fileno())
            identity = (st.st_dev, st.st_ino)
    except OSError as exc:
        raise DownloadError(400, code, f"{label}不可写，请选择可写目录。") from exc
    finally:
        if identity is not None:
            try:
                check_ancestors_no_reparse(anchor, error_code=code)
                if _path_identity(probe) == identity:
                    probe.unlink()
            except (OSError, DownloadError):
                pass


def validate_host_dir_path(
    raw_path: str | Path,
    *,
    code: str = "invalid_target",
    detail_prefix: str = "请选择可写且长度合适的绝对路径。",
    max_utf16_len: int = MAX_TARGET_DIR_UTF16,
    allow_drive_root: bool = False,
) -> Path:
    """Validate an absolute user/cache directory path on Windows and POSIX."""
    if not isinstance(raw_path, (str, Path)):
        raise DownloadError(400, code, detail_prefix)
    raw = str(raw_path)
    if not raw or raw != raw.strip() or any(ord(ch) < 32 or ch in _BIDI_CHARS for ch in raw):
        raise DownloadError(400, code, detail_prefix)
    if os.name == "nt":
        if raw.startswith("\\\\"):
            raise DownloadError(400, code, detail_prefix)
        if not re.match(r"^[A-Za-z]:[\\/]", raw):
            raise DownloadError(400, code, detail_prefix)
    elif not raw.startswith("/"):
        raise DownloadError(400, code, detail_prefix)

    # Reject raw traversal segments or ':' outside drive letter before normpath/abspath collapses them.
    check_tail = raw[3:] if os.name == "nt" else raw[1:]
    if ":" in check_tail:
        raise DownloadError(400, code, detail_prefix)
    raw_parts = [part for part in re.split(r"[\\/]+", check_tail.strip("\\/")) if part]
    if not allow_drive_root and not raw_parts:
        raise DownloadError(400, code, "请选择子目录，不能直接安装在磁盘根目录。")
    for part in raw_parts:
        _validate_segment_text(part, context="target")

    normalized = Path(os.path.abspath(os.path.normpath(raw)))
    if not allow_drive_root and len(normalized.parts) <= 1:
        raise DownloadError(400, code, "请选择子目录，不能直接安装在磁盘根目录。")
    if utf16_len(str(normalized)) > max_utf16_len:
        raise DownloadError(400, code, "目录路径过长，请改选更短的目录。")

    check_ancestors_no_reparse(normalized, error_code=code)
    return normalized


def validate_clean_target_dir(
    raw_target: str | Path,
    *,
    cache_dir: Path | None = None,
) -> Path:
    """Validate that ``raw_target`` is a safe, writable, clean (non-existent or empty) directory."""
    target = validate_host_dir_path(
        raw_target,
        code="invalid_target",
        detail_prefix="请选择可写且长度合适的绝对路径。",
    )
    if cache_dir is not None:
        try:
            norm_t = os.path.normcase(str(target.resolve()))
            norm_c = os.path.normcase(str(cache_dir.resolve()))
        except (OSError, RuntimeError) as exc:
            raise DownloadError(400, "invalid_target", "无法确认目标目录与缓存目录的实际路径。") from exc
        if (
            norm_t == norm_c
            or norm_t.startswith(norm_c.rstrip("\\/") + os.sep)
            or norm_c.startswith(norm_t.rstrip("\\/") + os.sep)
        ):
            raise DownloadError(400, "invalid_target", "目标目录不能与下载缓存目录重合或互相嵌套。")

    if os.path.lexists(target):
        if is_reparse_point(target):
            raise DownloadError(400, "invalid_target", "目标路径包含符号链接或重解析点，请更换目录。")
        try:
            st = os.lstat(target)
        except OSError as exc:
            raise DownloadError(400, "invalid_target", "目标目录无法访问。") from exc
        if not stat.S_ISDIR(st.st_mode):
            raise DownloadError(400, "invalid_target", "目标路径已存在且不是文件夹。")
        try:
            with os.scandir(target) as it:
                if any(True for _ in it):
                    raise DownloadError(409, "target_not_empty", "目标目录非空，请选择空目录。")
        except DownloadError:
            raise
        except OSError as exc:
            raise DownloadError(400, "invalid_target", "无法读取目标目录。") from exc

    check_dir_writable(target, code="invalid_target", label="目标目录")
    return target


def validate_cache_dir(raw_cache: str | Path) -> Path:
    """Validate that ``raw_cache`` is a safe, writable absolute directory."""
    cache = validate_host_dir_path(
        raw_cache,
        code="invalid_input",
        detail_prefix="路径或下载设置无效：缓存目录必须为可写的绝对路径。",
        max_utf16_len=220,
    )
    if os.path.lexists(cache):
        if is_reparse_point(cache) or not cache.is_dir():
            raise DownloadError(400, "invalid_input", "路径或下载设置无效：缓存路径不是有效的普通目录。")
    check_dir_writable(cache, code="invalid_input", label="缓存目录")
    return cache


def volume_identity(path: Path) -> str:
    """Return a normalized volume identifier for ``path`` (handling mount points & drives)."""
    anchor = _deepest_existing_ancestor(path)
    if os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32")
            kernel32.GetVolumePathNameW.argtypes = [w.LPCWSTR, w.LPWSTR, w.DWORD]
            kernel32.GetVolumePathNameW.restype = w.BOOL
            buf = ctypes.create_unicode_buffer(1024)
            # Resolve a SUBST alias before identifying its physical volume.
            if kernel32.GetVolumePathNameW(str(anchor.resolve(strict=True)), buf, len(buf)):
                return os.path.normcase(buf.value.rstrip("\\/"))
        except Exception:
            pass
        drive, _ = os.path.splitdrive(os.path.abspath(str(anchor)))
        return drive.casefold()
    try:
        return f"dev:{os.stat(anchor).st_dev}"
    except OSError:
        return "/"


def same_volume(left: Path, right: Path) -> bool:
    return volume_identity(left) == volume_identity(right)


def free_bytes_for_path(
    path: Path,
    *,
    disk_usage_fn: Callable[[Any], Any] | None = None,
) -> int:
    """Query free disk bytes for ``path`` (walking to deepest existing ancestor on real FS)."""
    usage_fn = disk_usage_fn or shutil.disk_usage
    anchor = _deepest_existing_ancestor(path)
    target = path if os.path.lexists(path) else anchor
    if disk_usage_fn is not None and disk_usage_fn is not shutil.disk_usage:
        try:
            usage = usage_fn(path)
        except FileNotFoundError:
            usage = usage_fn(anchor)
    else:
        usage = usage_fn(target)
    return int(usage.free if hasattr(usage, "free") else usage[2])


def space_safety_margin(required_bytes: int) -> int:
    if required_bytes <= 0:
        return 0
    return min(64 * 1024 * 1024, max(4096, required_bytes // 50))


def check_disk_space(
    *,
    cache_dir: Path,
    target_dir: Path,
    cache_needed_bytes: int,
    target_needed_bytes: int,
    disk_usage_fn: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Verify free space on cache and target volumes (combining when on the same volume)."""
    cache_need = max(0, int(cache_needed_bytes))
    target_need = max(0, int(target_needed_bytes))
    is_same = same_volume(cache_dir, target_dir)

    try:
        cache_free = free_bytes_for_path(cache_dir, disk_usage_fn=disk_usage_fn)
        target_free = cache_free if is_same else free_bytes_for_path(target_dir, disk_usage_fn=disk_usage_fn)
    except OSError as exc:
        raise DownloadError(507, "insufficient_space", "无法读取缓存盘或目标盘可用空间。") from exc

    if is_same:
        combined = cache_need + target_need
        required = combined + space_safety_margin(combined)
        if cache_free < required:
            raise DownloadError(507, "insufficient_space", "缓存盘或目标盘空间不足。")
        return {
            "same_volume": True,
            "cache_free_bytes": cache_free,
            "target_free_bytes": target_free,
            "cache_required_bytes": required,
            "target_required_bytes": required,
        }

    cache_required = cache_need + space_safety_margin(cache_need)
    target_required = target_need + space_safety_margin(target_need)
    if cache_free < cache_required:
        raise DownloadError(507, "insufficient_space", "缓存盘或目标盘空间不足。")
    if target_free < target_required:
        raise DownloadError(507, "insufficient_space", "缓存盘或目标盘空间不足。")
    return {
        "same_volume": False,
        "cache_free_bytes": cache_free,
        "target_free_bytes": target_free,
        "cache_required_bytes": cache_required,
        "target_required_bytes": target_required,
    }


def _check_target_volume_for_extraction(
    target_dir: Path,
    unpacked_bytes: int,
    *,
    disk_usage_fn: Callable[[Any], Any] | None = None,
) -> None:
    required = max(0, int(unpacked_bytes)) + space_safety_margin(max(0, int(unpacked_bytes)))
    try:
        free = free_bytes_for_path(target_dir, disk_usage_fn=disk_usage_fn)
    except OSError as exc:
        raise DownloadError(507, "insufficient_space", "无法读取目标盘可用空间。") from exc
    if free < required:
        raise DownloadError(507, "insufficient_space", "目标盘空间不足，无法完整解压安装包。")


# --------------------------------------------------------------------------- ZIP pre-scan & layout
def _parse_zip_member(info: zipfile.ZipInfo) -> _ZipMemberPlan:
    raw_name = info.orig_filename
    if raw_name != info.filename:
        raise DownloadError(400, "unsafe_archive", "压缩包路径包含截断或不规范的分隔符。")
    if not isinstance(raw_name, str) or not raw_name:
        raise DownloadError(400, "unsafe_archive", "压缩包包含空路径项。")
    if any(ord(ch) < 32 or ch in _BIDI_CHARS for ch in raw_name):
        raise DownloadError(400, "unsafe_archive", "压缩包包含非法控制字符。")
    if raw_name.startswith("/") or "\\" in raw_name or ":" in raw_name:
        raise DownloadError(400, "unsafe_archive", f"压缩包包含不安全的路径：{raw_name}")
    if info.flag_bits & 0x1:
        raise DownloadError(400, "unsafe_archive", "压缩包包含加密文件项，无法安全解压。")

    unix_mode = info.external_attr >> 16
    ifmt = stat.S_IFMT(unix_mode)
    if ifmt not in (0, stat.S_IFREG, stat.S_IFDIR):
        raise DownloadError(400, "unsafe_archive", f"压缩包包含符号链接或特殊文件项：{raw_name}")
    if info.external_attr & _REPARSE_ATTR:
        raise DownloadError(400, "unsafe_archive", f"压缩包包含重解析点或链接项：{raw_name}")

    is_dir = info.is_dir()
    if is_dir and (info.file_size != 0 or ifmt == stat.S_IFREG):
        raise DownloadError(400, "unsafe_archive", "压缩包目录项标记或大小异常。")
    if not is_dir and ifmt == stat.S_IFDIR:
        raise DownloadError(400, "unsafe_archive", f"压缩包目录项标记异常：{raw_name}")
    if not is_dir and raw_name.endswith("/"):
        raise DownloadError(400, "unsafe_archive", f"压缩包文件路径非法：{raw_name}")

    trimmed = raw_name.rstrip("/") if is_dir else raw_name
    if not trimmed:
        raise DownloadError(400, "unsafe_archive", "压缩包包含非法根路径项。")
    parts = tuple(trimmed.split("/"))
    for part in parts:
        _validate_segment_text(part, context="archive")

    return _ZipMemberPlan(info=info, parts=parts, rel_posix="/".join(parts), is_dir=is_dir)


def _has_component_markers(component: str, rel_files_ci: set[str]) -> bool:
    if component == "java":
        return "bin/java.exe" in rel_files_ci and (
            "bin/server/jvm.dll" in rel_files_ci or "jre/bin/server/jvm.dll" in rel_files_ci
        )
    if component == "gcam":
        return {
            "exe/gcam.exe",
            "input/gcamdata/xml/modeltime.xml",
            "output/modelinterface/modelinterface.jar",
        }.issubset(rel_files_ci)
    return False


def _validate_component_layout(root: Path, component: str) -> None:
    if component == "java":
        java_exe = root / "bin" / "java.exe"
        modern_dll = root / "bin" / "server" / "jvm.dll"
        jdk8_dll = root / "jre" / "bin" / "server" / "jvm.dll"
        if not java_exe.is_file() or java_exe.stat().st_size <= 0:
            raise DownloadError(400, "invalid_component", "解压后的 Java 目录缺少 bin/java.exe。")
        dll = modern_dll if modern_dll.is_file() else (jdk8_dll if jdk8_dll.is_file() else None)
        if dll is None or dll.stat().st_size <= 0:
            raise DownloadError(400, "invalid_component", "解压后的 Java 目录缺少 server/jvm.dll。")
        return

    if component == "gcam":
        if not validate_gcam_root(root)["usable"]:
            raise DownloadError(400, "invalid_component", "目标目录缺少 GCAM 必需文件或有效的 modeltime.xml 基线。")
        return

    raise DownloadError(400, "invalid_input", f"不支持 ZIP 解压的组件：{component}")


def _verify_tree_no_reparse(root: Path) -> None:
    if is_reparse_point(root) or not root.is_dir():
        raise DownloadError(400, "unsafe_archive", "暂存目录包含不安全的重解析点。")
    stack = [root]
    while stack:
        current = stack.pop()
        with os.scandir(current) as it:
            for entry in it:
                p = Path(entry.path)
                is_junc = getattr(entry, "is_junction", None)
                if entry.is_symlink() or (is_junc is not None and is_junc()):
                    raise DownloadError(400, "unsafe_archive", f"发现链接或重解析点：{p.name}")
                st = entry.stat(follow_symlinks=False)
                if getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR or stat.S_ISLNK(st.st_mode):
                    raise DownloadError(400, "unsafe_archive", f"发现链接或重解析点：{p.name}")
                if stat.S_ISDIR(st.st_mode):
                    stack.append(p)
                elif not stat.S_ISREG(st.st_mode):
                    raise DownloadError(400, "unsafe_archive", f"发现非普通文件项：{p.name}")


def safe_delete_staging(root: Path) -> str | None:
    """Safely remove staging tree without following symlinks or junctions."""
    if not os.path.lexists(root):
        return None
    try:
        if is_reparse_point(root):
            os.unlink(root)
            return None
        dirs: list[Path] = []
        stack = [root]
        while stack:
            cur = stack.pop()
            dirs.append(cur)
            with os.scandir(cur) as it:
                for entry in it:
                    p = Path(entry.path)
                    if is_reparse_point(p):
                        os.unlink(p)
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(p)
                    else:
                        os.unlink(p)
        for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
            os.rmdir(d)
        return None
    except OSError as exc:
        return f"清理暂存目录失败（{exc.__class__.__name__}），请检查磁盘占用后手动清理。"


def _check_cancelled(job: Any) -> None:
    if job is None:
        return
    fn = getattr(job, "check_cancelled", None)
    if callable(fn):
        fn()
    elif getattr(job, "cancel_requested", False):
        raise JobCancelled("任务已取消")


def _record_cleanup_warning(job: Any, warning: str) -> None:
    if not warning or job is None:
        return
    log_fn = getattr(job, "log", None)
    if callable(log_fn):
        log_fn(warning)
    dl = getattr(job, "download", None)
    if isinstance(dl, dict):
        warnings = dl.get("cleanup_warnings", [])
        if warning not in warnings:
            job.set_download_progress(cleanup_warnings=[*warnings, warning])


def _zip_members_and_size(
    zf: zipfile.ZipFile, component: str, job: Any,
) -> tuple[list[_ZipMemberPlan], int]:
    infos = zf.infolist()
    if not 0 < len(infos) <= MAX_ARCHIVE_ENTRIES:
        raise DownloadError(400, "unsafe_archive", "安装包为空或文件数量超出安全限制。")
    members = []
    total = 0
    file_count = 0
    for info in infos:
        _check_cancelled(job)
        member = _parse_zip_member(info)
        members.append(member)
        if not 0 <= info.file_size <= MAX_SINGLE_FILE_BYTES:
            raise DownloadError(400, "unsafe_archive", "压缩包内单文件大小超出限制。")
        if not member.is_dir:
            file_count += 1
            total += info.file_size
            if total > MAX_UNPACKED_BYTES_BY_COMPONENT[component]:
                raise DownloadError(400, "unsafe_archive", "压缩包解压总容量超出安全上限。")
            if info.file_size >= RATIO_CHECK_MIN_BYTES and info.file_size > MAX_COMPRESSION_RATIO * info.compress_size:
                raise DownloadError(400, "unsafe_archive", "压缩包压缩比异常，疑似压缩炸弹。")
    if not file_count:
        raise DownloadError(400, "unsafe_archive", "压缩包中不包含任何文件。")
    return members, total


def zip_expanded_bytes(path: Path, component: str, job: Any = None) -> int:
    """Read bounded expansion requirements from the verified ZIP's central directory."""
    check_ancestors_no_reparse(path, error_code="unsafe_archive")
    try:
        with zipfile.ZipFile(path, "r") as archive:
            return _zip_members_and_size(archive, component, job)[1]
    except (zipfile.BadZipFile, OSError, UnicodeError) as exc:
        raise DownloadError(400, "unsafe_archive", "安装包 ZIP 格式损坏或无法打开。") from exc


def _path_identity(path: Path) -> tuple[int, int]:
    st = path.lstat()
    return st.st_dev, st.st_ino


def extract_zip_atomic(
    archive: Path,
    target_dir: Path,
    component: str,
    job: Any = None,
    *,
    disk_usage_fn: Callable[[Any], Any] | None = None,
) -> Path:
    """Pre-scan, stage-extract with bounds, validate layout, and atomically promote ``archive``."""
    _check_cancelled(job)
    comp = str(component or "").strip().lower()
    if comp not in MAX_UNPACKED_BYTES_BY_COMPONENT:
        if comp == "r":
            raise DownloadError(400, "invalid_input", "R 安装包为可执行安装程序，不支持 ZIP 解压。")
        raise DownloadError(400, "invalid_input", f"不支持的组件类型：{component}")

    archive_path = Path(os.path.abspath(str(archive)))
    check_ancestors_no_reparse(archive_path, error_code="unsafe_archive")
    if (not os.path.lexists(archive_path) or is_reparse_point(archive_path)
            or not archive_path.is_file() or archive_path.lstat().st_nlink != 1):
        raise DownloadError(400, "unsafe_archive", "安装包文件不存在或包含不安全的链接。")

    clean_target = validate_clean_target_dir(target_dir)
    max_total_bytes = MAX_UNPACKED_BYTES_BY_COMPONENT[comp]

    try:
        zf_ctx = zipfile.ZipFile(archive_path, "r")
    except (zipfile.BadZipFile, OSError, UnicodeError) as exc:
        raise DownloadError(400, "unsafe_archive", "安装包 ZIP 格式损坏或无法打开。") from exc

    with zf_ctx as zf:
        parsed, declared_total = _zip_members_and_size(zf, comp, job)
        path_spellings: dict[str, str] = {}
        explicit_members: set[str] = set()
        raw_files_ci: set[str] = set()
        raw_dirs_ci: set[str] = set()
        for member in parsed:
            _check_cancelled(job)
            for i in range(1, len(member.parts) + 1):
                relative = "/".join(member.parts[:i])
                key = unicodedata.normalize("NFC", relative).casefold()
                if path_spellings.setdefault(key, relative) != relative:
                    raise DownloadError(400, "unsafe_archive", "压缩包存在大小写或 Unicode 路径冲突。")
                if i < len(member.parts) or member.is_dir:
                    if key in raw_files_ci:
                        raise DownloadError(400, "unsafe_archive", "压缩包存在目录与文件同名冲突。")
                    raw_dirs_ci.add(key)
                else:
                    if key in raw_dirs_ci:
                        raise DownloadError(400, "unsafe_archive", "压缩包存在目录与文件同名冲突。")
                    raw_files_ci.add(key)
            if key in explicit_members:
                raise DownloadError(400, "unsafe_archive", "压缩包存在重名路径。")
            explicit_members.add(key)

        # Determine whether to collapse a single top-level vendor wrapper directory.
        unstripped_files_ci = {m.rel_posix.casefold() for m in parsed if not m.is_dir}
        strip_prefix: str | None = None
        effective_files_ci = unstripped_files_ci
        if not _has_component_markers(comp, unstripped_files_ci):
            top_dirs = {m.parts[0] for m in parsed}
            has_root_files = any(not m.is_dir and len(m.parts) == 1 for m in parsed)
            if len(top_dirs) == 1 and not has_root_files:
                candidate = next(iter(top_dirs))
                stripped_files_ci = {
                    "/".join(m.parts[1:]).casefold()
                    for m in parsed
                    if not m.is_dir and len(m.parts) > 1
                }
                if _has_component_markers(comp, stripped_files_ci):
                    strip_prefix = candidate
                    effective_files_ci = stripped_files_ci

        if not _has_component_markers(comp, effective_files_ci):
            if comp == "gcam":
                raise DownloadError(
                    400,
                    "invalid_component",
                    "安装包缺少 GCAM 必需文件（exe/gcam.exe、input/gcamdata/xml 基线或 ModelInterface.jar）。",
                )
            raise DownloadError(
                400,
                "invalid_component",
                "安装包缺少 Java 必需文件（bin/java.exe 或 server/jvm.dll）。",
            )

        # Check both the chosen path and its real location (including SUBST paths).
        staging_dir = clean_target.parent / f".stage-{uuid.uuid4().hex[:8]}"
        expected_parent = clean_target.parent.resolve()
        real_target = expected_parent / clean_target.name
        real_stage = expected_parent / staging_dir.name

        planned_entries: list[tuple[zipfile.ZipInfo, tuple[str, ...], bool]] = []
        for member in parsed:
            parts = member.parts[1:] if strip_prefix is not None else member.parts
            if not parts:
                continue
            rel_os = Path(*parts)
            full_paths = tuple(base / rel_os for base in (clean_target, staging_dir, real_target, real_stage))
            dir_paths = full_paths if member.is_dir else tuple(path.parent for path in full_paths)
            if any(utf16_len(str(path)) > MAX_WIN_DIR_PATH_UTF16 for path in dir_paths):
                raise DownloadError(400, "unsafe_archive", "压缩包内目录路径过长，请选用更短的安装路径。")
            max_limit = MAX_WIN_DIR_PATH_UTF16 if member.is_dir else MAX_WIN_FILE_PATH_UTF16
            if any(utf16_len(str(path)) > max_limit for path in full_paths):
                raise DownloadError(
                    400,
                    "unsafe_archive",
                    "压缩包内成员路径过长，超过 Windows MAX_PATH 限制，请选用更短的安装路径。",
                )
            planned_entries.append((member.info, parts, member.is_dir))

        _check_target_volume_for_extraction(clean_target, declared_total, disk_usage_fn=disk_usage_fn)

        # Stage extraction on same volume as target_dir.
        check_ancestors_no_reparse(clean_target.parent)
        clean_target.parent.mkdir(parents=True, exist_ok=True)
        check_ancestors_no_reparse(clean_target.parent)
        if os.path.lexists(staging_dir):
            raise DownloadError(400, "unsafe_archive", "暂存目录冲突。")
        parent_identity = _path_identity(clean_target.parent)
        parent_real = clean_target.parent.resolve(strict=True)
        if parent_real != expected_parent:
            raise DownloadError(400, "invalid_target", "目标父目录发生改变，已中止安装。")
        staging_dir.mkdir(parents=False, exist_ok=False)
        stage_identity = _path_identity(staging_dir)

        actual_total_written = 0
        try:
            for info, parts, is_dir in planned_entries:
                _check_cancelled(job)
                dest = staging_dir.joinpath(*parts)
                check_ancestors_no_reparse(dest, error_code="unsafe_archive")
                if is_dir:
                    dest.mkdir(parents=True, exist_ok=True)
                    continue

                dest.parent.mkdir(parents=True, exist_ok=True)
                entry_written = 0
                expected_entry_size = info.file_size
                try:
                    with zf.open(info, "r") as src, dest.open("xb") as out:
                        while True:
                            _check_cancelled(job)
                            chunk = src.read(64 * 1024)
                            if not chunk:
                                break
                            entry_written += len(chunk)
                            actual_total_written += len(chunk)
                            if entry_written > expected_entry_size or actual_total_written > max_total_bytes:
                                raise DownloadError(
                                    400,
                                    "unsafe_archive",
                                    "压缩包实际解压大小与清单不符或超出安全上限，已中止。",
                                )
                            out.write(chunk)
                except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError) as exc:
                    raise DownloadError(
                        400,
                        "unsafe_archive",
                        "压缩包内容损坏或声明长度与实际不符，已中止解压。",
                    ) from exc
                if entry_written != expected_entry_size:
                    raise DownloadError(400, "unsafe_archive", "压缩包成员实际大小与清单不一致。")

            _check_cancelled(job)
            _verify_tree_no_reparse(staging_dir)
            _validate_component_layout(staging_dir, comp)

            # Re-verify target location and ancestors right before atomic promotion.
            check_ancestors_no_reparse(clean_target, error_code="invalid_target")
            check_ancestors_no_reparse(staging_dir, error_code="unsafe_archive")
            if (_path_identity(clean_target.parent) != parent_identity
                    or clean_target.parent.resolve(strict=True) != parent_real
                    or _path_identity(staging_dir) != stage_identity):
                raise DownloadError(400, "invalid_target", "目标父目录或暂存目录发生改变，已中止安装。")
            expected_target_real = parent_real / clean_target.name

            _check_cancelled(job)
            if os.path.lexists(clean_target):
                if is_reparse_point(clean_target):
                    raise DownloadError(400, "invalid_target", "目标路径包含符号链接或重解析点，已保留现有路径。")
                if not clean_target.is_dir():
                    raise DownloadError(400, "invalid_target", "目标路径已存在且不是目录，已保留原文件。")
                with os.scandir(clean_target) as it:
                    if any(True for _ in it):
                        raise DownloadError(409, "target_not_empty", "目标目录非空，已保留现有安装，请选择空目录。")
                try:
                    os.rmdir(clean_target)
                except OSError as exc:
                    if os.path.lexists(clean_target) and clean_target.is_dir():
                        with os.scandir(clean_target) as it:
                            if any(True for _ in it):
                                raise DownloadError(
                                    409, "target_not_empty", "目标目录非空，已保留现有安装，请选择空目录。"
                                ) from exc
                    raise DownloadError(
                        409, "install_failed", "目标目录正被其他程序占用，无法原子替换，请关闭占用后重试。"
                    ) from exc

            try:
                os.rename(staging_dir, clean_target)
            except OSError as exc:
                if os.path.lexists(clean_target):
                    raise DownloadError(409, "target_not_empty", "目标目录已变化，已保留现有路径。") from exc
                raise DownloadError(409, "install_failed", "无法原子写入目标目录。") from exc
            actual_target_real = clean_target.resolve(strict=True)
            if actual_target_real != expected_target_real or _path_identity(clean_target) != stage_identity:
                raise DownloadError(400, "invalid_target", "安装后目录真实路径校验不一致。")
            return clean_target
        except BaseException as exc:
            if os.path.lexists(staging_dir):
                try:
                    check_ancestors_no_reparse(staging_dir, error_code="unsafe_archive")
                    if _path_identity(staging_dir) != stage_identity or _path_identity(staging_dir.parent) != parent_identity:
                        raise OSError("staging directory identity changed")
                    warn = safe_delete_staging(staging_dir)
                except (DownloadError, OSError):
                    warn = "暂存目录路径发生变化，已停止清理，请检查原暂存目录。"
                if warn:
                    _record_cleanup_warning(job, warn)
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                raise DownloadError(507, "insufficient_space", "目标盘空间不足，无法完整解压安装包。") from None
            raise
