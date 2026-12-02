"""Storage usage accounting, bounded build cleanup, and safe single-run deletion."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lxml import etree

from ..config import PATHS, SETTINGS
from ..db import db_path
from . import jobs
from .storage_safety import (
    check_ancestors_no_reparse,
    clone_tree_recoverable,
    conservative_freed_bytes,
    entry_is_reparse,
    has_readonly_descendant,
    is_checked_absolute_path,
    is_reparse_point,
    is_safe_segment,
    lstat_exists,
    safe_delete_tree,
    scan_subtree_safe,
    validate_direct_profile_child,
    verify_move_endpoints,
    verify_staging_root,
    verify_tree_against_manifest,
    write_json_atomic,
)

_PROFILE_ID_RE = re.compile(r"[A-Za-z0-9_-]+")
_RUN_ID_RE = re.compile(r"[A-Za-z0-9_-]+")
_BUILD_PATH_IN_PROFILE_RE = re.compile(r"(?:^|[\\/])profiles[\\/]([^\\/]+)[\\/]builds[\\/]([^\\/]+)(?:$|[\\/])", re.IGNORECASE)
_BUILD_PATH_ANY_RE = re.compile(r"(?:^|[\\/])builds[\\/]([^\\/]+)(?:$|[\\/])", re.IGNORECASE)
_RUN_API_URL_RE = re.compile(r"/api/runs/([A-Za-z0-9_-]+)(?:$|[/?#])")
_RESULT_API_URL_RE = re.compile(r"/api/results/([^/?#]+)(?:/|$|[?#])")
_TERMINAL_BUILD_STATUSES = {"success", "failed", "cancelled"}

_PREVIEW_LOCK = threading.Lock()
_PREVIEW_STORE: OrderedDict[str, dict[str, Any]] = OrderedDict()
_PREVIEW_MAX_ENTRIES = 128
_PREVIEW_TTL_SECONDS = 1800.0


class StorageApiError(RuntimeError):
    """Structured business error returned as JSON with top-level code/detail."""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        **extra: Any,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.extra = extra


def _norm_path_key(value: str | Path) -> str:
    return os.path.normcase(os.path.abspath(os.path.normpath(str(value))))


def _is_baseline_xml_path(value: str) -> bool:
    norm = value.replace("\\", "/").strip().rstrip("/")
    if not norm:
        return False
    try:
        if _norm_path_key(value) == _norm_path_key(PATHS.baseline_xml):
            return True
    except (OSError, ValueError):
        pass
    return norm.casefold().endswith("/input/gcamdata/xml") or norm.casefold() == "input/gcamdata/xml"


def _parse_iso_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _iter_direct_entries(folder: Path) -> tuple[list[os.DirEntry[str]], list[str], bool]:
    try:
        with os.scandir(folder) as it:
            return sorted(it, key=lambda e: e.name), [], True
    except FileNotFoundError:
        return [], [], True
    except OSError as exc:
        return [], [f"无法读取目录 {folder}：{exc}"], False


def _add_warning(warnings: list[str], message: str) -> None:
    if message and message not in warnings:
        warnings.append(message)


def _record_build_ref_from_path(
    path_str: str,
    owner_pid: str,
    protected_pairs: set[tuple[str, str]],
    protected_any_bids: set[str],
    protected_xml_dirs: set[str],
    unsafe_profiles: set[str],
    *,
    strict_unknown: bool,
    warnings: list[str],
    context: str,
) -> bool:
    """Inspect a path string (xml_dir / build_dir / config entry) for build references."""
    text = path_str.strip()
    if not text:
        return True
    if _is_baseline_xml_path(text):
        return True

    matched = False
    m_prof = _BUILD_PATH_IN_PROFILE_RE.search(text)
    if m_prof:
        ref_pid, ref_bid = m_prof.group(1), m_prof.group(2)
        if is_safe_segment(ref_pid) and is_safe_segment(ref_bid):
            protected_pairs.add((ref_pid, ref_bid))
            if owner_pid and owner_pid != ref_pid:
                protected_pairs.add((owner_pid, ref_bid))
            matched = True
        else:
            _add_warning(warnings, f"{context} 包含异常构建路径引用。")
            return False

    m_any = _BUILD_PATH_ANY_RE.search(text)
    if m_any:
        ref_bid = m_any.group(1)
        if is_safe_segment(ref_bid):
            if owner_pid:
                protected_pairs.add((owner_pid, ref_bid))
            else:
                protected_any_bids.add(ref_bid)
            matched = True
        else:
            _add_warning(warnings, f"{context} 包含异常构建目录名。")
            return False

    try:
        if Path(text).is_absolute():
            protected_xml_dirs.add(_norm_path_key(text))
            return True
    except (OSError, ValueError):
        pass

    if matched:
        return True

    if strict_unknown:
        _add_warning(warnings, f"{context} 引用了无法解析的 XML 目录：{text}")
        if owner_pid:
            unsafe_profiles.add(owner_pid)
        return False
    return True


def _extract_refs_from_dict(
    payload: dict[str, Any],
    owner_pid: str,
    protected_pairs: set[tuple[str, str]],
    protected_any_bids: set[str],
    protected_xml_dirs: set[str],
    unsafe_profiles: set[str],
    warnings: list[str],
    context: str,
) -> bool:
    """Extract build_id / xml_dir / build_dir / preflight.source references from manifest or SQLite meta."""
    ok = True
    containers: list[dict[str, Any]] = [payload]
    preflight = payload.get("preflight")
    if isinstance(preflight, dict) and isinstance(preflight.get("source"), dict):
        containers.append(preflight["source"])
    elif "preflight" in payload and preflight is not None and not isinstance(preflight, dict):
        _add_warning(warnings, f"{context} 的 preflight 元数据格式无效。")
        ok = False

    for container in containers:
        if "build_id" in container and container["build_id"] is not None:
            bid = container["build_id"]
            if not isinstance(bid, str):
                _add_warning(warnings, f"{context} 的 build_id 类型无效。")
                ok = False
            elif bid.strip():
                clean_bid = bid.strip()
                if not is_safe_segment(clean_bid):
                    _add_warning(warnings, f"{context} 的 build_id 非法。")
                    ok = False
                elif owner_pid:
                    protected_pairs.add((owner_pid, clean_bid))
                else:
                    protected_any_bids.add(clean_bid)

        for path_key in ("xml_dir", "build_dir"):
            if path_key in container and container[path_key] is not None:
                val = container[path_key]
                if not isinstance(val, str):
                    _add_warning(warnings, f"{context} 的 {path_key} 类型无效。")
                    ok = False
                elif val.strip():
                    if not _record_build_ref_from_path(
                        val,
                        owner_pid,
                        protected_pairs,
                        protected_any_bids,
                        protected_xml_dirs,
                        unsafe_profiles,
                        strict_unknown=True,
                        warnings=warnings,
                        context=context,
                    ):
                        ok = False

        if "config" in container and container["config"] is not None:
            cfg = container["config"]
            if not isinstance(cfg, str):
                _add_warning(warnings, f"{context} 的 config 字段类型无效。")
                ok = False
            elif cfg.strip():
                _record_build_ref_from_path(
                    cfg,
                    owner_pid,
                    protected_pairs,
                    protected_any_bids,
                    protected_xml_dirs,
                    unsafe_profiles,
                    strict_unknown=False,
                    warnings=warnings,
                    context=context,
                )
    return ok


def _scan_config_xml_build_refs(
    config_path: Path,
    owner_pid: str,
    protected_pairs: set[tuple[str, str]],
    protected_any_bids: set[str],
    protected_xml_dirs: set[str],
    unsafe_profiles: set[str],
    warnings: list[str],
) -> bool:
    try:
        if is_reparse_point(config_path):
            _add_warning(warnings, f"运行配置存在链接或重解析点：{config_path}")
            return False
        raw = config_path.read_bytes()
    except FileNotFoundError:
        return True
    except OSError as exc:
        _add_warning(warnings, f"无法读取运行配置 {config_path}：{exc}")
        return False

    try:
        root = etree.fromstring(raw, etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True))
        for node in root.findall(".//Value"):
            text = (node.text or "").strip()
            if text and ("builds" in text.lower() or "xml" in text.lower()):
                _record_build_ref_from_path(
                    text,
                    owner_pid,
                    protected_pairs,
                    protected_any_bids,
                    protected_xml_dirs,
                    unsafe_profiles,
                    strict_unknown=False,
                    warnings=warnings,
                    context=f"运行配置 {config_path.name}",
                )
        return True
    except etree.XMLSyntaxError:
        text = raw.decode("utf-8", errors="replace")
        for m in _BUILD_PATH_IN_PROFILE_RE.finditer(text):
            if is_safe_segment(m.group(1)) and is_safe_segment(m.group(2)):
                protected_pairs.add((m.group(1), m.group(2)))
        for m in _BUILD_PATH_ANY_RE.finditer(text):
            if is_safe_segment(m.group(1)):
                if owner_pid:
                    protected_pairs.add((owner_pid, m.group(1)))
                else:
                    protected_any_bids.add(m.group(1))
        _add_warning(warnings, f"运行配置 XML 格式损坏：{config_path}")
        return False


def _collect_sqlite_references(
    data_dir: Path,
    protected_pairs: set[tuple[str, str]],
    protected_any_bids: set[str],
    protected_xml_dirs: set[str],
    unsafe_profiles: set[str],
    warnings: list[str],
) -> tuple[bool, bool, list[str]]:
    """Scan studio.db for ALL historical run/result references."""
    db_file = data_dir / "studio.db"
    if not db_file.exists():
        return True, False, []

    ok_anc, err_anc = check_ancestors_no_reparse(db_file)
    if not ok_anc:
        _add_warning(warnings, err_anc or "数据库路径包含不安全的重解析点。")
        return False, True, ["db:unsafe-path"]
    try:
        if is_reparse_point(db_file):
            _add_warning(warnings, f"数据库文件是链接或重解析点：{db_file}")
            return False, True, ["db:reparse"]
    except OSError as exc:
        _add_warning(warnings, f"无法读取数据库属性：{exc}")
        return False, True, ["db:lstat-error"]

    complete = True
    unsafe_all = False
    fp_items: list[str] = []
    run_profile_by_id: dict[str, str] = {}

    try:
        # The app uses rollback journaling. Even mode=ro can create sidecars for
        # a WAL database, so do not use an imported WAL index to authorize deletion.
        with db_file.open("rb") as db_header:
            if 2 in db_header.read(20)[18:20]:
                _add_warning(warnings, "数据库使用 WAL，已保守跳过构建清理。")
                return False, True, ["db:wal"]
        conn = sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True, timeout=5.0)
    except (OSError, sqlite3.Error) as exc:
        _add_warning(warnings, f"无法打开数据库索引：{exc}")
        return False, True, ["db:open-error"]

    try:
        conn.row_factory = sqlite3.Row
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

        if "profiles" in tables:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(profiles)").fetchall()}
            if "id" in cols and "meta" in cols:
                for row in conn.execute("SELECT id, meta FROM profiles").fetchall():
                    pid = str(row["id"] or "")
                    meta_raw = row["meta"]
                    if isinstance(meta_raw, str) and meta_raw.strip():
                        try:
                            meta_obj = json.loads(meta_raw)
                            if not isinstance(meta_obj, dict):
                                raise ValueError("not dict")
                        except Exception:
                            _add_warning(warnings, f"数据库情景元数据损坏：{pid or '未知'}")
                            complete = False
                            if pid:
                                unsafe_profiles.add(pid)
                            else:
                                unsafe_all = True

        if "runs" in tables:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
            select_cols = [c for c in ("id", "profile_id", "status", "build_id", "config_path", "db_path", "log_path", "meta") if c in cols]
            if select_cols:
                for row in conn.execute(f"SELECT {', '.join(select_cols)} FROM runs ORDER BY id").fetchall():
                    rid = str(row["id"] or "") if "id" in cols else ""
                    r_pid_val = row["profile_id"] if "profile_id" in cols else ""
                    if r_pid_val is not None and not isinstance(r_pid_val, str):
                        _add_warning(warnings, f"数据库运行记录 {rid} 的 profile_id 类型无效。")
                        complete = False
                        unsafe_all = True
                        continue
                    r_pid = (r_pid_val or "").strip()
                    if rid and r_pid:
                        run_profile_by_id[rid] = r_pid

                    fp_parts = [rid, r_pid]
                    if "build_id" in cols and row["build_id"] is not None:
                        bid_val = row["build_id"]
                        if not isinstance(bid_val, str):
                            _add_warning(warnings, f"数据库运行记录 {rid} 的 build_id 类型无效。")
                            complete = False
                            if r_pid:
                                unsafe_profiles.add(r_pid)
                            else:
                                unsafe_all = True
                        elif bid_val.strip():
                            clean_bid = bid_val.strip()
                            fp_parts.append(clean_bid)
                            if not is_safe_segment(clean_bid):
                                _add_warning(warnings, f"数据库运行记录 {rid} 包含非法 build_id。")
                                complete = False
                                if r_pid:
                                    unsafe_profiles.add(r_pid)
                                else:
                                    unsafe_all = True
                            elif r_pid:
                                protected_pairs.add((r_pid, clean_bid))
                            else:
                                protected_any_bids.add(clean_bid)

                    for pcol in ("config_path", "db_path", "log_path"):
                        if pcol in cols and row[pcol]:
                            pval = str(row[pcol])
                            fp_parts.append(pval)
                            _record_build_ref_from_path(
                                pval,
                                r_pid,
                                protected_pairs,
                                protected_any_bids,
                                protected_xml_dirs,
                                unsafe_profiles,
                                strict_unknown=False,
                                warnings=warnings,
                                context=f"数据库运行记录 {rid}",
                            )

                    if "meta" in cols and row["meta"] is not None:
                        meta_raw = row["meta"]
                        if isinstance(meta_raw, str) and meta_raw.strip():
                            fp_parts.append(hashlib.sha256(meta_raw.encode("utf-8", errors="replace")).hexdigest())
                            try:
                                meta_obj = json.loads(meta_raw)
                                if not isinstance(meta_obj, dict):
                                    raise ValueError("meta must be object")
                            except Exception:
                                _add_warning(warnings, f"数据库运行记录 {rid or '未知'} 的元数据损坏。")
                                complete = False
                                if r_pid:
                                    unsafe_profiles.add(r_pid)
                                else:
                                    unsafe_all = True
                                continue
                            if not _extract_refs_from_dict(
                                meta_obj,
                                r_pid,
                                protected_pairs,
                                protected_any_bids,
                                protected_xml_dirs,
                                unsafe_profiles,
                                warnings,
                                f"数据库运行记录 {rid or '未知'}",
                            ):
                                complete = False
                                if r_pid:
                                    unsafe_profiles.add(r_pid)
                                else:
                                    unsafe_all = True
                    fp_items.append("|".join(fp_parts))

        if "results" in tables:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(results)").fetchall()}
            select_cols = [c for c in ("id", "run_id", "path", "meta") if c in cols]
            if select_cols:
                for row in conn.execute(f"SELECT {', '.join(select_cols)} FROM results ORDER BY id").fetchall():
                    res_id = str(row["id"] or "") if "id" in cols else ""
                    res_rid = str(row["run_id"] or "") if "run_id" in cols else ""
                    owner_pid = run_profile_by_id.get(res_rid, "")
                    res_path = str(row["path"] or "") if "path" in cols else ""
                    fp_parts = [res_id, res_rid, res_path]
                    if res_path:
                        _record_build_ref_from_path(
                            res_path,
                            owner_pid,
                            protected_pairs,
                            protected_any_bids,
                            protected_xml_dirs,
                            unsafe_profiles,
                            strict_unknown=False,
                            warnings=warnings,
                            context=f"数据库结果记录 {res_id}",
                        )
                    if "meta" in cols and row["meta"] is not None:
                        meta_raw = row["meta"]
                        if isinstance(meta_raw, str) and meta_raw.strip():
                            fp_parts.append(hashlib.sha256(meta_raw.encode("utf-8", errors="replace")).hexdigest())
                            try:
                                meta_obj = json.loads(meta_raw)
                                if not isinstance(meta_obj, dict):
                                    raise ValueError("meta must be object")
                            except Exception:
                                _add_warning(warnings, f"数据库结果记录 {res_id or '未知'} 的元数据损坏。")
                                complete = False
                                if owner_pid:
                                    unsafe_profiles.add(owner_pid)
                                else:
                                    unsafe_all = True
                                continue
                            if not _extract_refs_from_dict(
                                meta_obj,
                                owner_pid,
                                protected_pairs,
                                protected_any_bids,
                                protected_xml_dirs,
                                unsafe_profiles,
                                warnings,
                                f"数据库结果记录 {res_id or '未知'}",
                            ):
                                complete = False
                                if owner_pid:
                                    unsafe_profiles.add(owner_pid)
                                else:
                                    unsafe_all = True
                    fp_items.append("|".join(fp_parts))
    except sqlite3.Error as exc:
        _add_warning(warnings, f"读取数据库索引失败：{exc}")
        return False, True, ["db:query-error"]
    finally:
        conn.close()

    return complete, unsafe_all, fp_items


def _inspect_storage(profile_filter: str | None = None, *, include_usage: bool = True) -> dict[str, Any]:
    """Scan Studio data directory and compute stats, protection sets, and cleanup candidates."""
    warnings: list[str] = []
    complete = True
    unsafe_all_profiles = False
    unsafe_profiles: set[str] = set()
    protected_pairs: set[tuple[str, str]] = set()
    protected_any_bids: set[str] = set()
    protected_xml_dirs: set[str] = set()
    run_fp_items: list[str] = []

    if not is_checked_absolute_path(PATHS.data):
        _add_warning(warnings, "数据目录路径不是有效的绝对路径。")
        complete = False
        unsafe_all_profiles = True

    raw_data_dir = Path(os.path.abspath(str(PATHS.data)))
    pending_warning = _pending_recovery_warning(raw_data_dir)
    if pending_warning:
        _add_warning(warnings, pending_warning)
        complete = False
        unsafe_all_profiles = True

    max_builds_raw = getattr(SETTINGS, "max_builds", 3)
    max_runs_raw = getattr(SETTINGS, "max_runs_kept", 20)
    if isinstance(max_builds_raw, bool) or not isinstance(max_builds_raw, int) or max_builds_raw < 0:
        _add_warning(warnings, "保留构建数量配置无效，已保守跳过构建清理。")
        complete = False
        unsafe_all_profiles = True
        max_builds = 0
    else:
        max_builds = max_builds_raw

    if isinstance(max_runs_raw, bool) or not isinstance(max_runs_raw, int) or max_runs_raw < 0:
        _add_warning(warnings, "保留运行数量提示配置无效。")
        complete = False
        max_runs_kept = 0
    else:
        max_runs_kept = max_runs_raw

    free_bytes: int | None
    try:
        probe_dir = raw_data_dir
        while not probe_dir.exists() and probe_dir != probe_dir.parent:
            probe_dir = probe_dir.parent
        free_bytes = int(shutil.disk_usage(str(probe_dir)).free)
    except OSError:
        free_bytes = None
        complete = False
        _add_warning(warnings, "无法读取数据目录所在磁盘的可用空间。")

    used_bytes = 0
    runs_bytes = 0
    builds_bytes = 0
    other_bytes = 0

    data_exists = lstat_exists(raw_data_dir)
    if data_exists and not unsafe_all_profiles:
        ok_data_anc, err_data_anc = check_ancestors_no_reparse(raw_data_dir)
        if not ok_data_anc:
            _add_warning(warnings, err_data_anc or "数据目录路径包含符号链接或重解析点。")
            complete = False
            unsafe_all_profiles = True
        elif include_usage:
            scanned_files, scan_warnings, scan_complete = scan_subtree_safe(raw_data_dir)
            for w in scan_warnings:
                _add_warning(warnings, w)
            if not scan_complete:
                complete = False

            inode_buckets: dict[tuple[int, int], tuple[str, int]] = {}
            bucket_rank = {"runs": 3, "builds": 2, "other": 1}
            for fpath, st in scanned_files:
                try:
                    rel_parts = fpath.relative_to(raw_data_dir).parts
                except ValueError:
                    rel_parts = ()
                if len(rel_parts) >= 4 and rel_parts[0] == "profiles" and rel_parts[2] == "runs":
                    bucket = "runs"
                elif len(rel_parts) >= 4 and rel_parts[0] == "profiles" and rel_parts[2] == "builds":
                    bucket = "builds"
                else:
                    bucket = "other"

                size = int(st.st_size)
                ino = int(st.st_ino)
                dev = int(st.st_dev)
                if ino == 0:
                    if bucket == "runs":
                        runs_bytes += size
                    elif bucket == "builds":
                        builds_bytes += size
                    else:
                        other_bytes += size
                    used_bytes += size
                else:
                    key = (dev, ino)
                    existing = inode_buckets.get(key)
                    if existing is None or bucket_rank[bucket] > bucket_rank[existing[0]]:
                        inode_buckets[key] = (bucket, size)

            for bucket, size in inode_buckets.values():
                if bucket == "runs":
                    runs_bytes += size
                elif bucket == "builds":
                    builds_bytes += size
                else:
                    other_bytes += size
                used_bytes += size

    if data_exists and not unsafe_all_profiles:
        db_ok, db_unsafe_all, db_fp = _collect_sqlite_references(
            raw_data_dir,
            protected_pairs,
            protected_any_bids,
            protected_xml_dirs,
            unsafe_profiles,
            warnings,
        )
        run_fp_items.extend(db_fp)
        if not db_ok:
            complete = False
        if db_unsafe_all:
            unsafe_all_profiles = True

    profiles_dir = raw_data_dir / "profiles"
    profile_entries: list[os.DirEntry[str]] = []
    if data_exists and profiles_dir.exists():
        ok_prof_anc, err_prof_anc = check_ancestors_no_reparse(profiles_dir)
        if not ok_prof_anc:
            _add_warning(warnings, err_prof_anc or "情景目录包含符号链接或重解析点。")
            complete = False
            unsafe_all_profiles = True
        else:
            entries, p_warns, p_ok = _iter_direct_entries(profiles_dir)
            for w in p_warns:
                _add_warning(warnings, w)
            if not p_ok:
                complete = False
                unsafe_all_profiles = True
            profile_entries = entries

    claimed_profile_ids: dict[str, list[str]] = {}
    discovered_profiles: list[tuple[str, Path]] = []
    for entry in profile_entries:
        p_path = Path(entry.path)
        try:
            reparse, st = entry_is_reparse(entry)
        except OSError as exc:
            _add_warning(warnings, f"无法读取情景目录属性 {p_path}：{exc}")
            complete = False
            unsafe_all_profiles = True
            continue
        if reparse:
            _add_warning(warnings, f"跳过包含链接的情景目录：{p_path}")
            complete = False
            unsafe_profiles.add(entry.name)
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        pid = entry.name
        if not _PROFILE_ID_RE.fullmatch(pid):
            _add_warning(warnings, f"情景目录名称不合法，已跳过清理：{pid}")
            complete = False
            unsafe_profiles.add(pid)
            continue
        discovered_profiles.append((pid, p_path))

        pjson = p_path / "profile.json"
        if pjson.exists():
            try:
                if is_reparse_point(pjson):
                    _add_warning(warnings, f"情景索引存在链接：{pjson}")
                    complete = False
                    unsafe_profiles.add(pid)
                else:
                    pmeta = json.loads(pjson.read_text(encoding="utf-8"))
                    if not isinstance(pmeta, dict):
                        raise ValueError("profile.json must be object")
                    declared = pmeta.get("id")
                    if declared is not None and str(declared).strip():
                        decl_str = str(declared).strip()
                        claimed_profile_ids.setdefault(decl_str, []).append(pid)
                        if decl_str != pid:
                            _add_warning(warnings, f"情景 {pid} 的元数据编号不一致（{decl_str}），已保守保护。")
                            complete = False
                            unsafe_profiles.add(pid)
            except Exception as exc:
                _add_warning(warnings, f"无法解析情景元数据 {pjson}：{exc}")
                complete = False
                unsafe_profiles.add(pid)

    for decl_id, owners in claimed_profile_ids.items():
        if len(owners) > 1:
            _add_warning(warnings, f"检测到重复情景编号 {decl_id}，已保守跳过清理。")
            complete = False
            for owner in owners:
                unsafe_profiles.add(owner)

    profile_run_counts: dict[str, int] = {}
    for pid, p_path in discovered_profiles:
        runs_dir = p_path / "runs"
        run_count = 0
        if runs_dir.exists():
            try:
                if is_reparse_point(runs_dir):
                    _add_warning(warnings, f"运行目录包含链接或重解析点：{runs_dir}")
                    complete = False
                    unsafe_profiles.add(pid)
                    profile_run_counts[pid] = 0
                    continue
            except OSError as exc:
                _add_warning(warnings, f"无法读取运行目录 {runs_dir}：{exc}")
                complete = False
                unsafe_profiles.add(pid)
                profile_run_counts[pid] = 0
                continue

            r_entries, r_warns, r_ok = _iter_direct_entries(runs_dir)
            for w in r_warns:
                _add_warning(warnings, w)
            if not r_ok:
                complete = False
                unsafe_profiles.add(pid)
            for rentry in r_entries:
                r_path = Path(rentry.path)
                try:
                    reparse, st = entry_is_reparse(rentry)
                except OSError as exc:
                    _add_warning(warnings, f"无法读取运行目录属性 {r_path}：{exc}")
                    complete = False
                    unsafe_profiles.add(pid)
                    continue
                if reparse:
                    _add_warning(warnings, f"运行目录包含符号链接或重解析点：{r_path}")
                    complete = False
                    unsafe_profiles.add(pid)
                    continue
                if not stat.S_ISDIR(st.st_mode):
                    continue
                run_count += 1
                rmanifest = r_path / "manifest.json"
                if not rmanifest.exists():
                    _add_warning(warnings, f"运行记录缺少 manifest.json，已保守保护构建：{r_path}")
                    complete = False
                    unsafe_profiles.add(pid)
                    run_fp_items.append(f"run:{pid}/{rentry.name}:missing-manifest")
                    continue
                try:
                    if is_reparse_point(rmanifest):
                        _add_warning(warnings, f"运行清单是符号链接或重解析点：{rmanifest}")
                        complete = False
                        unsafe_profiles.add(pid)
                        continue
                    raw_m = rmanifest.read_bytes()
                    m_data = json.loads(raw_m.decode("utf-8"))
                    if not isinstance(m_data, dict):
                        raise ValueError("manifest must be object")
                except Exception as exc:
                    _add_warning(warnings, f"运行清单损坏或不可读：{rmanifest}（{exc}）")
                    complete = False
                    unsafe_profiles.add(pid)
                    run_fp_items.append(f"run:{pid}/{rentry.name}:corrupt-manifest")
                    continue

                run_fp_items.append(f"run:{pid}/{rentry.name}:{hashlib.sha256(raw_m).hexdigest()}")
                declared_rpid = m_data.get("profile_id")
                if declared_rpid is not None and str(declared_rpid).strip() and str(declared_rpid).strip() != pid:
                    _add_warning(warnings, f"运行 {rentry.name} 归属情景不一致，已保守保护构建。")
                    complete = False
                    unsafe_profiles.add(pid)
                    unsafe_profiles.add(str(declared_rpid).strip())

                if not _extract_refs_from_dict(
                    m_data,
                    pid,
                    protected_pairs,
                    protected_any_bids,
                    protected_xml_dirs,
                    unsafe_profiles,
                    warnings,
                    f"运行 {pid}/{rentry.name}",
                ):
                    complete = False
                    unsafe_profiles.add(pid)

                cfg_xml = r_path / "configuration.xml"
                if cfg_xml.exists():
                    if not _scan_config_xml_build_refs(
                        cfg_xml,
                        pid,
                        protected_pairs,
                        protected_any_bids,
                        protected_xml_dirs,
                        unsafe_profiles,
                        warnings,
                    ):
                        complete = False
                        unsafe_profiles.add(pid)
        profile_run_counts[pid] = run_count

    with jobs.MANAGER.lock:
        active_job_list = [j for j in jobs.MANAGER.jobs.values() if j.status in ("queued", "running")]
    active_job_profiles = {j.profile_id for j in active_job_list if j.profile_id}
    any_active_global_job = any(not j.profile_id for j in active_job_list)

    profile_summaries: list[dict[str, Any]] = []
    candidates_info: list[dict[str, Any]] = []
    profile_state_fps: list[str] = []

    for pid, p_path in discovered_profiles:
        in_scope = profile_filter is None or pid == profile_filter
        builds_dir = p_path / "builds"
        build_records: list[dict[str, Any]] = []
        build_count = 0

        if builds_dir.exists():
            try:
                if is_reparse_point(builds_dir):
                    _add_warning(warnings, f"构建目录包含符号链接或重解析点：{builds_dir}")
                    complete = False
                    unsafe_profiles.add(pid)
                    b_entries = []
                else:
                    b_entries, b_warns, b_ok = _iter_direct_entries(builds_dir)
                    for w in b_warns:
                        _add_warning(warnings, w)
                    if not b_ok:
                        complete = False
                        unsafe_profiles.add(pid)
            except OSError as exc:
                _add_warning(warnings, f"无法读取构建目录 {builds_dir}：{exc}")
                complete = False
                unsafe_profiles.add(pid)
                b_entries = []

            for bentry in b_entries:
                b_path = Path(bentry.path)
                try:
                    reparse, st = entry_is_reparse(bentry)
                except OSError as exc:
                    _add_warning(warnings, f"无法读取构建目录属性 {b_path}：{exc}")
                    complete = False
                    unsafe_profiles.add(pid)
                    continue
                if reparse:
                    _add_warning(warnings, f"构建目录是符号链接或重解析点，已跳过：{b_path}")
                    complete = False
                    build_count += 1
                    build_records.append({
                        "dir_name": bentry.name,
                        "path": b_path,
                        "protected": True,
                        "files": [],
                        "sort_key": (0.0, int(st.st_mtime_ns), bentry.name),
                        "status": "unsafe",
                        "manifest_hash": "reparse",
                        "effective_bid": bentry.name,
                    })
                    continue
                if not stat.S_ISDIR(st.st_mode):
                    continue

                build_count += 1
                dir_name = bentry.name
                validated_path, subtree_files, val_err = validate_direct_profile_child(raw_data_dir, pid, "builds", dir_name)
                if validated_path is None:
                    _add_warning(warnings, f"构建 {pid}/{dir_name} 校验失败，已保守跳过：{val_err}")
                    complete = False
                    build_records.append({
                        "dir_name": dir_name,
                        "path": b_path,
                        "protected": True,
                        "files": [],
                        "sort_key": (0.0, int(st.st_mtime_ns), dir_name),
                        "status": "unsafe",
                        "manifest_hash": "unsafe",
                        "effective_bid": dir_name,
                    })
                    continue

                bmanifest = validated_path / "manifest.json"
                if not bmanifest.exists():
                    _add_warning(warnings, f"构建 {pid}/{dir_name} 缺少 manifest.json，已保守跳过。")
                    complete = False
                    build_records.append({
                        "dir_name": dir_name,
                        "path": validated_path,
                        "protected": True,
                        "files": subtree_files,
                        "sort_key": (0.0, int(st.st_mtime_ns), dir_name),
                        "status": "corrupt",
                        "manifest_hash": "missing",
                        "effective_bid": dir_name,
                    })
                    continue

                try:
                    raw_bm = bmanifest.read_bytes()
                    bm = json.loads(raw_bm.decode("utf-8"))
                    if not isinstance(bm, dict):
                        raise ValueError("manifest must be object")
                except Exception as exc:
                    _add_warning(warnings, f"构建 {pid}/{dir_name} 清单损坏，已保守跳过：{exc}")
                    complete = False
                    build_records.append({
                        "dir_name": dir_name,
                        "path": validated_path,
                        "protected": True,
                        "files": subtree_files,
                        "sort_key": (0.0, int(st.st_mtime_ns), dir_name),
                        "status": "corrupt",
                        "manifest_hash": "corrupt",
                        "effective_bid": dir_name,
                    })
                    continue

                manifest_hash = hashlib.sha256(raw_bm).hexdigest()
                status = bm.get("status")
                decl_bid = bm.get("build_id")
                decl_pid = bm.get("profile_id")
                effective_bid = decl_bid.strip() if isinstance(decl_bid, str) and decl_bid.strip() else dir_name
                ts = _parse_iso_ts(bm.get("created_at"))
                if ts is None:
                    ts = _parse_iso_ts(bm.get("finished_at"))
                if ts is None:
                    ts = float(st.st_mtime_ns) / 1e9

                item_protected = False
                if status not in _TERMINAL_BUILD_STATUSES:
                    if status not in ("running", "queued"):
                        _add_warning(warnings, f"构建 {pid}/{dir_name} 状态无效或未知（{status!r}），已保守跳过。")
                        complete = False
                    item_protected = True
                if decl_bid is not None and (not isinstance(decl_bid, str) or (decl_bid.strip() and decl_bid.strip() != dir_name)):
                    _add_warning(warnings, f"构建 {pid}/{dir_name} 的 build_id 与目录不一致，已保守跳过。")
                    complete = False
                    item_protected = True
                if decl_pid is not None and (not isinstance(decl_pid, str) or (decl_pid.strip() and decl_pid.strip() != pid)):
                    _add_warning(warnings, f"构建 {pid}/{dir_name} 的 profile_id 与情景目录不一致，已保守跳过。")
                    complete = False
                    item_protected = True

                if (
                    (pid, dir_name) in protected_pairs
                    or (pid, effective_bid) in protected_pairs
                    or dir_name in protected_any_bids
                    or effective_bid in protected_any_bids
                ):
                    item_protected = True

                norm_build_root = _norm_path_key(validated_path)
                norm_build_prefix = norm_build_root.rstrip("\\/") + os.sep
                for ref_xdir in protected_xml_dirs:
                    if ref_xdir == norm_build_root or ref_xdir.startswith(norm_build_prefix):
                        item_protected = True
                        break
                manifest_xml_dir = bm.get("xml_dir")
                if isinstance(manifest_xml_dir, str) and manifest_xml_dir.strip() and not bm.get("reused_baseline"):
                    if not _is_baseline_xml_path(manifest_xml_dir):
                        norm_m_xdir = _norm_path_key(manifest_xml_dir)
                        if norm_m_xdir in protected_xml_dirs:
                            if norm_m_xdir == norm_build_root or norm_m_xdir.startswith(norm_build_prefix):
                                item_protected = True

                build_records.append({
                    "dir_name": dir_name,
                    "path": validated_path,
                    "protected": item_protected,
                    "files": subtree_files,
                    "sort_key": (ts, int(st.st_mtime_ns), dir_name),
                    "status": status,
                    "manifest_hash": manifest_hash,
                    "effective_bid": effective_bid,
                })

        bid_counts: dict[str, int] = {}
        for rec in build_records:
            bid_counts[rec["effective_bid"]] = bid_counts.get(rec["effective_bid"], 0) + 1
        for rec in build_records:
            if bid_counts[rec["effective_bid"]] > 1:
                _add_warning(warnings, f"情景 {pid} 中存在重复构建编号 {rec['effective_bid']}，已保守跳过。")
                complete = False
                rec["protected"] = True

        success_by_name = sorted(
            (rec for rec in build_records if rec["status"] == "success"),
            key=lambda r: r["dir_name"],
            reverse=True,
        )
        if success_by_name:
            success_by_name[0]["protected"] = True
        success_by_time = sorted(
            (rec for rec in build_records if rec["status"] == "success"),
            key=lambda r: r["sort_key"],
            reverse=True,
        )
        if success_by_time:
            success_by_time[0]["protected"] = True

        if unsafe_all_profiles or pid in unsafe_profiles or pid in active_job_profiles or any_active_global_job:
            for rec in build_records:
                rec["protected"] = True

        ordered_newest_first = sorted(build_records, key=lambda r: r["sort_key"], reverse=True)
        for idx, rec in enumerate(ordered_newest_first):
            if idx < max_builds:
                rec["protected"] = True

        if in_scope:
            state_entries = "|".join(
                f"{r['dir_name']}:{r['status']}:{r['manifest_hash']}:{r['protected']}"
                for r in ordered_newest_first
            )
            profile_state_fps.append(f"{pid}:{state_entries}")
            for rec in reversed(ordered_newest_first):
                if not rec["protected"]:
                    candidates_info.append({
                        "profile_id": pid,
                        "build_id": rec["dir_name"],
                        "path": rec["path"],
                        "files": rec["files"],
                        "manifest_hash": rec["manifest_hash"],
                    })

        run_count = profile_run_counts.get(pid, 0)
        profile_summaries.append({
            "profile_id": pid,
            "build_count": build_count,
            "run_count": run_count,
            "runs_over_limit": max(0, run_count - max_runs_kept),
        })

    cand_total_links: dict[tuple[int, int], int] = {}
    cand_max_nlink: dict[tuple[int, int], int] = {}
    cand_inode_size: dict[tuple[int, int], int] = {}
    cand_last_owner: dict[tuple[int, int], int] = {}

    for idx, cand in enumerate(candidates_info):
        for _, st in cand["files"]:
            ino = int(st.st_ino)
            dev = int(st.st_dev)
            nlink = int(st.st_nlink)
            size = int(st.st_size)
            if ino == 0:
                continue
            key = (dev, ino)
            cand_total_links[key] = cand_total_links.get(key, 0) + 1
            cand_max_nlink[key] = max(cand_max_nlink.get(key, 0), nlink)
            cand_inode_size[key] = size
            cand_last_owner[key] = idx

    reclaimable_total = 0
    for idx, cand in enumerate(candidates_info):
        c_bytes = 0
        seen_in_cand: set[tuple[int, int]] = set()
        for _, st in cand["files"]:
            ino = int(st.st_ino)
            dev = int(st.st_dev)
            nlink = int(st.st_nlink)
            size = int(st.st_size)
            if size <= 0 or nlink <= 0:
                continue
            if ino == 0:
                if nlink == 1:
                    c_bytes += size
                continue
            key = (dev, ino)
            if key in seen_in_cand:
                continue
            seen_in_cand.add(key)
            if cand_total_links.get(key, 0) == cand_max_nlink.get(key, 0) and cand_last_owner.get(key) == idx:
                c_bytes += cand_inode_size[key]
        cand["bytes"] = c_bytes
        reclaimable_total += c_bytes

    cand_fps: list[str] = []
    for cand in candidates_info:
        h = hashlib.sha256()
        h.update(f"{cand['profile_id']}/{cand['build_id']}:{cand['manifest_hash']}\n".encode("utf-8"))
        for fpath, st in sorted(cand["files"], key=lambda item: str(item[0])):
            try:
                rel = fpath.relative_to(cand["path"]).as_posix()
            except ValueError:
                rel = str(fpath)
            h.update(f"{rel}|{st.st_size}|{st.st_mtime_ns}|{st.st_ino}|{st.st_nlink}\n".encode("utf-8"))
        cand_fps.append(h.hexdigest())

    state_fingerprint = hashlib.sha256(
        json.dumps(
            {
                "data_dir": _norm_path_key(raw_data_dir),
                "gcam_root": _norm_path_key(PATHS.root),
                "max_builds": max_builds,
                "profile_filter": profile_filter or "",
                "unsafe_all": unsafe_all_profiles,
                "unsafe_profiles": sorted(unsafe_profiles),
                "profile_states": sorted(profile_state_fps),
                "run_refs": sorted(run_fp_items),
                "candidates": [(c["profile_id"], c["build_id"], c["bytes"]) for c in candidates_info],
                "candidate_digests": cand_fps,
            },
            ensure_ascii=True,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    return {
        "used_bytes": used_bytes,
        "runs_bytes": runs_bytes,
        "builds_bytes": builds_bytes,
        "other_bytes": other_bytes,
        "free_bytes": free_bytes,
        "reclaimable_bytes": reclaimable_total,
        "profiles": sorted(profile_summaries, key=lambda item: item["profile_id"]),
        "max_builds": max_builds,
        "max_runs_kept": max_runs_kept,
        "complete": complete,
        "warnings": warnings,
        "_candidates": candidates_info,
        "_fingerprint": state_fingerprint,
        "_data_dir": _norm_path_key(raw_data_dir),
        "_max_builds": max_builds,
        "_pending_recovery": bool(pending_warning),
    }


def get_storage_stats() -> dict[str, Any]:
    """Compute read-only storage breakdown and reclaimable build summary."""
    info = _inspect_storage(None, include_usage=True)
    return {
        "used_bytes": info["used_bytes"],
        "runs_bytes": info["runs_bytes"],
        "builds_bytes": info["builds_bytes"],
        "other_bytes": info["other_bytes"],
        "free_bytes": info["free_bytes"],
        "reclaimable_bytes": info["reclaimable_bytes"],
        "profiles": info["profiles"],
        "max_builds": info["max_builds"],
        "max_runs_kept": info["max_runs_kept"],
        "complete": info["complete"],
        "warnings": info["warnings"],
    }



def preview_cleanup(profile_id: str | None = None) -> dict[str, Any]:
    """Generate a server-side signed preview token for bounded build cleanup."""
    clean_pid = profile_id.strip() if isinstance(profile_id, str) and profile_id.strip() else None
    if clean_pid is not None and not _PROFILE_ID_RE.fullmatch(clean_pid):
        raise StorageApiError(400, "invalid_input", "请求参数无效，请检查后重试。")

    info = _inspect_storage(clean_pid, include_usage=False)
    candidates_public = [
        {"profile_id": c["profile_id"], "build_id": c["build_id"], "bytes": c["bytes"]}
        for c in info["_candidates"]
    ]
    preview_id = f"prev-{uuid.uuid4().hex[:12]}"
    record = {
        "preview_id": preview_id,
        "profile_id": clean_pid,
        "data_dir": info["_data_dir"],
        "max_builds": info["_max_builds"],
        "fingerprint": info["_fingerprint"],
        "pending_recovery": info["_pending_recovery"],
        "candidates": [(c["profile_id"], c["build_id"]) for c in candidates_public],
        "created_at": time.monotonic(),
        "used": False,
    }
    with _PREVIEW_LOCK:
        _PREVIEW_STORE[preview_id] = record
        while len(_PREVIEW_STORE) > _PREVIEW_MAX_ENTRIES:
            _PREVIEW_STORE.popitem(last=False)

    return {
        "dry_run": True,
        "preview_id": preview_id,
        "candidates": candidates_public,
        "estimated_bytes": info["reclaimable_bytes"],
        "warnings": info["warnings"],
    }


_VALID_COL_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_STAGING_JOURNAL_NAME = "journal.json"
_TX_STATES = {
    "staging",
    "staged",
    "preparing",
    "prepared",
    "purging",
    "purged",
    "cleanup_residue",
}


def _staging_root(data_dir: Path) -> Path:
    return data_dir / ".storage-staging"


def _pending_recovery_warning(data_dir: Path) -> str | None:
    """Inspect staging without recovering transactions or acquiring maintenance."""
    staging_root, err = verify_staging_root(data_dir)
    if staging_root is None:
        return err or "暂存目录校验失败。"
    try:
        with os.scandir(staging_root) as entries:
            if next(entries, None) is not None:
                return "存在待恢复的存储操作，已保守跳过构建清理。"
    except FileNotFoundError:
        pass
    except OSError:
        return "无法读取暂存目录，已保守跳过构建清理。"
    return None


def _cleanup_empty_staging(staging_root: Path) -> None:
    try:
        if not lstat_exists(staging_root) or is_reparse_point(staging_root):
            return
        if staging_root.is_dir() and not any(os.scandir(staging_root)):
            staging_root.rmdir()
    except OSError:
        pass


def _staging_free_bytes(path: Path) -> int | None:
    try:
        return int(shutil.disk_usage(str(path)).free)
    except OSError:
        return None


def _has_sufficient_space(staging_root: Path, required_bytes: int) -> bool:
    free = _staging_free_bytes(staging_root)
    return free is not None and free >= max(0, int(required_bytes))


def _encode_db_value(val: Any) -> Any:
    if isinstance(val, (bytes, bytearray)):
        return {"__bytes_b64__": base64.b64encode(bytes(val)).decode("ascii")}
    return val


def _decode_db_value(val: Any) -> Any:
    if isinstance(val, dict) and set(val) == {"__bytes_b64__"} and isinstance(val["__bytes_b64__"], str):
        return base64.b64decode(val["__bytes_b64__"].encode("ascii"), validate=True)
    return val


def _encode_db_snapshot(rows_by_table: list[tuple[list[str], list[tuple[Any, ...]]]]) -> list[dict[str, Any]]:
    encoded: list[dict[str, Any]] = []
    for cols, rows in rows_by_table:
        encoded.append({
            "cols": list(cols),
            "rows": [[_encode_db_value(cell) for cell in row] for row in rows],
        })
    return encoded


def _decode_db_snapshot(raw_items: Any) -> list[tuple[list[str], list[tuple[Any, ...]]]] | None:
    if not isinstance(raw_items, list):
        return None
    decoded: list[tuple[list[str], list[tuple[Any, ...]]]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            return None
        cols = item.get("cols")
        rows = item.get("rows")
        if (
            not isinstance(cols, list)
            or not cols
            or not all(isinstance(c, str) and _VALID_COL_RE.fullmatch(c) for c in cols)
            or len({c.lower() for c in cols}) != len(cols)
            or not isinstance(rows, list)
        ):
            return None
        decoded_rows: list[tuple[Any, ...]] = []
        for row in rows:
            if not isinstance(row, list) or len(row) != len(cols):
                return None
            try:
                decoded_row = tuple(_decode_db_value(cell) for cell in row)
            except ValueError:
                return None
            if any(cell is not None and not isinstance(cell, (str, int, float, bytes)) for cell in decoded_row):
                return None
            decoded_rows.append(decoded_row)
        decoded.append((list(cols), decoded_rows))
    return decoded


def _validate_trusted_journal(
    data_dir: Path,
    tx_dir: Path,
    journal: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate recovery journal fields and reconstruct canonical targets inside ``data_dir``."""
    if not isinstance(journal, dict) or journal.get("version") != 1:
        return None, "恢复记录版本无效。"
    op = journal.get("op")
    state = journal.get("state")
    pid = journal.get("profile_id")
    item_id = journal.get("item_id")
    tx_id = journal.get("tx_id")
    if op not in ("delete_run", "cleanup_build") or state not in _TX_STATES:
        return None, "恢复记录操作类型或状态无效。"
    if not is_safe_segment(pid) or not is_safe_segment(item_id) or not is_safe_segment(tx_id):
        return None, "恢复记录标识包含非法路径字符。"
    if tx_id != tx_dir.name:
        return None, "恢复记录事务编号与目录不一致。"
    if journal.get("data_dir_key") != _norm_path_key(data_dir):
        return None, "恢复记录所属数据目录不一致。"
    category = "runs" if op == "delete_run" else "builds"
    expected_rel = f"profiles/{pid}/{category}/{item_id}"
    if journal.get("target_rel") != expected_rel:
        return None, "恢复记录目标路径与预期不一致。"
    if journal.get("purge_rel") != "purge" or journal.get("backup_rel") != "backup":
        return None, "恢复记录暂存子目录名称无效。"

    abs_data = Path(os.path.abspath(str(data_dir)))
    expected_target = abs_data / "profiles" / pid / category / item_id
    ok_t, err_t = check_ancestors_no_reparse(expected_target)
    if not ok_t:
        return None, err_t or "目标路径包含符号链接或重解析点。"
    try:
        real_data = abs_data.resolve()
        real_parent = expected_target.parent.resolve()
        expected_real_parent = real_data / "profiles" / pid / category
        if os.path.normcase(str(real_parent)) != os.path.normcase(str(expected_real_parent)):
            return None, "目标父目录真实路径与预期位置不一致。"
    except OSError:
        return None, "无法解析目标路径。"

    manifest_dirs = journal.get("manifest_dirs")
    manifest_files = journal.get("manifest_files")
    if (manifest_dirs is None) != (manifest_files is None):
        return None, "恢复记录文件清单不完整。"
    if manifest_dirs is not None and not isinstance(manifest_dirs, list):
        return None, "恢复记录目录清单格式无效。"
    if manifest_files is not None and not isinstance(manifest_files, list):
        return None, "恢复记录文件清单格式无效。"

    has_db = bool(journal.get("has_db", False))
    db_file = db_path()
    saved_runs = _decode_db_snapshot(journal.get("saved_runs_rows", []))
    saved_results = _decode_db_snapshot(journal.get("saved_results_rows", []))
    if saved_runs is None or saved_results is None:
        return None, "恢复记录数据库快照格式无效。"

    if (saved_runs or saved_results) and (op != "delete_run" or not has_db):
        return None, "恢复记录不应包含数据库快照。"
    for cols, rows in saved_runs:
        if "id" not in cols or "profile_id" not in cols:
            return None, "恢复记录缺少运行或情景编号。"
        if any(row[cols.index("id")] != item_id or row[cols.index("profile_id")] != pid for row in rows):
            return None, "恢复记录运行或情景编号不匹配。"
    for cols, rows in saved_results:
        if "id" not in cols or "run_id" not in cols:
            return None, "恢复记录缺少结果或关联运行编号。"
        if any(row[cols.index("run_id")] != item_id for row in rows):
            return None, "恢复记录结果关联编号不匹配。"

    if op == "delete_run" and has_db:
        if not is_checked_absolute_path(db_file):
            return None, "数据库路径不是有效的绝对路径。"
        recorded_db_key = journal.get("db_path_key")
        if not isinstance(recorded_db_key, str) or recorded_db_key != _norm_path_key(db_file):
            return None, "恢复记录数据库路径与当前环境不一致。"

    return {
        "op": op,
        "state": state,
        "tx_id": tx_id,
        "profile_id": pid,
        "item_id": item_id,
        "category": category,
        "expected_target": expected_target,
        "purge_dir": tx_dir / "purge",
        "backup_dir": tx_dir / "backup",
        "manifest_dirs": manifest_dirs,
        "manifest_files": manifest_files,
        "has_db": has_db,
        "db_file": db_file,
        "saved_runs": saved_runs,
        "saved_results": saved_results,
        "raw": journal,
    }, None


