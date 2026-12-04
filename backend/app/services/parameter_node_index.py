"""Persistent leaf membership over the existing exact per-source row index.

A leaf is an ordered set of row ordinals. Adjacent ordinals are stored as
ranges with a cumulative rank, so unfiltered counts and deep pages are cheap.
The sidecar is specific to the row-index version, source version and tree rules.
It contains no parameter values or profile overrides.
"""

from __future__ import annotations

import itertools
import os
import sqlite3
import threading
import uuid
from contextlib import closing
from pathlib import Path

from lxml import etree

from . import parameter_editor, parameter_index, sector_tree


_VERSION = "b4-parameter-leaves-v1"
_CONTEXT_COLUMNS = ", ".join(parameter_editor.SECTOR_CONTEXT_KEYS)
_STATS_LOCK = threading.Lock()
_STATS = {"builds": 0, "build_waits": 0, "model_yields": 0}


def _sidecar_path(base: Path) -> Path:
    return base.with_suffix(".leaves.sqlite3")


def _sidecar_meta(identity: tuple[Path, int, int]) -> dict[str, str]:
    path, size, stamp = identity
    return {
        "source": os.path.normcase(str(path)),
        "size": str(size),
        "mtime_ns": str(stamp),
        "row_index": parameter_index.INDEX_VERSION,
        "rules": sector_tree.RULES_VERSION,
        "version": _VERSION,
        "complete": "1",
    }


def _is_current(dest: Path, meta: dict[str, str]) -> bool:
    if not dest.is_file():
        return False
    try:
        with closing(parameter_index._connect_ro(dest)) as conn:
            return (
                parameter_index._read_meta(conn) == meta
                and conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master "
                    "WHERE type='table' AND name IN ('leaf_counts', 'spans')"
                ).fetchone()[0] == 2
            )
    except (OSError, sqlite3.Error):
        return False


