"""Persistent AI agent chat sessions with a lightweight list index.

Design notes
------------
* Each conversation lives in ``PATHS.data/agent/sessions/<id>.json`` and is
  replaced atomically through a temporary file in the same directory.
* ``agent/sessions.index.json`` keeps only list metadata so the normal list
  endpoint never reads large message bodies.  It is a cache, never the
  authority: the list reconciles it with the session files and rebuilds it
  whenever a file is missing from the index, an entry is stale, or the index
  is unreadable.
* Decisions that depend on the current version, the total session count, or
  the case-insensitive identity of an id are serialized by one process-wide
  lock.
* Read paths never create the sessions directory.  Index repairs are persisted
  only while the maintenance lease can be reserved; during jobs or maintenance
  the list is rebuilt in memory without touching disk.
* Error messages and log lines never include titles, message bodies, request
  bodies, or credentials.  Messages are opaque JSON to this module.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .. import config
from . import jobs

SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{6,64}")
SESSION_SUFFIX = ".json"
INDEX_NAME = "sessions.index.json"
MAX_TITLE_CHARS = 80
MAX_MESSAGES = 400
MAX_SESSION_BYTES = 8 * 1024 * 1024
# The JSON transport can escape non-ASCII or control characters (up to 3x for
# astral characters such as emoji), so the request envelope needs headroom
# over the stored-session limit.  Stored sessions keep the strict 8 MiB cap.
MAX_REQUEST_BYTES = MAX_SESSION_BYTES * 4
MAX_SESSIONS = 300
PREVIEW_CHARS = 60
DEFAULT_TITLE = "新对话"

_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CLOCK$", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_METADATA_STEMS = frozenset({".index", "index"})

_LOCK = threading.RLock()
_LAST_STAMP: str | None = None
_LOGGER = logging.getLogger(__name__)


class AgentSessionsError(Exception):
    """An API-safe error for reading or writing agent sessions."""

    def __init__(self, status_code: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail


def validate_session_id(session_id: Any) -> str:
    """Return a safe session id or raise an API-safe error."""
    if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
        raise AgentSessionsError(400, "invalid_input", "会话 ID 无效。")
    # These names are device names on Windows even when they carry an
    # extension; the metadata file lives beside the sessions directory and is
    # not a valid session id (it contains dots).
    if session_id.upper() in _WINDOWS_RESERVED_NAMES or session_id.casefold() in _METADATA_STEMS:
        raise AgentSessionsError(400, "invalid_input", "会话 ID 无效。")
    return session_id


def normalize_title(title: Any) -> str:
    if not isinstance(title, str):
        raise AgentSessionsError(400, "invalid_input", "标题必须是字符串。")
    if not title.strip():
        return DEFAULT_TITLE
    if len(title) > MAX_TITLE_CHARS:
        raise AgentSessionsError(400, "invalid_input", f"标题最多 {MAX_TITLE_CHARS} 个字符。")
    return title


def validate_messages(messages: Any) -> list[Any]:
    if not isinstance(messages, list):
        raise AgentSessionsError(400, "invalid_input", "messages 必须是数组。")
    if len(messages) > MAX_MESSAGES:
        raise AgentSessionsError(
            413, "too_large", f"单条对话最多 {MAX_MESSAGES} 条消息，请删减后再保存。"
        )
    return messages


def preview_for(messages: list[Any]) -> str:
    """Return the first user message's display text, truncated to 60 code points."""
    for item in messages:
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = item.get("content")
        if isinstance(content, str):
            text = content
        else:
            fallback = item.get("text")
            text = fallback if isinstance(fallback, str) else ""
        return text[:PREVIEW_CHARS]
    return ""


