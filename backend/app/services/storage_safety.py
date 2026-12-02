"""Filesystem safety, reparse-point guards, and hardlink accounting for storage ops."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable


_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_READONLY_ATTR = getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x1)


def is_safe_segment(name: str) -> bool:
    """True when ``name`` is a plain single path component without traversal."""
    if not isinstance(name, str) or not name or name in (".", ".."):
        return False
    return not any(ch in name for ch in ("/", "\\", ":", "\x00"))


def is_checked_absolute_path(path: Path | str) -> bool:
    """Return True when ``path`` is a checked absolute path without traversal or device syntax."""
    raw = str(path)
    if not raw or "\x00" in raw:
        return False
    if raw.startswith("\\\\?\\") or raw.startswith("\\\\.\\") or raw.startswith("//?/"):
        return False
    p = Path(raw)
    if not p.is_absolute():
        return False
    parts = raw.replace("/", "\\").split("\\")
    for idx, seg in enumerate(parts):
        if seg in (".", ".."):
            return False
        if idx > 0 and ":" in seg:
            return False
    if os.name == "nt":
        drive, tail = os.path.splitdrive(raw)
        if not drive or not tail.startswith(("\\", "/")):
            return False
    return True


def lstat_exists(path: Path) -> bool:
    """Return True if ``path`` exists as a directory entry (including dangling links/junctions)."""
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def is_reparse_point(path: Path) -> bool:
    """Return True for symlinks, Windows NTFS junctions, and any reparse point."""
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


def entry_is_reparse(entry: os.DirEntry[str]) -> tuple[bool, os.stat_result]:
    """Return ``(is_reparse, lstat_result)`` for a scandir entry without following links."""
    st = entry.stat(follow_symlinks=False)
    is_junc = getattr(entry, "is_junction", None)
    if entry.is_symlink() or (is_junc is not None and is_junc()):
        return True, st
    if getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR:
        return True, st
    if stat.S_ISLNK(st.st_mode):
        return True, st
    return False, st


def check_ancestors_no_reparse(path: Path) -> tuple[bool, str | None]:
    """Check ``path`` and all existing ancestors up to root for reparse points."""
    if not is_checked_absolute_path(path):
        return False, f"路径不是有效的绝对路径：{path}"
    cur = Path(os.path.abspath(str(path)))
    chain = [cur, *cur.parents]
    for ancestor in chain:
        try:
            os.lstat(ancestor)
        except FileNotFoundError:
            continue
        except OSError:
            return False, f"无法访问路径：{ancestor}"
        try:
            if is_reparse_point(ancestor):
                return False, f"路径包含符号链接或重解析点：{ancestor}"
        except OSError:
            return False, f"无法校验路径属性：{ancestor}"
    return True, None


def scan_subtree_safe(root: Path) -> tuple[list[tuple[Path, os.stat_result]], list[str], bool]:
    """Walk ``root`` using ``os.scandir`` without entering symlinks or junctions.

    Returns ``(files_with_lstat, warnings, complete)``.
    """
    files: list[tuple[Path, os.stat_result]] = []
    warnings: list[str] = []
    complete = True

    try:
        if is_reparse_point(root):
            return [], [f"跳过链接或重解析点目录：{root}"], False
    except FileNotFoundError:
        return [], [], True
    except OSError as exc:
        return [], [f"无法读取目录 {root}：{exc}"], False

    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            complete = False
            warnings.append(f"无法读取目录 {current}：{exc}")
            continue

        for entry in entries:
            entry_path = Path(entry.path)
            try:
                reparse, st = entry_is_reparse(entry)
            except OSError as exc:
                complete = False
                warnings.append(f"无法读取文件属性 {entry_path}：{exc}")
                continue
            if reparse:
                complete = False
                warnings.append(f"跳过符号链接或重解析点：{entry_path}")
                continue
            if stat.S_ISDIR(st.st_mode):
                stack.append(entry_path)
            elif stat.S_ISREG(st.st_mode):
                # DirEntry.stat() on Windows leaves st_dev/st_ino/st_nlink as 0; use os.lstat for real inode/hardlink info.
                try:
                    full_st = os.lstat(entry_path)
                except OSError as exc:
                    complete = False
                    warnings.append(f"无法读取文件信息 {entry_path}：{exc}")
                    continue
                if (getattr(full_st, "st_file_attributes", 0) & _REPARSE_ATTR) or stat.S_ISLNK(full_st.st_mode):
                    complete = False
                    warnings.append(f"跳过符号链接或重解析点：{entry_path}")
                    continue
                files.append((entry_path, full_st))
            else:
                complete = False
                warnings.append(f"跳过特殊文件项：{entry_path}")
    return files, warnings, complete


def validate_direct_profile_child(
    data_dir: Path,
    profile_id: str,
    category: str,
    item_id: str,
) -> tuple[Path | None, list[tuple[Path, os.stat_result]], str | None]:
    """Verify a build or run directory is a real, non-reparse direct child inside ``data_dir``.

    Checks ancestors (including ``data_dir`` and its parents), path canonical identity,
    and all descendants. Returns ``(target_path, file_lstats, error_reason)``.
    """
    if not is_safe_segment(profile_id) or not is_safe_segment(item_id) or category not in ("builds", "runs"):
        return None, [], "目录名称不合法。"

    abs_data = Path(os.path.abspath(str(data_dir)))
    target = abs_data / "profiles" / profile_id / category / item_id

    ok, err = check_ancestors_no_reparse(target)
    if not ok:
        return None, [], err or "路径包含符号链接或重解析点。"

    try:
        st = os.lstat(target)
    except OSError:
        return None, [], "目标目录不存在或无法访问。"

    if not stat.S_ISDIR(st.st_mode):
        return None, [], "目标不是真实目录。"

    try:
        real_data = abs_data.resolve()
        real_target = target.resolve()
        expected_real = real_data / "profiles" / profile_id / category / item_id
        if os.path.normcase(str(real_target)) != os.path.normcase(str(expected_real)):
            return None, [], "目标真实路径与预期位置不一致。"
        if not real_target.is_relative_to(real_data):
            return None, [], "目标路径超出 Studio 数据目录。"
    except OSError:
        return None, [], "无法解析目标真实路径。"

    files, warnings, complete = scan_subtree_safe(target)
    if not complete:
        return None, [], warnings[0] if warnings else "目标目录包含链接或不可读取文件。"

    return target, files, None


def has_readonly_descendant(root: Path) -> bool:
    """Return True if any file inside ``root`` has Windows READONLY attribute or cannot be lstat-ed."""
    files, _, complete = scan_subtree_safe(root)
    if not complete:
        return True
    for _, st in files:
        if getattr(st, "st_file_attributes", 0) & _READONLY_ATTR:
            return True
    return False


def verify_staging_root(data_dir: Path, *, create: bool = False) -> tuple[Path | None, str | None]:
    """Verify ``data_dir/.storage-staging`` and its ancestors/resolved target without following reparse points."""
    if not is_checked_absolute_path(data_dir):
        return None, "数据目录不是有效的绝对路径。"
    abs_data = Path(os.path.abspath(str(data_dir)))
    ok_data, err_data = check_ancestors_no_reparse(abs_data)
    if not ok_data:
        return None, err_data or "数据目录路径包含符号链接或重解析点。"
    try:
        d_st = os.lstat(abs_data)
    except OSError:
        return None, "数据目录不存在或无法访问。"
    if not stat.S_ISDIR(d_st.st_mode) or is_reparse_point(abs_data):
        return None, "数据目录不是有效的真实目录。"

    staging_root = abs_data / ".storage-staging"
    ok_stg, err_stg = check_ancestors_no_reparse(staging_root)
    if not ok_stg:
        return None, err_stg or "暂存目录路径包含符号链接或重解析点。"

    try:
        s_st = os.lstat(staging_root)
    except FileNotFoundError:
        if not create:
            return staging_root, None
        try:
            os.mkdir(staging_root)
        except FileExistsError:
            pass
        except OSError:
            return None, "无法创建暂存目录。"
        ok_stg_after, err_stg_after = check_ancestors_no_reparse(staging_root)
        if not ok_stg_after:
            return None, err_stg_after or "暂存目录包含符号链接或重解析点。"
        try:
            s_st = os.lstat(staging_root)
        except OSError:
            return None, "无法验证新建的暂存目录。"
    except OSError:
        return None, "无法访问暂存目录。"

    if not stat.S_ISDIR(s_st.st_mode) or is_reparse_point(staging_root):
        return None, "暂存目录不是真实目录或包含重解析点。"

    try:
        real_data = abs_data.resolve()
        real_stg = staging_root.resolve()
        expected_stg = real_data / ".storage-staging"
        if os.path.normcase(str(real_stg)) != os.path.normcase(str(expected_stg)) or not real_stg.is_relative_to(real_data):
            return None, "暂存目录真实路径与预期位置不一致。"
    except OSError:
        return None, "无法解析暂存目录真实路径。"

    return staging_root, None


def verify_move_endpoints(
    data_dir: Path,
    src: Path,
    dst: Path,
    *,
    expected_src: Path,
    expected_dst_parent: Path,
) -> tuple[bool, str | None]:
    """Verify staging root, ancestors, descendants, and resolved targets immediately before a move."""
    staging_root, stg_err = verify_staging_root(data_dir, create=False)
    if staging_root is None:
        return False, stg_err or "暂存目录校验失败。"
    if not is_checked_absolute_path(src) or not is_checked_absolute_path(dst):
        return False, "移动路径不是有效的绝对路径。"

    ok_src_anc, err_src_anc = check_ancestors_no_reparse(src)
    if not ok_src_anc:
        return False, err_src_anc or "源路径包含符号链接或重解析点。"
    ok_dst_anc, err_dst_anc = check_ancestors_no_reparse(dst)
    if not ok_dst_anc:
        return False, err_dst_anc or "目标路径包含符号链接或重解析点。"

    try:
        src_st = os.lstat(src)
    except OSError:
        return False, "源目录不存在或无法访问。"
    if not stat.S_ISDIR(src_st.st_mode) or is_reparse_point(src):
        return False, "源目录不是真实目录或包含重解析点。"

    try:
        parent_st = os.lstat(dst.parent)
    except OSError:
        return False, "目标父目录不存在或无法访问。"
    if not stat.S_ISDIR(parent_st.st_mode) or is_reparse_point(dst.parent):
        return False, "目标父目录不是真实目录或包含重解析点。"

    if lstat_exists(dst):
        return False, "目标位置已存在文件或目录。"

    try:
        real_src = src.resolve()
        real_expected_src = expected_src.resolve()
        if os.path.normcase(str(real_src)) != os.path.normcase(str(real_expected_src)):
            return False, "源目录真实路径与预期位置不一致。"
        real_dst_parent = dst.parent.resolve()
        real_expected_parent = expected_dst_parent.resolve()
        if os.path.normcase(str(real_dst_parent)) != os.path.normcase(str(real_expected_parent)):
            return False, "目标父目录真实路径与预期位置不一致。"
        if real_dst_parent == real_src or real_dst_parent.is_relative_to(real_src):
            return False, "目标路径不能位于源目录内部。"
    except OSError:
        return False, "无法解析移动目录的真实路径。"

    _, warnings, complete = scan_subtree_safe(src)
    if not complete:
        return False, warnings[0] if warnings else "源目录包含链接或不可读取文件。"

    return True, None


def write_json_atomic(path: Path, payload: Any) -> None:
    """Atomically persist JSON metadata with ancestor/reparse checks and fsync."""
    ok_anc, err_anc = check_ancestors_no_reparse(path)
    if not ok_anc:
        raise OSError(err_anc or f"路径不安全：{path}")
    if lstat_exists(path) and is_reparse_point(path):
        raise OSError(f"目标文件是链接或重解析点：{path}")
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    tmp_path = path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if lstat_exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _collect_dirs_safe(root: Path) -> tuple[list[str], str | None]:
    dirs: list[str] = []
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return [], "无法枚举目录内容。"
        for entry in entries:
            epath = Path(entry.path)
            try:
                reparse, st = entry_is_reparse(entry)
            except OSError:
                return [], "无法读取目录属性。"
            if reparse:
                return [], f"目录包含符号链接或重解析点：{epath}"
            if stat.S_ISDIR(st.st_mode):
                rel = epath.relative_to(root).as_posix()
                dirs.append(rel)
                stack.append(epath)
    dirs.sort(key=lambda rel: (len(Path(rel).parts), os.path.normcase(rel)))
    return dirs, None


def clone_tree_recoverable(
    src: Path,
    dst: Path,
    *,
    free_space_check: Callable[[int], bool] | None = None,
) -> tuple[list[str], list[dict[str, Any]], list[tuple[int, int, int, int]], str | None]:
    """Create a complete verified backup of ``src`` at ``dst`` using hardlinks with checked-space copy fallback."""
    ok_src, err_src = check_ancestors_no_reparse(src)
    if not ok_src:
        return [], [], [], err_src or "源目录路径包含重解析点。"
    ok_dst, err_dst = check_ancestors_no_reparse(dst)
    if not ok_dst:
        return [], [], [], err_dst or "备份目录路径包含重解析点。"
    if lstat_exists(dst):
        return [], [], [], "备份目标目录已存在。"

    files, warnings, complete = scan_subtree_safe(src)
    if not complete:
        return [], [], [], warnings[0] if warnings else "源目录包含链接或不可读取文件。"

    manifest_dirs, dir_err = _collect_dirs_safe(src)
    if dir_err is not None:
        return [], [], [], dir_err

    try:
        os.mkdir(dst)
    except OSError:
        return [], [], [], "无法创建备份目录。"

    for rel_dir in manifest_dirs:
        try:
            os.mkdir(dst / rel_dir)
        except OSError:
            return [], [], [], "无法创建备份子目录。"

    files_sorted = sorted(files, key=lambda item: os.path.normcase(item[0].relative_to(src).as_posix()))
    remaining_bytes = sum(max(0, int(st.st_size)) for _, st in files_sorted)
    orig_records: list[tuple[int, int, int, int]] = []
    manifest_files: list[dict[str, Any]] = []

    for src_file, st in files_sorted:
        try:
            if is_reparse_point(src_file):
                return [], [], [], f"发现符号链接或重解析点：{src_file}"
            cur_st = os.lstat(src_file)
            if not stat.S_ISREG(cur_st.st_mode) or (getattr(cur_st, "st_file_attributes", 0) & _REPARSE_ATTR):
                return [], [], [], f"发现非普通文件：{src_file}"
        except OSError:
            return [], [], [], "文件正在被其他程序占用或无法访问。"

        rel = src_file.relative_to(src).as_posix()
        dst_file = dst / rel
        file_size = int(cur_st.st_size)
        orig_records.append((int(cur_st.st_dev), int(cur_st.st_ino), file_size, int(cur_st.st_nlink)))

        link_mode = "hardlink"
        digest = ""
        try:
            os.link(src_file, dst_file)
            with open(dst_file, "rb") as fh:
                digest = hashlib.file_digest(fh, "sha256").hexdigest()
        except OSError:
            # Remove any partial link if hash read failed after os.link
            try:
                if lstat_exists(dst_file):
                    os.unlink(dst_file)
            except OSError:
                pass
            if free_space_check is not None and not free_space_check(remaining_bytes):
                return [], [], [], "磁盘可用空间不足，无法安全创建恢复备份。"
            link_mode = "copy"
            hasher = hashlib.sha256()
            copied = 0
            try:
                with open(src_file, "rb") as in_fh, open(dst_file, "wb") as out_fh:
                    while True:
                        chunk = in_fh.read(1024 * 1024)
                        if not chunk:
                            break
                        hasher.update(chunk)
                        out_fh.write(chunk)
                        copied += len(chunk)
                    out_fh.flush()
                    os.fsync(out_fh.fileno())
                if copied != file_size:
                    return [], [], [], "备份复制过程中文件大小发生变化。"
                try:
                    shutil.copystat(src_file, dst_file, follow_symlinks=False)
                except OSError:
                    pass
                digest = hasher.hexdigest()
            except OSError:
                return [], [], [], "备份文件时遇到权限或占用错误，已中止删除。"

        remaining_bytes = max(0, remaining_bytes - file_size)
        manifest_files.append({
            "rel": rel,
            "size": file_size,
            "sha256": digest,
            "link_mode": link_mode,
        })

    for rel_dir in reversed(manifest_dirs):
        try:
            shutil.copystat(src / rel_dir, dst / rel_dir, follow_symlinks=False)
        except OSError:
            pass
    try:
        shutil.copystat(src, dst, follow_symlinks=False)
    except OSError:
        pass

    return manifest_dirs, manifest_files, orig_records, None


def verify_tree_against_manifest(
    root: Path,
    manifest_dirs: list[str],
    manifest_files: list[dict[str, Any]],
) -> tuple[bool, str | None]:
    """Verify ``root`` exactly matches ``manifest_dirs`` and every file's size and SHA-256."""
    ok_anc, err_anc = check_ancestors_no_reparse(root)
    if not ok_anc:
        return False, err_anc or "目录路径包含符号链接或重解析点。"
    try:
        st = os.lstat(root)
    except OSError:
        return False, "待校验目录不存在或无法访问。"
    if not stat.S_ISDIR(st.st_mode) or is_reparse_point(root):
        return False, "待校验目录不是真实目录。"

    try:
        real_root = root.resolve()
    except OSError:
        return False, "无法解析目录真实路径。"

    scanned_files, warnings, complete = scan_subtree_safe(root)
    if not complete:
        return False, warnings[0] if warnings else "目录包含符号链接或不可读取文件。"

    for rel_dir in manifest_dirs:
        if not isinstance(rel_dir, str) or not rel_dir or "\\" in rel_dir or "\x00" in rel_dir:
            return False, "恢复目录清单格式无效。"
        parts = rel_dir.split("/")
        if any(not is_safe_segment(seg) for seg in parts):
            return False, "恢复目录清单包含非法路径段。"
        dpath = root.joinpath(*parts)
        try:
            dst_st = os.lstat(dpath)
            if not stat.S_ISDIR(dst_st.st_mode) or is_reparse_point(dpath):
                return False, f"恢复目录缺失或异常：{rel_dir}"
            if not dpath.resolve().is_relative_to(real_root):
                return False, "恢复目录超出边界。"
        except OSError:
            return False, f"恢复目录缺失：{rel_dir}"

    expected_by_rel: dict[str, tuple[int, str]] = {}
    for item in manifest_files:
        if not isinstance(item, dict):
            return False, "恢复文件清单格式无效。"
        rel = item.get("rel")
        size = item.get("size")
        sha256 = item.get("sha256")
        if (
            not isinstance(rel, str)
            or not rel
            or "\\" in rel
            or "\x00" in rel
            or isinstance(size, bool)
            or not isinstance(size, int)
            or size < 0
            or not isinstance(sha256, str)
            or len(sha256) != 64
        ):
            return False, "恢复文件清单字段无效。"
        parts = rel.split("/")
        if any(not is_safe_segment(seg) for seg in parts):
            return False, "恢复文件清单包含非法路径段。"
        expected_by_rel[rel] = (size, sha256.lower())

    actual_rels = {fpath.relative_to(root).as_posix() for fpath, _ in scanned_files}
    if actual_rels != set(expected_by_rel):
        return False, "恢复文件集合与清单不一致。"

    for rel, (exp_size, exp_sha) in expected_by_rel.items():
        fpath = root.joinpath(*rel.split("/"))
        try:
            fst = os.lstat(fpath)
            if not stat.S_ISREG(fst.st_mode) or is_reparse_point(fpath):
                return False, f"恢复文件类型异常：{rel}"
            if int(fst.st_size) != exp_size:
                return False, f"恢复文件大小不匹配：{rel}"
            if not fpath.resolve().is_relative_to(real_root):
                return False, "恢复文件超出边界。"
            with open(fpath, "rb") as fh:
                actual_sha = hashlib.file_digest(fh, "sha256").hexdigest().lower()
            if actual_sha != exp_sha:
                return False, f"恢复文件校验和不匹配：{rel}"
        except OSError:
            return False, f"无法校验恢复文件：{rel}"

    return True, None