def _restore_sqlite_rows(
    db_file: Path,
    saved_runs: list[tuple[list[str], list[tuple[Any, ...]]]],
    saved_results: list[tuple[list[str], list[tuple[Any, ...]]]],
) -> bool:
    if not saved_runs and not saved_results:
        return True
    if not is_checked_absolute_path(db_file):
        return False
    ok_anc, _ = check_ancestors_no_reparse(db_file)
    try:
        if not ok_anc or not lstat_exists(db_file) or is_reparse_point(db_file):
            return False
    except OSError:
        return False

    rconn = None
    try:
        rconn = sqlite3.connect(str(db_file), timeout=5.0)
        rconn.execute("BEGIN IMMEDIATE")
        for table, snapshots in (("runs", saved_runs), ("results", saved_results)):
            for cols, rows in snapshots:
                columns = ",".join(cols)
                placeholders = ",".join("?" for _ in cols)
                id_idx = cols.index("id")
                for row in rows:
                    existing = rconn.execute(f"SELECT {columns} FROM {table} WHERE id = ?", (row[id_idx],)).fetchone()
                    if existing is None:
                        rconn.execute(f"INSERT INTO {table}({columns}) VALUES({placeholders})", row)
                    elif existing != row:
                        raise sqlite3.IntegrityError("Recovery row conflicts with an existing record")
        rconn.commit()
        return True
    except sqlite3.Error:
        if rconn is not None:
            try:
                rconn.rollback()
            except sqlite3.Error:
                pass
        return False
    finally:
        if rconn is not None:
            rconn.close()