def _build(base: Path, identity: tuple[Path, int, int], dest: Path, meta: dict) -> None:
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with closing(sqlite3.connect(tmp)) as dest_conn, closing(
            parameter_index._connect_ro(base)
        ) as row_conn:
            if not parameter_index._meta_matches(parameter_index._read_meta(row_conn), identity):
                raise parameter_index.SourceChanged()
            dest_conn.executescript("""
                PRAGMA journal_mode=OFF;
                PRAGMA synchronous=OFF;
                CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE leaf_counts(leaf TEXT PRIMARY KEY, total INTEGER NOT NULL);
                CREATE TABLE spans(
                    leaf TEXT NOT NULL, rank INTEGER NOT NULL,
                    first_ord INTEGER NOT NULL, last_ord INTEGER NOT NULL,
                    PRIMARY KEY(leaf, rank)
                ) WITHOUT ROWID;
                """)
            _write_membership(row_conn, dest_conn)
            dest_conn.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
            dest_conn.commit()
        if not parameter_index._still_current(identity[0], identity):
            raise parameter_index.SourceChanged()
        parameter_index._replace_atomic(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def _write_membership(row_conn: sqlite3.Connection, dest_conn: sqlite3.Connection) -> None:
    # Read just the structural columns once. Legacy v2 files can be upgraded
    # without reopening XML, recreating IDs, or changing the original database.
    cursor = row_conn.execute(f"SELECT ord, {_CONTEXT_COLUMNS} FROM rows ORDER BY ord")
    cursor.row_factory = None
    totals: dict[str, int] = {}
    pending: dict[str, tuple[int, int, int]] = {}
    batch: list[tuple[str, int, int, int]] = []

    def put(leaf: str, span: tuple[int, int, int]) -> None:
        batch.append((leaf, *span))
        if len(batch) >= parameter_index._BUILD_BATCH:
            dest_conn.executemany("INSERT INTO spans VALUES (?, ?, ?, ?)", batch)
            batch.clear()

    # Most XML has runs of scalar values sharing a context. Classify once per
    # context run, and reuse the same classifier cache as the compact summary.
    for context, records in itertools.groupby(cursor, lambda row: row[1:]):
        first = next(records)[0]
        last = first
        for record in records:
            last = record[0]
            if last % parameter_index._BUILD_BATCH == 0:
                parameter_index.throttle_model()
        for leaf in sector_tree._leaf_matches(context):
            prior = pending.get(leaf)
            if prior is not None and prior[2] + 1 == first:
                pending[leaf] = (prior[0], prior[1], last)
            else:
                if prior is not None:
                    put(leaf, prior)
                pending[leaf] = (totals.get(leaf, 0), first, last)
            totals[leaf] = totals.get(leaf, 0) + last - first + 1
        parameter_index.throttle_model()

    for leaf, span in pending.items():
        put(leaf, span)
    dest_conn.executemany("INSERT INTO spans VALUES (?, ?, ?, ?)", batch)
    dest_conn.executemany("INSERT INTO leaf_counts VALUES (?, ?)", totals.items())


def _ensure(base: Path, identity: tuple[Path, int, int]) -> Path:
    dest = _sidecar_path(base)
    meta = _sidecar_meta(identity)
    if _is_current(dest, meta):
        return dest
    with parameter_index._path_lock(str(dest)):
        if _is_current(dest, meta):
            return dest
        with parameter_index.cold_build_slot(_STATS_LOCK, _STATS, summary=False):
            lock = dest.with_suffix(dest.suffix + ".lock")
            acquired = parameter_index._acquire_file_lock(lock)
            try:
                if _is_current(dest, meta):
                    return dest
                if not acquired:
                    raise TimeoutError("等待部门行索引构建超时，请稍后重试。")
                with _STATS_LOCK:
                    _STATS["builds"] += 1
                _build(base, identity, dest, meta)
                parameter_index._cleanup_temps(dest)
            finally:
                if acquired:
                    lock.unlink(missing_ok=True)
    return dest


# Keep spans as the outer loop so SQLite seeks into the row index by ordinal.
_JOIN = """
    FROM membership.spans AS span
    CROSS JOIN main.rows AS row ON row.ord BETWEEN span.first_ord AND span.last_ord
"""
_COLUMNS = ", ".join(f"row.{name}" for name in parameter_index._ROW_COLUMNS)


def _write_search_overrides(conn: sqlite3.Connection, overrides: dict) -> None:
    conn.execute("CREATE TEMP TABLE edited(row_id TEXT PRIMARY KEY, search_text TEXT)")

    def rows():
        for key in overrides:
            record = conn.execute(
                f"SELECT {parameter_index._SELECT_COLUMNS} FROM main.rows WHERE row_id = ?",
                (key,),
            ).fetchone()
            if record is not None:
                yield key, parameter_index._search_text(
                    key, parameter_index._row_dict(record), overrides
                )

    conn.executemany("INSERT INTO edited VALUES (?, ?)", rows())


def _query_index(
    base, membership, identity, node, source, words, fields, filters, offset, limit, overrides,
):
    with closing(parameter_index._connect_ro(base)) as conn:
        conn.execute("ATTACH DATABASE ? AS membership", (f"{membership.as_uri()}?mode=ro",))
        # The base and sidecar each publish atomically. Check the versions of
        # these particular opened handles before using ordinals across them.
        base_meta = parameter_index._read_meta(conn)
        meta = _sidecar_meta(identity)
        if (
            not parameter_index._meta_matches(base_meta, identity)
            or dict(conn.execute("SELECT key, value FROM membership.meta")) != meta
        ):
            raise parameter_index.SourceChanged()
        counts = conn.execute(
            "SELECT total FROM membership.leaf_counts WHERE leaf = ?", (node,)
        ).fetchone()
        if counts is None:
            return [], 0
        total = counts[0]

        if not words and not fields and not filters:
            if limit == 0 or offset >= total:
                return [], total
            # Seek to the first intersecting span and clip the ordinal bounds
            # inside each span. Neither high offsets nor big spans are scanned.
            first_rank = conn.execute(
                "SELECT rank FROM membership.spans WHERE leaf = ? AND rank <= ? "
                "ORDER BY rank DESC LIMIT 1", (node, offset),
            ).fetchone()[0]
            records = conn.execute(
                f"SELECT {_COLUMNS} FROM membership.spans AS span CROSS JOIN main.rows AS row "
                "ON row.ord BETWEEN span.first_ord + max(0, ? - span.rank) "
                "AND min(span.last_ord, span.first_ord + ? - 1 - span.rank) "
                "WHERE span.leaf = ? AND span.rank >= ? AND span.rank < ? "
                "ORDER BY span.rank, row.ord",
                (offset, offset + limit, node, first_rank, offset + limit),
            ).fetchall()
        else:
            clauses, params = parameter_index._where(fields, filters)
            predicate = " AND ".join(["span.leaf = ?", *clauses])
            values = [node, *params]
            join = _JOIN
            if words:
                search = "row.search_text"
                if overrides:
                    _write_search_overrides(conn, overrides)
                    join += " LEFT JOIN temp.edited AS edit ON edit.row_id = row.row_id"
                    search = "coalesce(edit.search_text, row.search_text)"
                for word in words:
                    predicate += f" AND instr(? || ' ' || {search}, ?) > 0"
                    values.extend((source.casefold(), word))
            total = conn.execute(
                f"SELECT count(*) {join} WHERE {predicate}", values
            ).fetchone()[0]
            if limit == 0 or offset >= total:
                return [], total
            records = conn.execute(
                f"SELECT {_COLUMNS} {join} WHERE {predicate} "
                "ORDER BY span.rank, row.ord LIMIT ? OFFSET ?",
                [*values, limit, offset],
            ).fetchall()
    return [(record["row_id"], parameter_index._row_dict(record)) for record in records], total


def _source_page(source, path, node, words, fields, filters, offset, limit, overrides):
    unfiltered = not (words or fields or filters)
    for _attempt in range(2):
        identity = parameter_index._file_identity(path)
        base = parameter_index._cache_path(identity)
        if not parameter_index._index_is_valid(base, identity):
            # The compact tree summary cheaply excludes unrelated files and,
            # on plain queries, supplies counts for files outside the page.
            real, size, stamp = identity
            metrics = sector_tree._file_metrics(str(real), size, stamp).get(node)
            count = metrics["rows"] if metrics else 0
            if not parameter_index._still_current(path, identity):
                continue
            if not count or (unfiltered and (limit == 0 or offset >= count)):
                return [], count
            base, identity = parameter_index._ensure(path)
        try:
            membership = _ensure(base, identity)
            rows, count = _query_index(
                base, membership, identity, node, source,
                words, fields, filters, offset, limit, overrides,
            )
        except parameter_index.SourceChanged:
            continue
        if parameter_index._still_current(path, identity):
            return rows, count
    raise parameter_index.SourceChanged("源文件在查询部门参数时持续变化，请稍后重试。")


def query_page(paths, node, *, words, fields, filters, offset, limit, overrides, skip_invalid=False):
    """Count all matching sources and retrieve only the global page window."""
    total = 0
    found = []
    for source, path in sorted(paths.items()):
        try:
            rows, count = _source_page(
                source, path, node, words, fields, filters,
                max(0, offset - total), limit - len(found), overrides.get(source, {}),
            )
        except (FileNotFoundError, etree.XMLSyntaxError):
            # The tree excludes missing or malformed XML components. Keep the
            # regular error when the caller selects such a source explicitly.
            if not skip_invalid:
                raise
            continue
        total += count
        found.extend((source, key, row) for key, row in rows)
    return found, total