def _is_reparse(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = path.lstat()
    except OSError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _is_within(path: Path, root: Path) -> bool:
    child_key = os.path.normcase(os.path.abspath(str(path)))
    root_key = os.path.normcase(os.path.abspath(str(root)))
    try:
        return os.path.commonpath([child_key, root_key]) == root_key
    except ValueError:
        return False


def _sessions_dir(*, create: bool = True) -> Path | None:
    data = Path(config.PATHS.data)
    agent = data / "agent"
    root = agent / "sessions"
    for parent in (agent, root):
        if _is_reparse(parent):
            raise AgentSessionsError(500, "storage_unavailable", "对话存储目录不可用。")
    if create:
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise AgentSessionsError(500, "storage_unavailable", "对话存储目录不可用。") from exc
    else:
        try:
            if agent.exists() and not agent.is_dir():
                raise AgentSessionsError(500, "storage_unavailable", "对话存储目录不可用。")
            if not root.exists():
                return None
            if not root.is_dir():
                raise AgentSessionsError(500, "storage_unavailable", "对话存储目录不可用。")
        except OSError as exc:
            raise AgentSessionsError(500, "storage_unavailable", "对话存储目录不可用。") from exc
    if _is_reparse(agent) or _is_reparse(root):
        raise AgentSessionsError(500, "storage_unavailable", "对话存储目录不可用。")
    if not root.is_dir():
        raise AgentSessionsError(500, "storage_unavailable", "对话存储目录不可用。")
    try:
        data_real = data.resolve()
        root_real = root.resolve()
    except OSError as exc:
        raise AgentSessionsError(500, "storage_unavailable", "对话存储目录不可用。") from exc
    if not _is_within(root_real, data_real):
        raise AgentSessionsError(500, "storage_unavailable", "对话存储目录不在数据目录内。")
    return root


def _session_files(root: Path) -> dict[str, Path]:
    """Return valid session files by their on-disk id, ignoring links/metadata."""
    files: dict[str, Path] = {}
    try:
        with os.scandir(root) as scanner:
            entries = list(scanner)
    except FileNotFoundError:
        return files
    except OSError as exc:
        raise AgentSessionsError(500, "storage_unavailable", "对话存储目录不可用。") from exc
    for entry in entries:
        name = entry.name
        if name.startswith(".") or not name.lower().endswith(SESSION_SUFFIX):
            continue
        stem = name[: -len(SESSION_SUFFIX)]
        if not SESSION_ID_RE.fullmatch(stem):
            continue
        if stem.upper() in _WINDOWS_RESERVED_NAMES or stem.casefold() in _METADATA_STEMS:
            continue
        try:
            if entry.is_symlink() or _is_reparse(Path(entry.path)):
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
        except OSError:
            continue
        files[stem] = Path(entry.path)
    return files


def _find_existing_id(session_id: str, files: dict[str, Path]) -> str | None:
    target = session_id.casefold()
    candidates = [existing for existing in files if existing.casefold() == target]
    if not candidates:
        return None
    # Prefer the exact spelling; otherwise choose deterministically.
    candidates.sort(key=lambda value: (value != session_id, value))
    return candidates[0]


def _now_stamp(previous: str | None = None) -> str:
    """Return a lexicographically sortable UTC timestamp, strictly newer than ``previous``."""
    global _LAST_STAMP
    now = datetime.now(timezone.utc)
    floor = now
    for value in (previous, _LAST_STAMP):
        if not isinstance(value, str) or not value:
            continue
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        parsed = parsed.astimezone(timezone.utc)
        if parsed >= floor:
            floor = parsed + timedelta(microseconds=1)
    stamp = floor.isoformat(timespec="microseconds")
    _LAST_STAMP = stamp
    return stamp


def _atomic_write(path: Path, data: bytes) -> None:
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def _load_session(path: Path, expected_id: str) -> dict[str, Any] | None:
    if _is_reparse(path):
        raise AgentSessionsError(500, "storage_unavailable", "对话数据无法读取。")
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AgentSessionsError(500, "storage_unavailable", "对话数据无法读取。") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise AgentSessionsError(500, "storage_unavailable", "对话数据无法读取。") from exc
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        raise AgentSessionsError(500, "storage_unavailable", "对话数据无法读取。")
    title = data.get("title")
    created_at = data.get("created_at")
    updated_at = data.get("updated_at")
    return {
        "id": expected_id,
        "title": title if isinstance(title, str) else DEFAULT_TITLE,
        "created_at": created_at if isinstance(created_at, str) else "",
        "updated_at": updated_at if isinstance(updated_at, str) else "",
        "messages": data["messages"],
    }


def _serialize_session(session: dict[str, Any]) -> bytes:
    try:
        raw = json.dumps(
            session,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError) as exc:
        raise AgentSessionsError(400, "invalid_input", "消息内容无法保存。") from exc
    if len(raw) > MAX_SESSION_BYTES:
        raise AgentSessionsError(
            413, "too_large",
            f"单条对话超过 {MAX_SESSION_BYTES // (1024 * 1024)} MiB，请删减消息后再保存。",
        )
    return raw


def _entry_for(session: dict[str, Any], path: Path) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": session["id"],
        "title": session["title"],
        "created_at": session["created_at"],
        "updated_at": session["updated_at"],
        "message_count": len(session["messages"]),
        "preview": preview_for(session["messages"]),
    }
    try:
        st = path.stat()
    except OSError:
        return entry
    entry["_size"] = st.st_size
    entry["_mtime_ns"] = st.st_mtime_ns
    return entry


def _index_path(root: Path) -> Path:
    """The lightweight index is a sibling, never a session file in ``root``."""
    return root.parent / INDEX_NAME