def _restore_dir_from_source(
    data_dir: Path,
    src_dir: Path,
    target_dir: Path,
    *,
    manifest_dirs: list[str] | None,
    manifest_files: list[dict[str, Any]] | None,
) -> tuple[bool, str | None]:
    """Verify ``src_dir`` completely, check endpoints, rename into ``target_dir``, and re-verify."""
    if manifest_dirs is not None and manifest_files is not None:
        ok_src, err_src = verify_tree_against_manifest(src_dir, manifest_dirs, manifest_files)
        if not ok_src:
            return False, err_src or "恢复备份不完整或校验失败。"

    ok_mv, err_mv = verify_move_endpoints(
        data_dir,
        src_dir,
        target_dir,
        expected_src=src_dir,
        expected_dst_parent=target_dir.parent,
    )
    if not ok_mv:
        return False, err_mv or "恢复目标路径校验失败。"

    try:
        os.rename(src_dir, target_dir)
    except OSError:
        return False, "无法将完整备份移回原位置。"

    if manifest_dirs is not None and manifest_files is not None:
        ok_dst, err_dst = verify_tree_against_manifest(target_dir, manifest_dirs, manifest_files)
        if not ok_dst:
            return False, err_dst or "恢复后目录完整性校验失败。"

    return True, None


def _cleanup_tx_dir_best_effort(
    tx_dir: Path,
    staging_root: Path,
    *,
    remove_purge: bool = True,
    remove_backup: bool = True,
) -> bool:
    """Safely remove contents of ``tx_dir`` without following reparse points."""
    try:
        if not lstat_exists(tx_dir):
            return True
        ok_anc, _ = check_ancestors_no_reparse(tx_dir)
        if not ok_anc or is_reparse_point(tx_dir):
            return False
        if not tx_dir.resolve().is_relative_to(staging_root.resolve()):
            return False
    except OSError:
        return False

    purge_dir = tx_dir / "purge"
    backup_dir = tx_dir / "backup"
    journal_path = tx_dir / _STAGING_JOURNAL_NAME

    if remove_purge and lstat_exists(purge_dir):
        ok_p, _ = check_ancestors_no_reparse(purge_dir)
        if ok_p and not is_reparse_point(purge_dir):
            safe_delete_tree(purge_dir, manifest_last=True)

    if remove_backup and lstat_exists(backup_dir):
        ok_b, _ = check_ancestors_no_reparse(backup_dir)
        if ok_b and not is_reparse_point(backup_dir):
            safe_delete_tree(backup_dir, manifest_last=True)

    if lstat_exists(purge_dir) or lstat_exists(backup_dir):
        return False

    try:
        with os.scandir(tx_dir) as it:
            for entry in it:
                epath = Path(entry.path)
                reparse, st = entry_is_reparse(entry)
                if reparse or not stat.S_ISREG(st.st_mode):
                    return False
                if entry.name == _STAGING_JOURNAL_NAME or entry.name.startswith(f".{_STAGING_JOURNAL_NAME}."):
                    os.unlink(epath)
        if not any(os.scandir(tx_dir)):
            os.rmdir(tx_dir)
            return True
    except OSError:
        return False
    return False