def safe_delete_tree(
    root: Path,
    *,
    manifest_last: bool = True,
    confined_to: Path | None = None,
) -> tuple[list[tuple[int, int, int, int]], str | None]:
    """Delete ``root`` bottom-up without following symlinks/junctions.

    Returns ``(unlinked_file_records, error_reason)`` where each record is
    ``(st_dev, st_ino, st_size, st_nlink)`` captured immediately before ``unlink()``.
    """
    unlinked: list[tuple[int, int, int, int]] = []
    ok, err = check_ancestors_no_reparse(root)
    if not ok:
        return unlinked, err or "路径包含不安全的重解析点。"

    if confined_to is not None:
        ok_conf, err_conf = check_ancestors_no_reparse(confined_to)
        if not ok_conf:
            return unlinked, err_conf or "限定目录路径不安全。"
        try:
            if not root.resolve().is_relative_to(confined_to.resolve()):
                return unlinked, "待删除目录超出允许范围。"
        except OSError:
            return unlinked, "无法验证待删除目录范围。"

    files, warnings, complete = scan_subtree_safe(root)
    if not complete:
        return unlinked, warnings[0] if warnings else "目录包含符号链接或无法读取的项。"

    # Collect subdirectories bottom-up using scandir (guaranteed no reparse points from scan)
    dirs: list[Path] = []
    dir_stack: list[Path] = [root]
    while dir_stack:
        current = dir_stack.pop()
        dirs.append(current)
        try:
            with os.scandir(current) as it:
                for entry in it:
                    reparse, st = entry_is_reparse(entry)
                    if reparse:
                        return unlinked, f"发现符号链接或重解析点，已中止删除：{entry.path}"
                    if stat.S_ISDIR(st.st_mode):
                        dir_stack.append(Path(entry.path))
        except OSError:
            return unlinked, "文件或目录正在被占用或无法访问。"

    manifest_path = root / "manifest.json"
    manifest_norm = os.path.normcase(os.path.abspath(str(manifest_path))) if manifest_last else ""
    deferred_manifest: Path | None = None

    # Delete deepest files first deterministically, holding manifest.json until last
    files_sorted = sorted(
        files,
        key=lambda item: (-len(item[0].parts), os.path.normcase(str(item[0]))),
    )
    for file_path, _ in files_sorted:
        if manifest_norm and os.path.normcase(os.path.abspath(str(file_path))) == manifest_norm:
            deferred_manifest = file_path
            continue
        try:
            if is_reparse_point(file_path):
                return unlinked, f"发现符号链接或重解析点，已中止删除：{file_path}"
            st = os.lstat(file_path)
            if not stat.S_ISREG(st.st_mode):
                return unlinked, f"发现非普通文件项，已中止删除：{file_path}"
            os.unlink(file_path)
            unlinked.append((int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_nlink)))
        except OSError:
            return unlinked, "文件正在被其他程序占用或无权限删除，请关闭占用后重试。"

    # Delete empty subdirectories bottom-up (excluding root until manifest is removed)
    for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        if d == root:
            continue
        try:
            if is_reparse_point(d):
                return unlinked, f"发现符号链接或重解析点，已中止删除：{d}"
            os.rmdir(d)
        except OSError:
            return unlinked, "目录正在被占用或非空，无法安全删除。"

    if deferred_manifest is not None:
        try:
            if is_reparse_point(deferred_manifest):
                return unlinked, f"发现符号链接或重解析点，已中止删除：{deferred_manifest}"
            st = os.lstat(deferred_manifest)
            os.unlink(deferred_manifest)
            unlinked.append((int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_nlink)))
        except OSError:
            return unlinked, "清单文件被占用或无法删除。"

    try:
        if is_reparse_point(root):
            return unlinked, f"发现符号链接或重解析点，已中止删除：{root}"
        os.rmdir(root)
    except OSError:
        return unlinked, "目录正在被占用或无法移除。"

    return unlinked, None


def conservative_freed_bytes(unlinked_records: Iterable[tuple[int, int, int, int]]) -> int:
    """Count bytes that were verifiably freed by exhausting all hardlinks to an inode."""
    total = 0
    by_inode: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for dev, ino, size, nlink in unlinked_records:
        if size <= 0 or nlink <= 0:
            continue
        if ino == 0:
            if nlink == 1:
                total += size
            continue
        by_inode.setdefault((dev, ino), []).append((size, nlink))

    for items in by_inode.values():
        max_nlink = max(nlink for _, nlink in items)
        if len(items) == max_nlink:
            total += items[0][0]
    return total
