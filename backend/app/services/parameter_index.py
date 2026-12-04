"""Persistent per-source index shared by parameter row and series views.

One source XML file is parsed at most once per (real path, size, mtime_ns,
index version).  Rows are streamed into a temporary SQLite database which is
atomically moved into the Studio cache, so a reader never observes a partially
built or stale index.  The index stores original values only; profile parameter
overrides are layered on at request time.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from ..config import PATHS
from . import parameter_editor

# v2 stores renewable subresources without replacing their parent resource.
INDEX_VERSION = "b4-parameter-index-v2"
CACHE_DIRNAME = "parameter-index"

_IDENTITY_KEYS = (
    "region",
    "supplysector",
    "subsector",
    "technology",
    "input",
    "policy",
    "market",
    "sector",
    "resource",
    "subresource",
)
# Storage order must match _ROW_COLUMNS exactly.
_STORED_KEYS = (
    "region",
    "supplysector",
    "subsector",
    "technology",
    "input",
    "market",
    "policy",
    "sector",
    "resource",
    "subresource",
)
# Original context order used to rebuild a row dict; ordering only affects the
# concatenated search text, where words never span the joining spaces.
_ROW_KEYS = (
    "region",
    "sector",
    "supplysector",
    "subsector",
    "technology",
    "resource",
    "subresource",
    "policy",
    "input",
    "market",
    "year",
    "unit",
)
_FILTER_COLUMNS = ("region", "supplysector", "subsector", "technology")
_ROW_COLUMNS = (
    "row_id",
    "region",
    "supplysector",
    "subsector",
    "technology",
    "input",
    "market",
    "policy",
    "sector",
    "resource",
    "subresource",
    "year",
    "unit",
    "field",
    "label",
    "value",
    "path_hash",
    "search_text",
)
_SELECT_COLUMNS = ", ".join(_ROW_COLUMNS)

_BUILD_BATCH = 5_000
_BUILD_ATTEMPTS = 3
SUMMARY_WORKERS = 4
_COLD_CONDITION = threading.Condition()
_COLD_SLOTS = 0
_ROW_BUILDER = False
_ACTIVE_MODEL_OWNER: int | None = None
_COLD_THREAD = threading.local()
_LOCK_TIMEOUT = 180.0
_LOCK_STALE = 600.0
_TEMP_MAX_AGE = 86_400.0

_THREAD_LOCK = threading.RLock()
_PATH_LOCKS: dict[str, threading.Lock] = {}
_STATS_LOCK = threading.Lock()
_STATS = {"builds": 0, "build_waits": 0, "model_yields": 0}


def stats() -> dict[str, int]:
    with _STATS_LOCK:
        return dict(_STATS)


def reset_stats() -> None:
    with _STATS_LOCK:
        for name in _STATS:
            _STATS[name] = 0


def model_active() -> bool:
    try:
        from .policy_market_index import model_running

        return bool(model_running())
    except Exception:
        return False


def yield_to_model(stats_lock, counters) -> None:
    if model_active():
        with stats_lock:
            counters["model_yields"] += 1
        time.sleep(0.002)


def throttle_model() -> None:
    """Reduce in-flight parallelism at batch boundaries if a run starts."""
    global _ACTIVE_MODEL_OWNER
    state = getattr(_COLD_THREAD, "state", None)
    if state is None or time.monotonic() < state[0]:
        return
    worker = threading.get_ident()
    with _COLD_CONDITION:
        while model_active():
            if _ACTIVE_MODEL_OWNER in (None, worker):
                _ACTIVE_MODEL_OWNER = worker
                break
            _COLD_CONDITION.wait(timeout=0.25)
        else:
            if _ACTIVE_MODEL_OWNER == worker:
                _ACTIVE_MODEL_OWNER = None
                _COLD_CONDITION.notify_all()
            state[0] = time.monotonic() + 0.25
            return
    time.sleep(0.012)
    state[0] = time.monotonic() + 0.05


@contextmanager
def cold_build_slot(stats_lock, counters, *, summary: bool):
    """Share a process-wide cold-build budget and keep SQLite to one writer."""
    global _COLD_SLOTS, _ROW_BUILDER, _ACTIVE_MODEL_OWNER
    with _COLD_CONDITION:
        waited = False
        while True:
            limit = 1 if model_active() else SUMMARY_WORKERS
            if _COLD_SLOTS < limit and (summary or not _ROW_BUILDER):
                break
            if not waited:
                with stats_lock:
                    counters["build_waits"] += 1
                waited = True
            _COLD_CONDITION.wait(timeout=0.25)
        _COLD_SLOTS += 1
        if not summary:
            _ROW_BUILDER = True
    _COLD_THREAD.state = [0.0]
    try:
        yield
    finally:
        del _COLD_THREAD.state
        with _COLD_CONDITION:
            _COLD_SLOTS -= 1
            if _ACTIVE_MODEL_OWNER == threading.get_ident():
                _ACTIVE_MODEL_OWNER = None
            if not summary:
                _ROW_BUILDER = False
            _COLD_CONDITION.notify_all()


class SourceChanged(RuntimeError):
    """The source file changed while its index was being built."""


def _file_identity(source: Path) -> tuple[Path, int, int]:
    path = Path(source).resolve()
    stat = path.stat()
    return path, stat.st_size, stat.st_mtime_ns


def _cache_dir() -> Path:
    return PATHS.cache / CACHE_DIRNAME


def _cache_path(identity: tuple[Path, int, int]) -> Path:
    """One index file per real source path; the full identity lives in meta.

    A fixed name keeps disk use bounded to one copy per source.  Size, mtime_ns
    and the index version in ``meta`` decide whether that copy is current.
    """
    token = os.path.normcase(str(identity[0])).encode("utf-8")
    digest = hashlib.sha256(token).hexdigest()[:32]
    return _cache_dir() / f"{digest}.sqlite3"


def _connect_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def _read_meta(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        return {row[0]: row[1] for row in conn.execute("SELECT key, value FROM meta")}
    except sqlite3.Error:
        return {}


def _meta_matches(meta: dict[str, str], identity: tuple[Path, int, int]) -> bool:
    path, size, stamp = identity
    return (
        meta.get("version") == INDEX_VERSION
        and os.path.normcase(meta.get("source", "")) == os.path.normcase(str(path))
        and meta.get("size") == str(size)
        and meta.get("mtime_ns") == str(stamp)
        and meta.get("complete") == "1"
    )


def _index_is_valid(path: Path, identity: tuple[Path, int, int]) -> bool:
    if not path.is_file():
        return False
    try:
        with closing(_connect_ro(path)) as conn:
            meta = _read_meta(conn)
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
    except (OSError, sqlite3.Error):
        return False
    return "rows" in tables and _meta_matches(meta, identity)


def _display_values(key: str, row: dict, overrides: dict | None) -> dict:
    display = {name: value for name, value in row.items() if not name.startswith("_")}
    specified = bool(overrides and key in overrides)
    display.update(
        id=key,
        original=row["value"],
        value=overrides.get(key, row["value"]) if overrides else row["value"],
        specified=specified,
    )
    display.setdefault("year", None)
    display.setdefault("unit", None)
    return display


def _search_text(key: str, row: dict, overrides: dict | None = None) -> str:
    return " ".join(
        str(value)
        for value in _display_values(key, row, overrides).values()
        if value is not None
    ).casefold()


def _path_hash(row: dict) -> str:
    path = row.get("_path") or ()
    return hashlib.blake2b(repr(path).encode("utf-8"), digest_size=16).hexdigest()


def _record(row_id: str, row: dict) -> tuple:
    return (
        row_id,
        *(row.get(name) for name in _STORED_KEYS),
        row.get("year"),
        row.get("unit"),
        row["field"],
        row["label"],
        row["value"],
        _path_hash(row),
        _search_text(row_id, row),
    )


def _row_dict(record: sqlite3.Row | dict) -> dict:
    row: dict = {}
    for name in _ROW_KEYS:
        value = record[name]
        if value is not None:
            row[name] = value
    row["field"] = record["field"]
    row["label"] = record["label"]
    row["value"] = record["value"]
    return row


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE rows("
        "ord INTEGER PRIMARY KEY, "
        "row_id TEXT NOT NULL UNIQUE, "
        "region TEXT, supplysector TEXT, subsector TEXT, technology TEXT, "
        "input TEXT, market TEXT, policy TEXT, sector TEXT, "
        "resource TEXT, subresource TEXT, year TEXT, unit TEXT, "
        "field TEXT NOT NULL, label TEXT NOT NULL, value TEXT NOT NULL, "
        "path_hash TEXT NOT NULL, search_text TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE INDEX rows_field ON rows(field, ord)"
    )
    conn.execute(
        "CREATE INDEX rows_filters ON rows(region, supplysector, subsector, technology, ord)"
    )
    conn.execute(
        "CREATE INDEX rows_series ON rows(field, path_hash, ord)"
    )


def _insert_rows(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    placeholders = ", ".join("?" * (1 + len(_ROW_COLUMNS)))
    conn.executemany(
        "INSERT INTO rows(ord, " + _SELECT_COLUMNS + ") VALUES(" + placeholders + ")",
        rows,
    )


def _replace_atomic(tmp: Path, dest: Path) -> None:
    """Replace the published index, tolerating a short-lived Windows reader."""
    delay = 0.05
    for attempt in range(20):
        try:
            os.replace(tmp, dest)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(delay)


def _build(source: Path, identity: tuple[Path, int, int], dest: Path) -> None:
    path, size, stamp = identity
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    total = 0
    published = False
    conn = sqlite3.connect(str(tmp))
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA temp_store=FILE")
        conn.execute("PRAGMA cache_size=-4096")
        _create_schema(conn)
        batch: list[tuple] = []

        def flush() -> None:
            if batch:
                _insert_rows(conn, batch)
                batch.clear()

        for index, (key, _, row) in enumerate(
            parameter_editor.file_rows(path, include_path=True)
        ):
            batch.append((index, *_record(key, row)))
            total = index + 1
            if len(batch) >= _BUILD_BATCH:
                flush()
                throttle_model()
        flush()
        meta = {
            "version": INDEX_VERSION,
            "source": str(path),
            "size": str(size),
            "mtime_ns": str(stamp),
            "rows": str(total),
            "complete": "1",
        }
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES(?, ?)", list(meta.items())
        )
        conn.commit()
        conn.close()
        conn = None
        if _file_identity(path) != identity:
            raise SourceChanged()
        _replace_atomic(tmp, dest)
        published = True
    finally:
        if conn:
            conn.close()
        if not published:
            tmp.unlink(missing_ok=True)


def _path_lock(key: str) -> threading.Lock:
    with _THREAD_LOCK:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = _PATH_LOCKS[key] = threading.Lock()
        return lock


def _acquire_file_lock(lock_path: Path) -> bool:
    deadline = time.monotonic() + _LOCK_TIMEOUT
    while True:
        try:
            descriptor = os.open(
                lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY
            )
            try:
                os.write(descriptor, str(os.getpid()).encode("ascii"))
            finally:
                os.close(descriptor)
            return True
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > _LOCK_STALE:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)


def _cleanup_temps(dest: Path) -> None:
    """Remove only private temp files left by a crashed build of this source."""
    for candidate in dest.parent.glob(f".{dest.name}.*.tmp"):
        try:
            if time.time() - candidate.stat().st_mtime > _TEMP_MAX_AGE:
                candidate.unlink()
        except OSError:
            continue


def _ensure(source: Path) -> tuple[Path, tuple[Path, int, int]]:
    source = Path(source)
    for _attempt in range(_BUILD_ATTEMPTS):
        identity = _file_identity(source)
        dest = _cache_path(identity)
        if _index_is_valid(dest, identity):
            return dest, identity
        with _path_lock(str(dest)):
            if _index_is_valid(dest, identity):
                return dest, identity
            built = False
            with cold_build_slot(_STATS_LOCK, _STATS, summary=False):
                dest.parent.mkdir(parents=True, exist_ok=True)
                lock_path = dest.with_name(dest.name + ".lock")
                acquired = _acquire_file_lock(lock_path)
                try:
                    if not acquired and not _index_is_valid(dest, identity):
                        raise TimeoutError("等待参数索引构建超时，请稍后重试。")
                    if not _index_is_valid(dest, identity):
                        try:
                            with _STATS_LOCK:
                                _STATS["builds"] += 1
                            built = True
                            _build(source, identity, dest)
                        except SourceChanged:
                            continue
                finally:
                    if acquired:
                        lock_path.unlink(missing_ok=True)
            if built:
                yield_to_model(_STATS_LOCK, _STATS)
            if _index_is_valid(dest, identity):
                _cleanup_temps(dest)
                return dest, identity

    identity = _file_identity(source)
    dest = _cache_path(identity)
    if _index_is_valid(dest, identity):
        return dest, identity
    raise SourceChanged("源文件在建索引过程中持续变化，请稍后重试。")


def _still_current(source: Path, identity: tuple[Path, int, int]) -> bool:
    try:
        return _file_identity(source) == identity
    except OSError:
        return False


def _where(fields: set[str] | None, filters: list[tuple[str, str]]) -> tuple[list[str], list]:
    clauses: list[str] = []
    params: list = []
    if fields:
        names = sorted(fields)
        clauses.append("field IN (" + ",".join("?" * len(names)) + ")")
        params.extend(names)
    for name, value in filters:
        if name not in _FILTER_COLUMNS:
            continue
        clauses.append(f"{name} = ?")
        params.append(value)
    return clauses, params


def _query_with_overrides(
    conn: sqlite3.Connection,
    clauses: list[str],
    params: list,
    source_key: str,
    words: list[str],
    offset: int,
    limit: int,
    overrides: dict,
) -> tuple[list[tuple[str, dict]], int, bool]:
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    found: list[tuple[str, dict]] = []
    total = 0
    prefix = str(source_key).casefold()
    cursor = conn.execute(
        f"SELECT {_SELECT_COLUMNS} FROM rows{where} ORDER BY ord", params
    )
    for record in cursor:
        row = _row_dict(record)
        context = " ".join(
            str(value)
            for value in [prefix, *_display_values(record["row_id"], row, overrides).values()]
            if value is not None
        ).casefold()
        if not all(word in context for word in words):
            continue
        total += 1
        if total > offset and len(found) < limit:
            found.append((record["row_id"], row))
    return found, total, offset + len(found) < total


def _query_once(
    cache_path: Path,
    *,
    source_key: str,
    words: list[str],
    fields: set[str] | None,
    filters: list[tuple[str, str]],
    offset: int,
    limit: int,
    overrides: dict,
) -> tuple[list[tuple[str, dict]], int, bool]:
    clauses, params = _where(fields, filters)
    with closing(_connect_ro(cache_path)) as conn:
        if words and overrides:
            return _query_with_overrides(
                conn, clauses, params, source_key, words, offset, limit, overrides
            )
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        query_params = list(params)
        if words:
            prefix = str(source_key).casefold()
            for word in words:
                where += (
                    " AND " if where else " WHERE "
                ) + "instr(? || ' ' || search_text, ?) > 0"
                query_params.extend([prefix, word])
        total = conn.execute(
            f"SELECT COUNT(*) FROM rows{where}", query_params
        ).fetchone()[0]
        records = conn.execute(
            f"SELECT {_SELECT_COLUMNS} FROM rows{where} ORDER BY ord LIMIT ? OFFSET ?",
            [*query_params, limit, offset],
        ).fetchall()
    found = [(record["row_id"], _row_dict(record)) for record in records]
    return found, total, offset + len(found) < total


def query_page(
    source: Path,
    *,
    source_key: str,
    words: list[str],
    fields: set[str] | None,
    filters: list[tuple[str, str]],
    offset: int,
    limit: int,
    overrides: dict,
) -> tuple[list[tuple[str, dict]], int, bool]:
    for _attempt in range(2):
        cache_path, identity = _ensure(source)
        result = _query_once(
            cache_path,
            source_key=source_key,
            words=words,
            fields=fields,
            filters=filters,
            offset=offset,
            limit=limit,
            overrides=overrides,
        )
        if _still_current(Path(source), identity):
            return result
    raise SourceChanged("源文件在查询参数时持续变化，请稍后重试。")


def collection(source: Path, row_id: str) -> tuple[dict, list[tuple[str, str | None, str]], tuple[Path, int, int]] | None:
    """Return the target record and its whole series, plus the source identity."""
    cache_path, identity = _ensure(source)
    with closing(_connect_ro(cache_path)) as conn:
        record = conn.execute(
            f"SELECT {_SELECT_COLUMNS} FROM rows WHERE row_id = ?", (row_id,)
        ).fetchone()
        if record is None:
            return None
        predicate = ["field = ?", "path_hash = ?"]
        params: list = [record["field"], record["path_hash"]]
        for name in _IDENTITY_KEYS:
            predicate.append(f"{name} IS ?")
            params.append(record[name])
        predicate.append("unit IS ?")
        params.append(record["unit"])
        points = [
            (row["row_id"], row["year"], row["value"])
            for row in conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM rows WHERE "
                + " AND ".join(predicate)
                + " ORDER BY ord",
                params,
            )
        ]
    return _row_dict(record), points, identity