def _recover_single_tx_locked(
    data_dir: Path,
    staging_root: Path,
    tx_dir: Path,
) -> tuple[bool, str | None]:
    try:
        ok_anc, err_anc = check_ancestors_no_reparse(tx_dir)
        if not ok_anc or is_reparse_point(tx_dir) or not tx_dir.is_dir():
            return False, err_anc or f"暂存事务目录包含不安全重解析点：{tx_dir.name}"
        if not tx_dir.resolve().is_relative_to(staging_root.resolve()):
            return False, "暂存事务目录超出允许边界。"
    except OSError:
        return False, f"无法访问暂存事务目录：{tx_dir.name}"

    journal_path = tx_dir / _STAGING_JOURNAL_NAME
    try:
        if not lstat_exists(journal_path) or is_reparse_point(journal_path):
            return False, f"暂存目录缺少可信恢复记录：{tx_dir.name}"
        j_st = os.lstat(journal_path)
        if not stat.S_ISREG(j_st.st_mode):
            return False, f"暂存恢复记录不是普通文件：{tx_dir.name}"
        raw_journal = json.loads(journal_path.read_text(encoding="utf-8"))
    except Exception:
        return False, f"暂存恢复记录损坏：{tx_dir.name}"

    parsed, parse_err = _validate_trusted_journal(data_dir, tx_dir, raw_journal)
    if parsed is None:
        return False, parse_err or f"暂存恢复记录不可信：{tx_dir.name}"

    state = parsed["state"]
    op = parsed["op"]
    expected_target: Path = parsed["expected_target"]
    purge_dir: Path = parsed["purge_dir"]
    backup_dir: Path = parsed["backup_dir"]
    manifest_dirs = parsed["manifest_dirs"]
    manifest_files = parsed["manifest_files"]

    if state in ("cleanup_residue", "purged"):
        cleaned = _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
        if cleaned:
            return True, None
        return True, f"暂存残留目录 {tx_dir.name} 仍有文件被占用，将在解除占用后继续清理。"

    if state in ("staging", "staged", "preparing"):
        if not lstat_exists(expected_target):
            restored = False
            restore_err: str | None = None
            if lstat_exists(backup_dir) and manifest_dirs is not None and manifest_files is not None:
                restored, restore_err = _restore_dir_from_source(
                    data_dir,
                    backup_dir,
                    expected_target,
                    manifest_dirs=manifest_dirs,
                    manifest_files=manifest_files,
                )
            elif lstat_exists(purge_dir):
                restored, restore_err = _restore_dir_from_source(
                    data_dir,
                    purge_dir,
                    expected_target,
                    manifest_dirs=manifest_dirs,
                    manifest_files=manifest_files,
                )
            else:
                restore_err = "未完成删除的源目录缺失，无法自动恢复。"
            if not restored:
                return False, restore_err or "无法恢复未完成的暂存目录。"
        elif manifest_dirs is not None and manifest_files is not None:
            ok_target, err_target = verify_tree_against_manifest(expected_target, manifest_dirs, manifest_files)
            if not ok_target:
                return False, err_target or "恢复后目标目录文件校验失败。"

        updated = dict(parsed["raw"])
        updated["state"] = "cleanup_residue"
        try:
            write_json_atomic(journal_path, updated)
        except OSError:
            return False, "无法更新暂存恢复状态。"
        _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
        return True, None

    # state in ("prepared", "purging") -> backup_dir + saved SQLite rows hold authoritative complete state
    if manifest_dirs is None or manifest_files is None:
        return False, "恢复记录缺少完整性清单，拒绝部分恢复。"

    if not lstat_exists(expected_target):
        restored, restore_err = _restore_dir_from_source(
            data_dir,
            backup_dir,
            expected_target,
            manifest_dirs=manifest_dirs,
            manifest_files=manifest_files,
        )
        if not restored:
            return False, restore_err or "无法从备份恢复完整运行数据。"
    else:
        ok_target, err_target = verify_tree_against_manifest(expected_target, manifest_dirs, manifest_files)
        if not ok_target:
            return False, err_target or "目标目录不完整，拒绝报告恢复成功。"

    if op == "delete_run" and parsed["has_db"]:
        if not _restore_sqlite_rows(parsed["db_file"], parsed["saved_runs"], parsed["saved_results"]):
            return False, "无法恢复数据库中的运行与结果记录。"

    updated = dict(parsed["raw"])
    updated["state"] = "cleanup_residue"
    try:
        write_json_atomic(journal_path, updated)
    except OSError:
        return False, "无法更新暂存恢复状态。"
    _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
    return True, None


