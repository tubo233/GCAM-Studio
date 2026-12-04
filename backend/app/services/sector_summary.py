"""Compact per-source structure summaries for the sector tree.

The tree needs only the six structural context fields, the parameter fields
present in each context and exact row counts.  It does not need row ids, row
values, search text or a per-row database.  This module extracts that compact
summary directly from the XML and keeps one small JSON file per real source
path, valid for exactly that path + size + mtime_ns + summary version.  The
parameter row index remains a separate, on-demand artefact.

Expat validates plain ASCII XML and its scalar rows are counted in batches.
libxml2 handles XML that requires full text or namespace semantics.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from xml.parsers import expat

from lxml import etree

from ..config import PATHS
from . import parameter_editor, parameter_index

# v4 assigns renewable subresource rows using their parent resource context.
METRICS_VERSION = "b4-sector-metrics-v4"
CACHE_DIRNAME = "sector-summary"

_CONTEXT_KEYS = (
    "supplysector",
    "subsector",
    "technology",
    "resource",
    "subresource",
    "sector",
)
_EMPTY_CONTEXT = (None,) * len(_CONTEXT_KEYS)
_FIELD_BITS = {
    name: 1 << index for index, name in enumerate(parameter_editor.PARAMETER_FIELDS)
}

# These are memory checkpoints only. Other structures, including mixed-case or
# namespaced extensions, are discovered inside each completed native subtree.
_CHECKPOINT_LOCALS = (
    "scenario", "world", "region", "global-technology-database",
    "supplysector", "subsector", "AgSupplySector", "AgSupplySubsector",
    "resource", "subresource", "renewresource",
)
_CHECKPOINTS = tuple(f"{{*}}{name}" for name in _CHECKPOINT_LOCALS)
_QUERIES = threading.local()
# XML 1.0 can also represent these non-ASCII characters stripped by str.strip().
_EXTRA_SPACE = "\x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
_COUNT_PATH = (
    "count(descendant-or-self::*[not(*) and "
    "normalize-space(translate(node()[1][self::text()], $extra, ''))])"
)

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


def _yield_to_model() -> None:
    parameter_index.yield_to_model(_STATS_LOCK, _STATS)


@contextmanager
def _build_guard():
    with parameter_index.cold_build_slot(_STATS_LOCK, _STATS, summary=True):
        with _STATS_LOCK:
            _STATS["builds"] += 1
        yield


SUMMARY_POOL = ThreadPoolExecutor(
    max_workers=parameter_index.SUMMARY_WORKERS, thread_name_prefix="sector-summary"
)


def _cache_dir() -> Path:
    return PATHS.cache / CACHE_DIRNAME


def _cache_path(path: Path, kind: str) -> Path:
    token = os.path.normcase(str(path)).encode("utf-8")
    digest = hashlib.sha256(token).hexdigest()[:32]
    return _cache_dir() / f"{digest}.{kind}.json"


def _identity(source: Path) -> tuple[Path, int, int]:
    path = Path(source).resolve()
    stat = path.stat()
    return path, stat.st_size, stat.st_mtime_ns


def _path_lock(key: str) -> threading.Lock:
    with _THREAD_LOCK:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = _PATH_LOCKS[key] = threading.Lock()
        return lock


def _read_payload(path: Path, version: str, meta: dict[str, str]) -> dict | None:
    try:
        payload = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("version") != version or payload.get("complete") != 1:
        return None
    for key, value in meta.items():
        if str(payload.get(key)) != value:
            return None
    body = payload.get("body")
    return body if isinstance(body, dict) else None


def _replace_atomic(tmp: Path, dest: Path) -> None:
    delay = 0.05
    for attempt in range(20):
        try:
            os.replace(tmp, dest)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(delay)


def _write_payload(path: Path, version: str, meta: dict[str, str], body) -> None:
    payload = {"version": version, "complete": 1, **meta, "body": body}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        _replace_atomic(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _meta(path: Path, size: int, stamp: int) -> dict[str, str]:
    return {
        "source": os.path.normcase(str(path)),
        "size": str(size),
        "mtime_ns": str(stamp),
    }


def _named_context(parent: tuple, tag: str, name: str | None) -> tuple:
    if not name:
        return parent
    keys = parameter_editor._structural_context_keys(tag)
    if not keys:
        return parent
    values = list(parent)
    for key in keys:
        values[_CONTEXT_KEYS.index(key)] = name
    return tuple(values)


def _context(parent: tuple, node) -> tuple:
    return _named_context(parent, node.tag, node.get("name"))


def _record(agg: dict[tuple, list], context: tuple, tag: str) -> None:
    entry = agg.get(context)
    bit = _FIELD_BITS.get(tag, 0)
    if entry is None:
        agg[context] = [bit, 1]
    else:
        entry[0] |= bit
        entry[1] += 1


def _records(agg: dict[tuple, list]) -> tuple[dict, ...]:
    return tuple(
        {
            "supplysector": context[0],
            "subsector": context[1],
            "technology": context[2],
            "resource": context[3],
            "subresource": context[4],
            "sector": context[5],
            "fields": frozenset(
                name for name, bit in _FIELD_BITS.items() if mask & bit
            ),
            "rows": rows,
        }
        for context, (mask, rows) in agg.items()
        if rows > 0
    )


class _CheckpointStream:
    """Give native XML readers a scheduling boundary even in large subtrees."""

    def __init__(self, stream):
        self.stream = stream

    def read(self, count: int) -> bytes:
        parameter_index.throttle_model()
        return self.stream.read(count)


def _scan_exact(source: Path) -> dict[tuple, list]:
    agg: dict[tuple, list] = {}
    stack: list[list] = []
    with source.open("rb") as stream:
        events = etree.iterparse(
            _CheckpointStream(stream),
            events=("start", "end"),
            no_network=True,
            resolve_entities=False,
            huge_tree=True,
        )
        for event, node in events:
            if not isinstance(node.tag, str):
                continue
            if event == "start":
                if stack:
                    stack[-1][2] = True
                context = _context(
                    stack[-1][1] if stack else _EMPTY_CONTEXT,
                    node,
                )
                stack.append([node.tag, context, False])
                continue
            frame = stack.pop()
            if not frame[2]:
                value = (node.text or "").strip()
                if value:
                    _record(agg, frame[1], frame[0])
            node.clear(keep_tail=True)
            parent = node.getparent()
            if parent is not None:
                while node.getprevious() is not None:
                    del parent[0]
    if stack:
        raise ValueError("unbalanced XML")
    return agg


def _add_subtree(agg: dict[tuple, list], root, context: tuple) -> None:
    count = int(_QUERIES.count(root, extra=_EXTRA_SPACE))
    if count:
        mask = 0
        for node in root.iter(*_FIELD_BITS):
            if (node.text or "").strip() and next(node.iterchildren(tag="*"), None) is None:
                mask |= _FIELD_BITS[node.tag]
        entry = agg.get(context)
        if entry is None:
            agg[context] = [mask, count]
        else:
            entry[0] |= mask
            entry[1] += count
    # Leave a child placeholder so its parent still cannot be counted as a
    # scalar leaf. It will disappear when the containing checkpoint is freed.
    root.clear(keep_tail=True)


def _summarize_checkpoint(agg: dict[tuple, list], root) -> None:
    context = _EMPTY_CONTEXT
    for ancestor in reversed(list(root.iterancestors())):
        context = _context(context, ancestor)
    context = _context(context, root)
    scopes = {root: context}
    # Preorder determines each scope's ancestry. In reverse order, clearing
    # child scopes keeps each value in exactly its innermost effective scope.
    for node in _QUERIES.named(root):
        if not parameter_editor._structural_context_keys(node.tag) or not node.get("name"):
            continue
        outer = next(scopes[ancestor] for ancestor in node.iterancestors() if ancestor in scopes)
        scopes[node] = _context(outer, node)
    for node, current in reversed(scopes.items()):
        _add_subtree(agg, node, current)


def _scan_native(source: Path) -> dict[tuple, list]:
    agg: dict[tuple, list] = {}
    if not hasattr(_QUERIES, "count"):
        _QUERIES.count = etree.XPath(_COUNT_PATH)
        _QUERIES.named = etree.XPath("descendant::*[@name]")
    with source.open("rb") as stream:
        # iterparse drives libxml2 while tag filtering avoids Python events for
        # individual values. Its root is available after exhaustion.
        events = etree.iterparse(
            _CheckpointStream(stream), events=("end",), tag=_CHECKPOINTS,
            no_network=True, resolve_entities=False, huge_tree=True,
        )
        for _, node in events:
            if node.getroottree().docinfo.doctype:
                break  # XPath skips unresolved entity nodes; use node.text exactly.
            _summarize_checkpoint(agg, node)
            parameter_index.throttle_model()
        else:
            if not events.root.getroottree().docinfo.doctype:
                _summarize_checkpoint(agg, events.root)
                return agg
    return _scan_exact(source)


# Expat has no per-element callback on this path. Once validation and the
# guards below establish the byte grammar, a start tag followed directly by
# nonblank text and an end tag is necessarily an XML leaf with a value.
_BATCH_SIZE = 2 * 1024 * 1024
_SPLIT = re.compile(rb"<(?=[^/])")
_CONTEXT_TERMS = tuple(re.compile(word) for word in (b"sector", b"technology", b"resource"))
_TAG_AT = re.compile(rb"</?([^ \t\r\n/>]+)[^>]*>")
_ATTR = re.compile(rb"([^ \t\r\n=]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')")
_SCALAR_TAIL = rb"[^>]*+(?<!/)>[ \t\r\n]*+[^<\s][^<]*</"
_SCALAR = re.compile(rb"<[^/!?<\s]" + _SCALAR_TAIL)
_FIELD = re.compile(
    rb"<("
    + b"|".join(name.encode("ascii") for name in _FIELD_BITS)
    + rb")(?=[\s>])"
    + _SCALAR_TAIL
)
_BYTE_FIELDS = {name.encode("ascii"): bit for name, bit in _FIELD_BITS.items()}


class _NeedsNativeXML(ValueError):
    """The source needs the general XML summarizer."""


def _native_only(*_args) -> None:
    raise _NeedsNativeXML


def _check_declaration(_version, encoding, _standalone) -> None:
    if encoding and encoding.lower() not in {"utf-8", "utf8", "us-ascii", "ascii"}:
        raise _NeedsNativeXML


_CONTEXT_PROBE_MAX_BYTES = 64 * 1024


def _proves_no_named_context(path: Path, size: int) -> bool:
    """Return true only for a complete small XML with no named sector context."""
    if size > _CONTEXT_PROBE_MAX_BYTES:
        return False
    with path.open("rb") as stream:
        data = stream.read(size + 1)
    if len(data) != size or not data.isascii() or b"\0" in data:
        return False

    has_context = False

    def start(tag, attributes):
        nonlocal has_context
        if not has_context and attributes.get("name"):
            has_context = bool(parameter_editor._structural_context_keys(tag))

    # Use expanded names and the same predicate as the full scan. Leave DTDs
    # (which can supply name attributes) and other encodings to that scan.
    parser = expat.ParserCreate(namespace_separator="}")
    parser.XmlDeclHandler = _check_declaration
    parser.StartDoctypeDeclHandler = _native_only
    parser.StartElementHandler = start
    try:
        parser.Parse(data, True)
    except (_NeedsNativeXML, expat.ExpatError):
        return False
    return not has_context


def _byte_batches(stream):
    pending = b""
    while True:
        data = pending + stream.read(_BATCH_SIZE - len(pending))
        if len(data) < _BATCH_SIZE:
            if data:
                yield data
            return
        ahead = stream.read(min(64 * 1024, _BATCH_SIZE))
        if not ahead:
            yield data
            return
        boundary = _SPLIT.search(ahead)
        if boundary is None:
            raise _NeedsNativeXML
        yield data + ahead[:boundary.start()]
        pending = ahead[boundary.start():]


def _scope_tags(data: bytes):
    # Each literal uses the regex engine's C substring search. Inspect only
    # hits in the actual tag name, including names composed with extensions.
    folded = data.lower()
    starts = {}
    for term in _CONTEXT_TERMS:
        for hit in term.finditer(folded):
            start = folded.rfind(b"<", 0, hit.start() + 1)
            if start < 0 or start in starts:
                continue
            tag = _TAG_AT.match(data, start)
            if tag is not None and hit.end() <= tag.end(1):
                local = tag.group(1).decode("ascii")
                if parameter_editor._structural_context_keys(local):
                    starts[start] = (tag, local)
    return sorted(starts.items())


def _attribute_name(data: bytes, tag) -> str | None:
    for attr in _ATTR.finditer(data, tag.end(1), tag.end() - 1):
        if attr[1] == b"name":
            value = attr[2] if attr[2] is not None else attr[3]
            # XML normalizes literal attribute whitespace before exposing it.
            return value.replace(b"\r\n", b"\n").translate(_ATTR_SPACE).decode("ascii")
    return None


_ATTR_SPACE = bytes.maketrans(b"\r\n\t", b"   ")


def _add_bytes(agg, data, start, end, context):
    if start >= end:
        return
    block = data[start:end]
    _, count = _SCALAR.subn(b"", block)
    if count:
        entry = agg.setdefault(context, [0, 0])
        entry[1] += count
        if entry[0] != (1 << len(_FIELD_BITS)) - 1:
            for field in set(_FIELD.findall(block)):
                entry[0] |= _BYTE_FIELDS[field]


def _scan_ascii(source: Path) -> dict[tuple, list]:
    parser = expat.ParserCreate(namespace_separator=" ")
    parser.XmlDeclHandler = _check_declaration
    parser.StartDoctypeDeclHandler = _native_only
    parser.CommentHandler = _native_only
    parser.StartCdataSectionHandler = _native_only
    parser.ProcessingInstructionHandler = _native_only
    parser.StartNamespaceDeclHandler = _native_only
    agg: dict[tuple, list] = {}
    stack = []
    context = _EMPTY_CONTEXT
    with source.open("rb") as stream:
        for data in _byte_batches(stream):
            # Outside comments, CDATA, PI and entities, every literal '<'
            # begins markup. An extra literal '>' signals attribute or text
            # that the simple tag boundaries below cannot safely delimit.
            if not data.isascii() or b"&" in data or data.count(b"<") != data.count(b">"):
                raise _NeedsNativeXML
            parser.Parse(data, False)
            cursor = 0
            for offset, (tag, local) in _scope_tags(data):
                if data[offset + 1] == ord("/"):
                    previous = stack.pop()
                    if previous != context:
                        _add_bytes(agg, data, cursor, tag.end(), context)
                        cursor = tag.end()
                        context = previous
                elif data[tag.end() - 2] != ord("/"):
                    stack.append(context)
                    current = _named_context(context, local, _attribute_name(data, tag))
                    if current != context:
                        _add_bytes(agg, data, cursor, offset, context)
                        cursor = offset
                        context = current
            _add_bytes(agg, data, cursor, len(data), context)
            parameter_index.throttle_model()
        parser.Parse(b"", True)
    return agg


def _scan_source(path: Path) -> dict[tuple, list]:
    try:
        return _scan_ascii(path)
    except (_NeedsNativeXML, expat.ExpatError):
        return _scan_native(path)


@lru_cache(maxsize=32)
def _contexts_cached(path_text: str, size: int, stamp: int) -> tuple[dict, ...]:
    path = Path(path_text)
    agg = _scan_source(path) if size else {}
    if _still_current(path, size, stamp):
        return _records(agg)
    raise OSError("源文件在汇总部门时变化，请稍后重试。")


def contexts(source: Path) -> tuple[dict, ...]:
    """Return compact records for one source file, cached in this process."""
    path, size, stamp = _identity(source)
    return _contexts_cached(str(path), size, stamp)


def clear_caches() -> None:
    _contexts_cached.cache_clear()


def _encode(data: dict[str, dict]) -> dict:
    order = {name: index for index, name in enumerate(parameter_editor.PARAMETER_FIELDS)}
    return {
        node_id: {
            "supplysectors": list(value["supplysectors"]),
            "subsectors": list(value["subsectors"]),
            "fields": sorted(value["fields"], key=lambda name: order.get(name, 99)),
            "technologies": [list(item) for item in value["technologies"]],
            "rows": value["rows"],
        }
        for node_id, value in data.items()
    }


def _decode(data: dict) -> dict[str, dict]:
    result: dict[str, dict] = {}
    for node_id, value in data.items():
        try:
            result[node_id] = {
                "supplysectors": tuple(value["supplysectors"]),
                "subsectors": tuple(value["subsectors"]),
                "fields": frozenset(value["fields"]),
                "technologies": tuple(tuple(item) for item in value["technologies"]),
                "rows": int(value["rows"]),
            }
        except (KeyError, TypeError, ValueError):
            return {}
    return result


def metrics(
    source: Path,
    rules_version: str,
    load_contexts,
    build,
    *,
    expected_version: tuple[int, int] | None = None,
) -> dict[str, dict]:
    """Load or build the per-leaf summary for one source version.

    Cache hits never read the XML. ``load_contexts`` is called on cold reads
    that need a full scan. ``build`` maps compact contexts to per-leaf metrics.
    """
    for _attempt in range(2):
        path, size, stamp = _identity(source)
        if expected_version is not None and (size, stamp) != expected_version:
            # The caller's loader is keyed to its original stat snapshot.
            raise OSError("源文件在汇总部门时变化，请稍后重试。")
        dest = _cache_path(path, "metrics")
        meta = _meta(path, size, stamp)
        meta["rules"] = rules_version
        body = _read_payload(dest, METRICS_VERSION, meta)
        if body is not None:
            decoded = _decode(body)
            if decoded or not body:
                if _still_current(path, size, stamp):
                    return decoded
                continue
        with _path_lock(str(dest)):
            body = _read_payload(dest, METRICS_VERSION, meta)
            if body is not None:
                decoded = _decode(body)
                if (decoded or not body) and _still_current(path, size, stamp):
                    return decoded
            if not _still_current(path, size, stamp):
                continue
            with _build_guard():
                # Without a named context, no row can match a sector leaf.
                contexts = () if _proves_no_named_context(path, size) else load_contexts()
                data = build(contexts)
            if not _still_current(path, size, stamp):
                continue
            _write_payload(dest, METRICS_VERSION, meta, _encode(data))
            if not _still_current(path, size, stamp):
                continue
            _yield_to_model()
            return data
    raise OSError("源文件在汇总部门时持续变化，请稍后重试。")


def _still_current(path: Path, size: int, stamp: int) -> bool:
    try:
        current = path.stat()
    except OSError:
        return False
    return (current.st_size, current.st_mtime_ns) == (size, stamp)