def _read_index(root: Path) -> list[dict[str, Any]]:
    path = _index_path(root)
    if not path.is_file() or _is_reparse(path):
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return []
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return []
    items = payload.get("items")
    if not isinstance(items, list):
        return []
    entries: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        session_id = item.get("id")
        if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
            continue
        title = item.get("title")
        created_at = item.get("created_at")
        updated_at = item.get("updated_at")
        count = item.get("message_count")
        preview = item.get("preview")
        if not isinstance(title, str) or not isinstance(created_at, str) or not isinstance(updated_at, str):
            continue
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            continue
        if not isinstance(preview, str):
            continue
        entry: dict[str, Any] = {
            "id": session_id,
            "title": title,
            "created_at": created_at,
            "updated_at": updated_at,
            "message_count": count,
            "preview": preview,
        }
        size = item.get("_size")
        mtime = item.get("_mtime_ns")
        if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
            entry["_size"] = size
        if isinstance(mtime, int) and not isinstance(mtime, bool):
            entry["_mtime_ns"] = mtime
        entries.append(entry)
    return entries


def _write_index(root: Path, entries: list[dict[str, Any]]) -> None:
    ordered = sorted(entries, key=lambda entry: entry["updated_at"], reverse=True)
    raw = json.dumps(
        {"version": 1, "items": ordered},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    index_path = _index_path(root)
    if _is_reparse(index_path):
        try:
            index_path.unlink()
        except OSError as exc:
            raise OSError("index path is not writable") from exc
    _atomic_write(index_path, raw)


def _try_write_index(root: Path, entries: list[dict[str, Any]]) -> None:
    """Persist a repaired index only when no job or maintenance is active.

    Reads stay available while the application is busy.  The index is only a
    cache, so an in-memory rebuild is enough until a later idle request.
    """
    try:
        with jobs.MANAGER.maintenance_gate("agent_sessions_read", "整理对话索引"):
            _write_index(root, entries)
    except jobs.ManagerBusyError:
        return
    except OSError:
        _LOGGER.warning("Could not update the agent session index.")


def _entry_matches_file(entry: dict[str, Any], path: Path) -> bool:
    try:
        st = path.stat()
    except OSError:
        return False
    return entry.get("_size") == st.st_size and entry.get("_mtime_ns") == st.st_mtime_ns


def _index_entries(root: Path) -> list[dict[str, Any]]:
    files = _session_files(root)
    file_by_key = {session_id.casefold(): (session_id, path) for session_id, path in files.items()}
    entries = _read_index(root)
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    changed = False

    # Keep the existing index order for entries that still match their file.
    for entry in entries:
        key = entry["id"].casefold()
        target = file_by_key.get(key)
        if key in seen or target is None:
            changed = True
            continue
        session_id, path = target
        if entry["id"] != session_id or not _entry_matches_file(entry, path):
            changed = True
            continue
        result.append(entry)
        seen.add(key)

    # Repair missing/stale entries by reading only that session.
    for session_id, path in files.items():
        key = session_id.casefold()
        if key in seen:
            continue
        changed = True
        try:
            session = _load_session(path, session_id)
        except AgentSessionsError:
            continue
        if session is None:
            continue
        result.append(_entry_for(session, path))
        seen.add(key)

    if changed:
        _try_write_index(root, result)
    result.sort(key=lambda entry: entry["updated_at"], reverse=True)
    return result


def _safe_update_index(root: Path, entry: dict[str, Any]) -> None:
    try:
        entries = _read_index(root)
        key = entry["id"].casefold()
        merged: list[dict[str, Any]] = []
        replaced = False
        for existing in entries:
            if existing["id"].casefold() == key:
                if not replaced:
                    merged.append(entry)
                    replaced = True
                continue
            merged.append(existing)
        if not replaced:
            merged.append(entry)
        _write_index(root, merged)
    except OSError:
        _LOGGER.warning("Could not update the agent session index.")


def _safe_remove_index_entry(root: Path, session_id: str) -> None:
    try:
        entries = _read_index(root)
        key = session_id.casefold()
        _write_index(root, [entry for entry in entries if entry["id"].casefold() != key])
    except OSError:
        _LOGGER.warning("Could not update the agent session index.")


def require_writes_allowed() -> None:
    """Immediate idle probe for callers; write methods reserve the lease under ``_LOCK``."""
    if not jobs.MANAGER.is_idle():
        raise jobs.ManagerBusyError("有任务正在排队或运行，请结束后再操作。")


def list_sessions() -> list[dict[str, Any]]:
    with _LOCK:
        root = _sessions_dir(create=False)
        if root is None:
            return []
        entries = _index_entries(root)
        return [
            {
                "id": entry["id"],
                "title": entry["title"],
                "created_at": entry["created_at"],
                "updated_at": entry["updated_at"],
                "message_count": entry["message_count"],
                "preview": entry["preview"],
            }
            for entry in entries
        ]


def get_session(session_id: str) -> dict[str, Any]:
    clean_id = validate_session_id(session_id)
    with _LOCK:
        root = _sessions_dir(create=False)
        if root is None:
            raise AgentSessionsError(404, "not_found", "会话不存在。")
        files = _session_files(root)
        actual = _find_existing_id(clean_id, files)
        if actual is None:
            raise AgentSessionsError(404, "not_found", "会话不存在。")
        session = _load_session(files[actual], actual)
        if session is None:
            raise AgentSessionsError(404, "not_found", "会话不存在。")
        return session


def save_session(
    session_id: str,
    title: Any,
    messages: Any,
    base_updated_at: str | None = None,
) -> dict[str, Any]:
    """Create or whole-replace one session, optionally guarded by a version."""
    clean_id = validate_session_id(session_id)
    clean_title = normalize_title(title)
    clean_messages = validate_messages(messages)
    if base_updated_at is not None and not isinstance(base_updated_at, str):
        raise AgentSessionsError(400, "invalid_input", "base_updated_at 必须是字符串。")

    with _LOCK:
        with jobs.MANAGER.maintenance_gate("agent_sessions", "保存对话"):
            root = _sessions_dir(create=True)
            files = _session_files(root)
            actual = _find_existing_id(clean_id, files)
            current: dict[str, Any] | None = None
            if actual is not None:
                current = _load_session(files[actual], actual)
                if current is None:
                    actual = None

            if base_updated_at is not None:
                if current is None or current["updated_at"] != base_updated_at:
                    raise AgentSessionsError(
                        409, "session_conflict", "该对话已被他人更新，请刷新后再继续。"
                    )

            if current is None:
                if len(files) >= MAX_SESSIONS:
                    raise AgentSessionsError(
                        409, "session_limit", f"会话已达 {MAX_SESSIONS} 个上限，请先删除旧会话"
                    )
                actual = clean_id
                created_at = _now_stamp()
                updated_at = created_at
            else:
                created_at = current["created_at"] or _now_stamp()
                updated_at = _now_stamp(current["updated_at"])

            session = {
                "id": actual,
                "title": clean_title,
                "created_at": created_at,
                "updated_at": updated_at,
                "messages": clean_messages,
            }
            raw = _serialize_session(session)
            path = root / f"{actual}.json"
            if _is_reparse(path):
                raise AgentSessionsError(500, "storage_unavailable", "对话数据无法保存。")
            _atomic_write(path, raw)
            _safe_update_index(root, _entry_for(session, path))
            return session


def patch_session(session_id: str, title: Any) -> dict[str, Any]:
    """Change only the title and keep messages untouched."""
    clean_id = validate_session_id(session_id)
    clean_title = normalize_title(title)
    with _LOCK:
        with jobs.MANAGER.maintenance_gate("agent_sessions", "更新对话标题"):
            root = _sessions_dir(create=True)
            files = _session_files(root)
            actual = _find_existing_id(clean_id, files)
            if actual is None:
                raise AgentSessionsError(404, "not_found", "会话不存在。")
            current = _load_session(files[actual], actual)
            if current is None:
                raise AgentSessionsError(404, "not_found", "会话不存在。")
            session = {
                "id": actual,
                "title": clean_title,
                "created_at": current["created_at"],
                "updated_at": _now_stamp(current["updated_at"]),
                "messages": current["messages"],
            }
            raw = _serialize_session(session)
            path = root / f"{actual}.json"
            if _is_reparse(path):
                raise AgentSessionsError(500, "storage_unavailable", "对话数据无法保存。")
            _atomic_write(path, raw)
            _safe_update_index(root, _entry_for(session, path))
            return session


def delete_session(session_id: str) -> dict[str, Any]:
    """Delete exactly one session file; other agent data stays untouched."""
    clean_id = validate_session_id(session_id)
    with _LOCK:
        with jobs.MANAGER.maintenance_gate("agent_sessions", "删除对话"):
            root = _sessions_dir(create=True)
            files = _session_files(root)
            actual = _find_existing_id(clean_id, files)
            if actual is None:
                raise AgentSessionsError(404, "not_found", "会话不存在。")
            path = files[actual]
            if _is_reparse(path):
                raise AgentSessionsError(500, "storage_unavailable", "对话数据无法删除。")
            try:
                path.unlink()
            except FileNotFoundError as exc:
                raise AgentSessionsError(404, "not_found", "会话不存在。") from exc
            except OSError as exc:
                raise AgentSessionsError(500, "storage_unavailable", "对话数据无法删除。") from exc
            _safe_remove_index_entry(root, actual)
            return {"deleted": True, "id": actual}