def _recover_staging_transactions_locked(data_dir: Path) -> tuple[bool, list[str]]:
    """Recover or clean any pending transactions in ``.storage-staging`` while holding ``maintenance_gate``."""
    warnings: list[str] = []
    staging_root, stg_err = verify_staging_root(data_dir, create=False)
    if staging_root is None:
        return False, [stg_err or "暂存目录校验失败。"]
    if not lstat_exists(staging_root):
        return True, []

    entries, list_warns, list_ok = _iter_direct_entries(staging_root)
    warnings.extend(list_warns)
    if not list_ok:
        return False, warnings

    all_ok = True
    for entry in entries:
        epath = Path(entry.path)
        try:
            reparse, st = entry_is_reparse(entry)
        except OSError:
            all_ok = False
            _add_warning(warnings, f"无法读取暂存项属性：{epath.name}")
            continue
        if reparse or not stat.S_ISDIR(st.st_mode):
            all_ok = False
            _add_warning(warnings, f"暂存目录包含未知或链接项，已跳过：{epath.name}")
            continue
        tx_ok, tx_warn = _recover_single_tx_locked(data_dir, staging_root, epath)
        if tx_warn:
            _add_warning(warnings, tx_warn)
        if not tx_ok:
            all_ok = False

    _cleanup_empty_staging(staging_root)
    return all_ok, warnings


def recover_pending_operations() -> dict[str, Any]:
    """Safely recover any incomplete staging transactions if maintenance is idle."""
    if not is_checked_absolute_path(PATHS.data):
        return {"recovered": False, "warnings": ["数据目录路径无效，跳过暂存恢复。"]}
    data_dir = Path(os.path.abspath(str(PATHS.data)))
    if not lstat_exists(data_dir):
        return {"recovered": True, "warnings": []}

    staging_root = _staging_root(data_dir)
    if not lstat_exists(staging_root):
        return {"recovered": True, "warnings": []}

    ok_stg, err_stg = check_ancestors_no_reparse(staging_root)
    if not ok_stg:
        return {"recovered": False, "warnings": [err_stg or "暂存目录包含符号链接或重解析点。"]}
    try:
        if is_reparse_point(staging_root):
            return {"recovered": False, "warnings": ["暂存目录是符号链接或重解析点。"]}
    except OSError:
        return {"recovered": False, "warnings": ["无法校验暂存目录属性。"]}

    try:
        with jobs.MANAGER.maintenance_gate("recover", "恢复未完成的存储操作"):
            ok, warnings = _recover_staging_transactions_locked(data_dir)
            return {"recovered": ok, "warnings": warnings}
    except jobs.ManagerBusyError:
        return {"recovered": True, "warnings": []}


def execute_cleanup(preview_id: str, profile_id: str | None = None) -> dict[str, Any]:
    """Revalidate ``preview_id`` under maintenance lock and safely delete eligible builds."""
    if not isinstance(preview_id, str) or not preview_id.strip():
        raise StorageApiError(400, "invalid_input", "请求参数无效，请检查后重试。")
    clean_preview_id = preview_id.strip()

    clean_pid = profile_id.strip() if isinstance(profile_id, str) and profile_id.strip() else None
    if clean_pid is not None and not _PROFILE_ID_RE.fullmatch(clean_pid):
        raise StorageApiError(400, "invalid_input", "请求参数无效，请检查后重试。")

    with jobs.MANAGER.maintenance_gate("cleanup", "清理旧构建"):
        if not is_checked_absolute_path(PATHS.data):
            raise StorageApiError(409, "delete_blocked", "数据目录路径无效，无法安全清理。")
        data_dir = Path(os.path.abspath(str(PATHS.data)))
        rec_ok, _ = _recover_staging_transactions_locked(data_dir)
        if not rec_ok:
            raise StorageApiError(409, "delete_blocked", "暂存目录存在无法恢复的操作，无法安全清理。")

        now = time.monotonic()
        with _PREVIEW_LOCK:
            token = _PREVIEW_STORE.get(clean_preview_id)
            if token is None or token.get("used") or (now - float(token.get("created_at", 0.0))) > _PREVIEW_TTL_SECONDS:
                raise StorageApiError(409, "preview_stale", "内容或保留设置已变化，请重新预览。")
            if token.get("profile_id") != clean_pid or token.get("pending_recovery"):
                raise StorageApiError(409, "preview_stale", "内容或保留设置已变化，请重新预览。")
            expected_fp = token["fingerprint"]
            expected_data_dir = token["data_dir"]
            expected_max_builds = token["max_builds"]
            expected_candidates = list(token["candidates"])

        current = _inspect_storage(clean_pid, include_usage=False)
        if (
            current["_data_dir"] != expected_data_dir
            or current["_max_builds"] != expected_max_builds
            or current["_fingerprint"] != expected_fp
            or [(c["profile_id"], c["build_id"]) for c in current["_candidates"]] != expected_candidates
        ):
            raise StorageApiError(409, "preview_stale", "内容或保留设置已变化，请重新预览。")

        with _PREVIEW_LOCK:
            token = _PREVIEW_STORE.get(clean_preview_id)
            if token is None or token.get("used"):
                raise StorageApiError(409, "preview_stale", "内容或保留设置已变化，请重新预览。")
            token["used"] = True

        staging_root, stg_err = verify_staging_root(data_dir, create=True)
        if staging_root is None:
            raise StorageApiError(409, "delete_blocked", stg_err or "暂存目录不安全，无法执行清理。")

        deleted: list[dict[str, str]] = []
        skipped: list[dict[str, str]] = []
        failed: list[dict[str, str]] = []
        unlinked_records: list[tuple[int, int, int, int]] = []
        complete = True

        for cand in current["_candidates"]:
            pid = cand["profile_id"]
            bid = cand["build_id"]
            target, cand_files, err = validate_direct_profile_child(data_dir, pid, "builds", bid)
            if target is None:
                skipped.append({"profile_id": pid, "build_id": bid, "reason": err or "路径校验未通过，已跳过。"})
                complete = False
                continue

            if has_readonly_descendant(target):
                failed.append({"profile_id": pid, "build_id": bid, "reason": "目录包含只读或不可访问文件，无法删除。"})
                complete = False
                continue

            staging_root, stg_check_err = verify_staging_root(data_dir, create=True)
            if staging_root is None:
                failed.append({"profile_id": pid, "build_id": bid, "reason": stg_check_err or "暂存目录校验失败。"})
                complete = False
                continue

            min_journal_space = max(65536, len(cand_files) * 512 + 8192)
            if not _has_sufficient_space(staging_root, min_journal_space):
                failed.append({"profile_id": pid, "build_id": bid, "reason": "可用磁盘空间不足，无法安全暂存清理。"})
                complete = False
                continue

            tx_id = f"tx-build-{pid}-{bid}-{uuid.uuid4().hex[:8]}"
            tx_dir = staging_root / tx_id
            purge_dir = tx_dir / "purge"
            backup_dir = tx_dir / "backup"
            journal_path = tx_dir / _STAGING_JOURNAL_NAME
            journal: dict[str, Any] = {
                "version": 1,
                "op": "cleanup_build",
                "state": "staging",
                "tx_id": tx_id,
                "data_dir_key": _norm_path_key(data_dir),
                "profile_id": pid,
                "item_id": bid,
                "target_rel": f"profiles/{pid}/builds/{bid}",
                "purge_rel": "purge",
                "backup_rel": "backup",
                "has_db": False,
                "manifest_dirs": None,
                "manifest_files": None,
                "saved_runs_rows": [],
                "saved_results_rows": [],
            }

            try:
                os.mkdir(tx_dir)
                write_json_atomic(journal_path, journal)
                ok_mv, mv_err = verify_move_endpoints(
                    data_dir,
                    target,
                    purge_dir,
                    expected_src=target,
                    expected_dst_parent=tx_dir,
                )
                if not ok_mv:
                    raise OSError(mv_err or "路径校验失败")
                os.rename(target, purge_dir)
            except OSError as exc:
                _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=False, remove_backup=False)
                failed.append({
                    "profile_id": pid,
                    "build_id": bid,
                    "reason": str(exc) if "重解析点" in str(exc) or "符号链接" in str(exc) else "文件正在被其他程序占用或无权限删除，请关闭占用后重试。",
                })
                complete = False
                continue

            journal["state"] = "staged"
            try:
                write_json_atomic(journal_path, journal)
                manifest_dirs, manifest_files, orig_records, clone_err = clone_tree_recoverable(
                    purge_dir,
                    backup_dir,
                    free_space_check=lambda need: _has_sufficient_space(staging_root, need + min_journal_space),
                )
                if clone_err is not None:
                    raise OSError(clone_err)
                ok_bak, bak_err = verify_tree_against_manifest(backup_dir, manifest_dirs, manifest_files)
                if not ok_bak:
                    raise OSError(bak_err or "恢复备份校验失败。")
                journal["state"] = "prepared"
                journal["manifest_dirs"] = manifest_dirs
                journal["manifest_files"] = manifest_files
                write_json_atomic(journal_path, journal)
            except OSError as exc:
                restored, _ = _restore_dir_from_source(
                    data_dir,
                    purge_dir,
                    target,
                    manifest_dirs=None,
                    manifest_files=None,
                )
                if restored:
                    _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
                failed.append({
                    "profile_id": pid,
                    "build_id": bid,
                    "reason": str(exc) or "无法创建安全恢复备份，已保留原构建目录。",
                })
                complete = False
                continue

            journal["state"] = "purging"
            try:
                write_json_atomic(journal_path, journal)
            except OSError:
                _restore_dir_from_source(
                    data_dir,
                    backup_dir,
                    target,
                    manifest_dirs=manifest_dirs,
                    manifest_files=manifest_files,
                )
                _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
                failed.append({"profile_id": pid, "build_id": bid, "reason": "无法写入暂存状态，已保留原构建目录。"})
                complete = False
                continue

            stg_ok_before_purge, _ = verify_staging_root(data_dir, create=False)
            if stg_ok_before_purge is None:
                del_err = "暂存目录校验失败。"
            else:
                _, del_err = safe_delete_tree(purge_dir, manifest_last=True)
            if del_err is not None or lstat_exists(purge_dir):
                restored, restore_err = _restore_dir_from_source(
                    data_dir,
                    backup_dir,
                    target,
                    manifest_dirs=manifest_dirs,
                    manifest_files=manifest_files,
                )
                if restored:
                    journal["state"] = "cleanup_residue"
                    try:
                        write_json_atomic(journal_path, journal)
                    except OSError:
                        pass
                    _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
                failed.append({
                    "profile_id": pid,
                    "build_id": bid,
                    "reason": del_err or restore_err or "文件正在被其他程序占用，已完整恢复构建目录。",
                })
                complete = False
            else:
                journal["state"] = "purged"
                try:
                    write_json_atomic(journal_path, journal)
                except OSError:
                    pass
                backup_cleaned = _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
                if backup_cleaned:
                    unlinked_records.extend(orig_records)
                else:
                    # Only count copy-backed files if hardlinked backup remains locked
                    for rec, m_item in zip(orig_records, manifest_files):
                        if m_item.get("link_mode") == "copy":
                            unlinked_records.append(rec)
                deleted.append({"profile_id": pid, "build_id": bid})

        _cleanup_empty_staging(staging_root)
        freed_bytes = conservative_freed_bytes(unlinked_records)
        return {
            "dry_run": False,
            "deleted": deleted,
            "skipped": skipped,
            "failed": failed,
            "freed_bytes": freed_bytes,
            "complete": complete,
        }


def _extract_report_links(
    obj: Any,
    *,
    run_id: str,
    known_result_ids: set[str],
    known_result_paths: set[str],
    norm_run_dir: str,
    norm_run_prefix: str,
) -> bool:
    """Recursively detect whether ``obj`` references ``run_id`` directly or via evidence/result/path."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            low = str(key).strip().lower()
            if low == "run_id" and isinstance(value, str) and value.strip() == run_id:
                return True
            if low == "run_ids" and isinstance(value, list) and any(isinstance(x, str) and x.strip() == run_id for x in value):
                return True
            if low == "result_id" and isinstance(value, str) and value.strip() in known_result_ids:
                return True
            if low == "result_ids" and isinstance(value, list) and any(isinstance(x, str) and x.strip() in known_result_ids for x in value):
                return True
            if low in ("source_file", "source_files", "result_file", "source_path", "path"):
                vals = value if isinstance(value, list) else [value]
                for item in vals:
                    if isinstance(item, str) and item.strip():
                        try:
                            n = _norm_path_key(item)
                            if n in known_result_paths or n == norm_run_dir or n.startswith(norm_run_prefix):
                                return True
                        except (OSError, ValueError):
                            pass
                        stem = Path(item).stem
                        if stem in known_result_ids and f"/{run_id}/" in item.replace("\\", "/"):
                            return True
            if low in ("url", "evidence_url", "report_url") and isinstance(value, str):
                m_run = _RUN_API_URL_RE.search(value)
                if m_run and m_run.group(1) == run_id:
                    return True
                m_res = _RESULT_API_URL_RE.search(value)
                if m_res and m_res.group(1) in known_result_ids:
                    return True
            if low in ("内容", "content", "value") and isinstance(value, str):
                field_name = str(obj.get("字段") or obj.get("field") or "").strip().lower()
                if field_name == "run_id" and value.strip() == run_id:
                    return True
                if field_name == "result_id" and value.strip() in known_result_ids:
                    return True
                if field_name in ("run_ids", "result_ids", "source_file", "source_files") or field_name.startswith("operand_"):
                    try:
                        parsed = json.loads(value)
                        if _extract_report_links(
                            parsed,
                            run_id=run_id,
                            known_result_ids=known_result_ids,
                            known_result_paths=known_result_paths,
                            norm_run_dir=norm_run_dir,
                            norm_run_prefix=norm_run_prefix,
                        ):
                            return True
                    except Exception:
                        pass
            if _extract_report_links(
                value,
                run_id=run_id,
                known_result_ids=known_result_ids,
                known_result_paths=known_result_paths,
                norm_run_dir=norm_run_dir,
                norm_run_prefix=norm_run_prefix,
            ):
                return True
    elif isinstance(obj, list):
        for item in obj:
            if _extract_report_links(
                item,
                run_id=run_id,
                known_result_ids=known_result_ids,
                known_result_paths=known_result_paths,
                norm_run_dir=norm_run_dir,
                norm_run_prefix=norm_run_prefix,
            ):
                return True
    return False


def _validate_report_structure(payload: dict[str, Any]) -> bool:
    for list_key in ("evidence", "tools", "artifacts"):
        if list_key in payload and payload[list_key] is not None and not isinstance(payload[list_key], list):
            return False
    for item in payload.get("evidence") or []:
        if not isinstance(item, dict):
            return False
        rid = item.get("run_id")
        if rid is not None and not isinstance(rid, str):
            return False
        rids = item.get("run_ids")
        if rids is not None and (not isinstance(rids, list) or not all(isinstance(x, str) for x in rids)):
            return False
        resid = item.get("result_id")
        if resid is not None and not isinstance(resid, str):
            return False
        resids = item.get("result_ids")
        if resids is not None and (not isinstance(resids, list) or not all(isinstance(x, str) for x in resids)):
            return False
    return True


def _find_referencing_reports(
    data_dir: Path,
    run_id: str,
    run_dir: Path,
    known_result_ids: set[str],
    known_result_paths: set[str],
) -> list[dict[str, str]]:
    """Scan all archived agent reports and return all reports referencing ``run_id``."""
    reports_dir = data_dir / "agent" / "reports"
    if not reports_dir.exists():
        return []

    ok_anc, _ = check_ancestors_no_reparse(reports_dir)
    if not ok_anc:
        raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
    try:
        if not reports_dir.is_dir():
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
    except OSError as exc:
        raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc

    norm_run_dir = _norm_path_key(run_dir)
    norm_run_prefix = norm_run_dir.rstrip("\\/") + os.sep

    results_subdir = run_dir / "results"
    if results_subdir.is_dir():
        r_files, _, r_ok = scan_subtree_safe(results_subdir)
        if not r_ok:
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
        for fpath, _ in r_files:
            known_result_paths.add(_norm_path_key(fpath))
            if fpath.suffix.lower() == ".csv" and fpath.stem:
                known_result_ids.add(fpath.stem)

    entries, _, ok_list = _iter_direct_entries(reports_dir)
    if not ok_list:
        raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")

    refs_by_id: dict[str, dict[str, str]] = {}
    for entry in entries:
        epath = Path(entry.path)
        try:
            reparse, st = entry_is_reparse(entry)
        except OSError as exc:
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc
        if reparse or not stat.S_ISREG(st.st_mode) or epath.suffix.lower() != ".json":
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
        try:
            payload = json.loads(epath.read_text(encoding="utf-8"))
        except Exception as exc:
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc
        if not isinstance(payload, dict) or not _validate_report_structure(payload):
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")

        if _extract_report_links(
            payload,
            run_id=run_id,
            known_result_ids=known_result_ids,
            known_result_paths=known_result_paths,
            norm_run_dir=norm_run_dir,
            norm_run_prefix=norm_run_prefix,
        ):
            rep_id = str(payload.get("report_id") or epath.stem).strip() or epath.stem
            item: dict[str, str] = {"report_id": rep_id}
            title = payload.get("title")
            if isinstance(title, str) and title.strip():
                item["title"] = title.strip()
            refs_by_id[rep_id] = item

    return [refs_by_id[k] for k in sorted(refs_by_id)]


def delete_run(run_id: str, confirm_run_id: Any) -> dict[str, Any]:
    """Safely delete a single run with confirmation, ownership/report checks, and rollback."""
    if not isinstance(confirm_run_id, str) or not confirm_run_id or confirm_run_id != run_id:
        raise StorageApiError(400, "confirm_required", "请确认所选运行编号。")

    if not _RUN_ID_RE.fullmatch(run_id):
        if any(ch in run_id for ch in ("/", "\\", ":", "..", "\x00")):
            raise StorageApiError(400, "invalid_input", "请求参数无效，请检查后重试。")
        raise StorageApiError(404, "run_not_found", "运行不存在。")

    with jobs.MANAGER.maintenance_gate("delete_run", f"删除运行 · {run_id}"):
        if not is_checked_absolute_path(PATHS.data):
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
        data_dir = Path(os.path.abspath(str(PATHS.data)))
        if not lstat_exists(data_dir):
            raise StorageApiError(404, "run_not_found", "运行不存在。")

        ok_data_anc, _ = check_ancestors_no_reparse(data_dir)
        try:
            if not ok_data_anc or is_reparse_point(data_dir) or not data_dir.is_dir():
                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
        except OSError as exc:
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc

        staging_check, _ = verify_staging_root(data_dir, create=False)
        if staging_check is None:
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
        if lstat_exists(staging_check):
            rec_ok, _ = _recover_staging_transactions_locked(data_dir)
            if not rec_ok:
                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")

        profiles_dir = data_dir / "profiles"
        if not profiles_dir.exists():
            raise StorageApiError(404, "run_not_found", "运行不存在。")

        ok_prof_anc, _ = check_ancestors_no_reparse(profiles_dir)
        if not ok_prof_anc:
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")

        p_entries, _, p_ok = _iter_direct_entries(profiles_dir)
        if not p_ok:
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")

        matches: list[tuple[str, Path, dict[str, Any] | None]] = []
        for pentry in p_entries:
            try:
                reparse, st = entry_is_reparse(pentry)
            except OSError as exc:
                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc
            if reparse:
                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
            if not stat.S_ISDIR(st.st_mode):
                continue
            pid = pentry.name
            runs_dir = Path(pentry.path) / "runs"
            if not runs_dir.exists():
                continue
            try:
                if is_reparse_point(runs_dir):
                    raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
            except OSError as exc:
                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc

            r_entries, _, r_ok = _iter_direct_entries(runs_dir)
            if not r_ok:
                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")

            for rentry in r_entries:
                r_path = Path(rentry.path)
                try:
                    r_reparse, r_st = entry_is_reparse(rentry)
                except OSError as exc:
                    raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc

                if rentry.name == run_id:
                    if r_reparse or not stat.S_ISDIR(r_st.st_mode):
                        raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")

                if r_reparse or not stat.S_ISDIR(r_st.st_mode):
                    continue

                rmanifest = r_path / "manifest.json"
                if rentry.name == run_id:
                    if not rmanifest.exists():
                        raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
                    try:
                        if is_reparse_point(rmanifest):
                            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
                        m_obj = json.loads(rmanifest.read_text(encoding="utf-8"))
                        if not isinstance(m_obj, dict):
                            raise ValueError("manifest not dict")
                    except Exception as exc:
                        raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc
                    matches.append((pid, r_path, m_obj))
                elif rmanifest.exists():
                    try:
                        if not is_reparse_point(rmanifest):
                            m_obj = json.loads(rmanifest.read_text(encoding="utf-8"))
                            if isinstance(m_obj, dict) and str(m_obj.get("run_id") or "").strip() == run_id:
                                matches.append((pid, r_path, m_obj))
                    except Exception:
                        pass

        if not matches:
            raise StorageApiError(404, "run_not_found", "运行不存在。")
        if len(matches) > 1:
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")

        owner_pid, raw_run_dir, manifest_obj = matches[0]
        if manifest_obj is None or raw_run_dir.name != run_id:
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
        m_run_id = manifest_obj.get("run_id")
        if m_run_id is not None and str(m_run_id).strip() and str(m_run_id).strip() != run_id:
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
        m_prof_id = manifest_obj.get("profile_id")
        if m_prof_id is not None and str(m_prof_id).strip() and str(m_prof_id).strip() != owner_pid:
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")

        run_dir, run_files, _ = validate_direct_profile_child(data_dir, owner_pid, "runs", run_id)
        if run_dir is None:
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")

        known_result_ids: set[str] = set()
        known_result_paths: set[str] = set()
        db_file = db_path()
        has_db = lstat_exists(db_file)
        if has_db:
            if not is_checked_absolute_path(db_file):
                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
            ok_db_anc, _ = check_ancestors_no_reparse(db_file)
            try:
                if not ok_db_anc or is_reparse_point(db_file):
                    raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
            except OSError as exc:
                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc

            try:
                conn = sqlite3.connect(str(db_file), timeout=5.0)
            except sqlite3.Error as exc:
                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc
            try:
                conn.row_factory = sqlite3.Row
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "runs" in tables:
                    run_rows = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchall()
                    for row in run_rows:
                        db_pid = str(row["profile_id"] or "").strip() if "profile_id" in row.keys() else ""
                        if db_pid and db_pid != owner_pid:
                            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
                if "results" in tables:
                    res_cols = {r[1] for r in conn.execute("PRAGMA table_info(results)").fetchall()}
                    has_meta_col = "meta" in res_cols
                    sel = "SELECT id, run_id, path" + (", meta" if has_meta_col else "") + " FROM results"
                    norm_run_dir = _norm_path_key(run_dir)
                    norm_run_prefix = norm_run_dir.rstrip("\\/") + os.sep
                    for row in conn.execute(sel).fetchall():
                        rid_col = str(row["run_id"] or "").strip()
                        rpath_col = str(row["path"] or "").strip()
                        meta_rid = ""
                        if has_meta_col and isinstance(row["meta"], str) and row["meta"].strip():
                            try:
                                rm = json.loads(row["meta"])
                                if isinstance(rm, dict) and isinstance(rm.get("run_id"), str):
                                    meta_rid = rm["run_id"].strip()
                            except Exception:
                                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")
                        in_run_dir = False
                        if rpath_col:
                            try:
                                nrp = _norm_path_key(rpath_col)
                                in_run_dir = nrp == norm_run_dir or nrp.startswith(norm_run_prefix)
                            except (OSError, ValueError):
                                pass
                        if rid_col == run_id or meta_rid == run_id or in_run_dir:
                            if row["id"]:
                                known_result_ids.add(str(row["id"]))
                            if rpath_col:
                                try:
                                    known_result_paths.add(_norm_path_key(rpath_col))
                                except (OSError, ValueError):
                                    pass
            except StorageApiError:
                raise
            except sqlite3.Error as exc:
                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc
            finally:
                conn.close()

        referencing_reports = _find_referencing_reports(
            data_dir,
            run_id,
            run_dir,
            known_result_ids,
            known_result_paths,
        )
        if referencing_reports:
            report_ids_text = "、".join(item["report_id"] for item in referencing_reports)
            raise StorageApiError(
                409,
                "run_referenced",
                f"报告 {report_ids_text} 引用了本次运行，请保留其数据来源。",
                reports=referencing_reports,
            )

        if has_readonly_descendant(run_dir):
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")

        staging_root, stg_err = verify_staging_root(data_dir, create=True)
        if staging_root is None:
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")

        min_journal_space = max(65536, len(run_files) * 512 + 8192)
        if not _has_sufficient_space(staging_root, min_journal_space):
            _cleanup_empty_staging(staging_root)
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")

        tx_id = f"tx-run-{owner_pid}-{run_id}-{uuid.uuid4().hex[:8]}"
        tx_dir = staging_root / tx_id
        purge_dir = tx_dir / "purge"
        backup_dir = tx_dir / "backup"
        journal_path = tx_dir / _STAGING_JOURNAL_NAME
        journal: dict[str, Any] = {
            "version": 1,
            "op": "delete_run",
            "state": "staging",
            "tx_id": tx_id,
            "data_dir_key": _norm_path_key(data_dir),
            "profile_id": owner_pid,
            "item_id": run_id,
            "target_rel": f"profiles/{owner_pid}/runs/{run_id}",
            "purge_rel": "purge",
            "backup_rel": "backup",
            "has_db": bool(has_db),
            "db_path_key": _norm_path_key(db_file) if has_db else "",
            "manifest_dirs": None,
            "manifest_files": None,
            "saved_runs_rows": [],
            "saved_results_rows": [],
        }

        try:
            os.mkdir(tx_dir)
            write_json_atomic(journal_path, journal)
            ok_mv, _ = verify_move_endpoints(
                data_dir,
                run_dir,
                purge_dir,
                expected_src=run_dir,
                expected_dst_parent=tx_dir,
            )
            if not ok_mv:
                raise OSError("move endpoint verification failed")
            os.rename(run_dir, purge_dir)
        except OSError as exc:
            _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=False, remove_backup=False)
            _cleanup_empty_staging(staging_root)
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc

        journal["state"] = "staged"
        try:
            write_json_atomic(journal_path, journal)
            manifest_dirs, manifest_files, _, clone_err = clone_tree_recoverable(
                purge_dir,
                backup_dir,
                free_space_check=lambda need: _has_sufficient_space(staging_root, need + min_journal_space),
            )
            if clone_err is not None:
                raise OSError(clone_err)
            ok_bak, bak_err = verify_tree_against_manifest(backup_dir, manifest_dirs, manifest_files)
            if not ok_bak:
                raise OSError(bak_err or "backup verification failed")
        except OSError as exc:
            restored, _ = _restore_dir_from_source(
                data_dir,
                purge_dir,
                run_dir,
                manifest_dirs=None,
                manifest_files=None,
            )
            if restored:
                _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
                _cleanup_empty_staging(staging_root)
                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc
            raise StorageApiError(500, "internal_error", "操作失败，请查看本机诊断信息。") from exc

        journal["state"] = "preparing"
        journal["manifest_dirs"] = manifest_dirs
        journal["manifest_files"] = manifest_files
        try:
            write_json_atomic(journal_path, journal)
        except OSError as exc:
            restored, _ = _restore_dir_from_source(
                data_dir,
                purge_dir,
                run_dir,
                manifest_dirs=manifest_dirs,
                manifest_files=manifest_files,
            )
            if restored:
                _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
                _cleanup_empty_staging(staging_root)
                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc
            raise StorageApiError(500, "internal_error", "操作失败，请查看本机诊断信息。") from exc

        saved_runs_rows: list[tuple[list[str], list[tuple[Any, ...]]]] = []
        saved_results_rows: list[tuple[list[str], list[tuple[Any, ...]]]] = []
        if has_db:
            ok_db_anc, _ = check_ancestors_no_reparse(db_file)
            try:
                if not ok_db_anc or is_reparse_point(db_file):
                    raise OSError("database file unsafe")
            except OSError as exc:
                restored, _ = _restore_dir_from_source(
                    data_dir,
                    purge_dir,
                    run_dir,
                    manifest_dirs=manifest_dirs,
                    manifest_files=manifest_files,
                )
                if restored:
                    _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
                    _cleanup_empty_staging(staging_root)
                    raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc
                raise StorageApiError(500, "internal_error", "操作失败，请查看本机诊断信息。") from exc

            conn = None
            try:
                conn = sqlite3.connect(str(db_file), timeout=5.0)
                conn.execute("BEGIN IMMEDIATE")
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "results" in tables:
                    res_cur = conn.execute("SELECT * FROM results WHERE run_id = ?", (run_id,))
                    res_cols = [d[0] for d in res_cur.description]
                    res_rows = res_cur.fetchall()
                    if res_rows:
                        saved_results_rows.append((res_cols, res_rows))
                    conn.execute("DELETE FROM results WHERE run_id = ?", (run_id,))
                if "runs" in tables:
                    run_cur = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,))
                    run_cols = [d[0] for d in run_cur.description]
                    run_rows = run_cur.fetchall()
                    if run_rows:
                        saved_runs_rows.append((run_cols, run_rows))
                    conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))
                journal["state"] = "prepared"
                journal["saved_runs_rows"] = _encode_db_snapshot(saved_runs_rows)
                journal["saved_results_rows"] = _encode_db_snapshot(saved_results_rows)
                write_json_atomic(journal_path, journal)
                conn.commit()
            except Exception as exc:
                if conn is not None:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                restored, _ = _restore_dir_from_source(
                    data_dir,
                    purge_dir,
                    run_dir,
                    manifest_dirs=manifest_dirs,
                    manifest_files=manifest_files,
                )
                if not restored:
                    restored, _ = _restore_dir_from_source(
                        data_dir,
                        backup_dir,
                        run_dir,
                        manifest_dirs=manifest_dirs,
                        manifest_files=manifest_files,
                    )
                if not restored:
                    raise StorageApiError(500, "internal_error", "操作失败，请查看本机诊断信息。") from exc
                journal["state"] = "cleanup_residue"
                try:
                    write_json_atomic(journal_path, journal)
                except OSError:
                    pass
                _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
                _cleanup_empty_staging(staging_root)
                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc
            finally:
                if conn is not None:
                    conn.close()
        else:
            journal["state"] = "prepared"
            try:
                write_json_atomic(journal_path, journal)
            except OSError as exc:
                restored, _ = _restore_dir_from_source(
                    data_dir,
                    purge_dir,
                    run_dir,
                    manifest_dirs=manifest_dirs,
                    manifest_files=manifest_files,
                )
                if restored:
                    _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
                    _cleanup_empty_staging(staging_root)
                    raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc
                raise StorageApiError(500, "internal_error", "操作失败，请查看本机诊断信息。") from exc

        journal["state"] = "purging"
        try:
            write_json_atomic(journal_path, journal)
        except OSError as exc:
            files_ok, _ = _restore_dir_from_source(
                data_dir,
                backup_dir,
                run_dir,
                manifest_dirs=manifest_dirs,
                manifest_files=manifest_files,
            )
            db_ok = (not has_db) or _restore_sqlite_rows(db_file, saved_runs_rows, saved_results_rows)
            if files_ok and db_ok:
                journal["state"] = "cleanup_residue"
                try:
                    write_json_atomic(journal_path, journal)
                except OSError:
                    pass
                _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
                _cleanup_empty_staging(staging_root)
                raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。") from exc
            raise StorageApiError(500, "internal_error", "操作失败，请查看本机诊断信息。") from exc

        stg_ok_before_purge, _ = verify_staging_root(data_dir, create=False)
        del_err: str | None
        if stg_ok_before_purge is None:
            del_err = "暂存目录校验失败。"
        else:
            _, del_err = safe_delete_tree(purge_dir, manifest_last=True)

        if del_err is not None or lstat_exists(purge_dir):
            files_ok, _ = _restore_dir_from_source(
                data_dir,
                backup_dir,
                run_dir,
                manifest_dirs=manifest_dirs,
                manifest_files=manifest_files,
            )
            db_ok = True
            if files_ok and has_db and (saved_runs_rows or saved_results_rows):
                db_ok = _restore_sqlite_rows(db_file, saved_runs_rows, saved_results_rows)
            if not (files_ok and db_ok):
                raise StorageApiError(500, "internal_error", "操作失败，请查看本机诊断信息。")
            journal["state"] = "cleanup_residue"
            try:
                write_json_atomic(journal_path, journal)
            except OSError:
                pass
            _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
            _cleanup_empty_staging(staging_root)
            raise StorageApiError(409, "delete_blocked", "该运行无法安全删除，请检查文件占用或路径。")

        journal["state"] = "purged"
        try:
            write_json_atomic(journal_path, journal)
        except OSError:
            pass
        _cleanup_tx_dir_best_effort(tx_dir, staging_root, remove_purge=True, remove_backup=True)
        _cleanup_empty_staging(staging_root)
        return {"run_id": run_id, "deleted": True}
