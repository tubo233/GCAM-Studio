"""Static lineage from a generated XML file back to gcamdata source tables.

The gcamdata build system describes its chunks in R source files.  We only
read those files as text: XML outputs are discovered from ``DECLARE_OUTPUTS``
(and ``create_xml`` calls), inputs from ``DECLARE_INPUTS`` and the producing
chunk of each intermediate table is found by indexing declared outputs.  No R
code supplied by a user is ever executed.

Results are cached on disk under the Studio data directory.  A cached result
records the model root plus the path/mtime_ns/size of every R source and
extdata file it used, so editing any relevant file or switching models forces
a rebuild.  Index and result files are written with a temporary file followed
by an atomic replace.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any

from ..config import PATHS

CACHE_VERSION = 2
INDEX_VERSION = 2
CACHE_DIRNAME = "lineage"

_FUNCTION = re.compile(r"(?m)^([A-Za-z][A-Za-z0-9_.]*)\s*<-\s*function\s*\(")
_FILE_ARG = re.compile(r"\bFILE\s*=\s*([\"'])(.*?)\1")
_QUOTED = re.compile(r"\"([^\"]*)\"|'([^']*)'")
_TABLE_NAME = re.compile(r"^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_.\-]+)+$")
_XML_NAME = re.compile(r"^[A-Za-z0-9_.\-]+\.xml$", re.IGNORECASE)

_INDEX_MEMO: dict[tuple[str, str], dict[str, Any]] = {}
_MEMO_LOCK = threading.Lock()
_WRITE_LOCK = threading.Lock()


def _cache_dir() -> Path:
    return PATHS.cache / CACHE_DIRNAME


def _norm_path(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _strip_r_comments(text: str) -> str:
    """Remove ``#`` comments while keeping quoted strings intact."""
    out: list[str] = []
    quote = ""
    escaped = False
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            out.append(char)
            index += 1
            continue
        if char == "#":
            while index < len(text) and text[index] != "\n":
                index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _quoted_values(text: str) -> list[str]:
    values: list[str] = []
    for match in _QUOTED.finditer(text):
        value = match.group(1) if match.group(1) is not None else match.group(2)
        if value is not None:
            values.append(value)
    return values


def _section(text: str, start_marker: str, end_markers: tuple[str, ...]) -> str:
    start = text.find(start_marker)
    if start < 0:
        return ""
    end = len(text)
    for marker in end_markers:
        pos = text.find(marker, start + len(start_marker))
        if 0 <= pos < end:
            end = pos
    return text[start:end]


def _looks_like_table(value: str) -> bool:
    if not value or "/" in value or "\\" in value:
        return False
    if value.casefold().endswith((".xml", ".csv", ".rds", ".rda")):
        return False
    return bool(_TABLE_NAME.match(value))


def _parse_chunk(block: str, source_file: str) -> dict[str, Any] | None:
    cleaned = _strip_r_comments(block)
    inputs_text = _section(cleaned, "driver.DECLARE_INPUTS", ("driver.DECLARE_OUTPUTS", "driver.MAKE"))
    outputs_text = _section(cleaned, "driver.DECLARE_OUTPUTS", ("driver.MAKE",))

    files: list[str] = []
    tables: list[str] = []
    if inputs_text:
        for match in _FILE_ARG.finditer(inputs_text):
            value = (match.group(2) or "").strip()
            if value:
                files.append(value)
        for value in _quoted_values(inputs_text):
            if _looks_like_table(value):
                tables.append(value)

    xml_outputs: list[str] = []
    table_outputs: list[str] = []
    if outputs_text:
        for value in _quoted_values(outputs_text):
            if value.casefold().endswith(".xml"):
                xml_outputs.append(value)
            elif _looks_like_table(value):
                table_outputs.append(value)
    for match in re.finditer(r"create_xml\s*\(\s*[\"']([^\"']+\.xml)[\"']", cleaned, re.IGNORECASE):
        xml_outputs.append(match.group(1))

    if not files and not tables and not xml_outputs and not table_outputs:
        return None
    return {
        "file": source_file,
        "files": list(dict.fromkeys(files)),
        "tables": list(dict.fromkeys(tables)),
        "xml_outputs": list(dict.fromkeys(xml_outputs)),
        "table_outputs": list(dict.fromkeys(table_outputs)),
    }


def _r_sources() -> list[tuple[Path, os.stat_result]]:
    base = PATHS.gcamdata / "R"
    try:
        if not base.is_dir():
            return []
    except OSError:
        return []
    sources: list[tuple[Path, os.stat_result]] = []
    for path in sorted(base.rglob("*")):
        try:
            if not path.is_file() or path.suffix.casefold() != ".r":
                continue
            sources.append((path, path.stat()))
        except OSError:
            continue
    return sources


def _signature(sources: list[tuple[Path, os.stat_result]]) -> list[dict[str, Any]]:
    return [
        {"path": _norm_path(path), "mtime_ns": stat.st_mtime_ns, "size": stat.st_size}
        for path, stat in sources
    ]


def _signature_hash(signature: list[dict[str, Any]]) -> str:
    payload = json.dumps(signature, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _build_index(sources: list[tuple[Path, os.stat_result]], signature: list[dict[str, Any]]) -> dict[str, Any]:
    chunks: dict[str, dict[str, Any]] = {}
    for path, _stat in sources:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        matches = list(_FUNCTION.finditer(text))
        for index, match in enumerate(matches):
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            parsed = _parse_chunk(text[match.start():end], _norm_path(path))
            if parsed is not None:
                chunks[match.group(1)] = parsed

    table_index: dict[str, list[str]] = {}
    xml_index: dict[str, list[str]] = {}
    for name, chunk in chunks.items():
        for table in chunk["table_outputs"]:
            table_index.setdefault(table, []).append(name)
        for xml in chunk["xml_outputs"]:
            xml_index.setdefault(xml.casefold(), []).append(name)
    return {
        "version": INDEX_VERSION,
        "model_root": _norm_path(PATHS.root),
        "signature": signature,
        "chunks": chunks,
        "table_index": table_index,
        "xml_index": xml_index,
    }


def _load_index() -> dict[str, Any]:
    sources = _r_sources()
    signature = _signature(sources)
    signature_hash = _signature_hash(signature)
    root = _norm_path(PATHS.root)
    key = (root, signature_hash)
    with _MEMO_LOCK:
        memo = _INDEX_MEMO.get(key)
    if memo is not None:
        return memo

    path = _cache_dir() / "_index.json"
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stored = None
    if _index_is_valid(stored, root, signature):
        with _MEMO_LOCK:
            _INDEX_MEMO[key] = stored
        return stored

    index = _build_index(sources, signature)
    try:
        with _WRITE_LOCK:
            _atomic_write(path, json.dumps(index, ensure_ascii=False))
    except OSError:
        pass
    with _MEMO_LOCK:
        _INDEX_MEMO[key] = index
        while len(_INDEX_MEMO) > 4:
            _INDEX_MEMO.pop(next(iter(_INDEX_MEMO)))
    return index


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _index_is_valid(index: Any, root: str, signature: list[dict[str, Any]]) -> bool:
    """Reject a cache file that is valid JSON but not a usable index."""
    if not isinstance(index, dict):
        return False
    if index.get("version") != INDEX_VERSION or index.get("model_root") != root:
        return False
    if index.get("signature") != signature:
        return False
    chunks = index.get("chunks")
    table_index = index.get("table_index")
    xml_index = index.get("xml_index")
    if not isinstance(chunks, dict) or not isinstance(table_index, dict) or not isinstance(xml_index, dict):
        return False
    for name, chunk in chunks.items():
        if not isinstance(name, str) or not isinstance(chunk, dict):
            return False
        if not isinstance(chunk.get("file"), str):
            return False
        if not all(_string_list(chunk.get(key)) for key in ("files", "tables", "xml_outputs", "table_outputs")):
            return False
    for mapping in (table_index, xml_index):
        for key, names in mapping.items():
            if not isinstance(key, str) or not _string_list(names):
                return False
    return True


def _result_is_valid(result: Any) -> bool:
    if not isinstance(result, dict) or not isinstance(result.get("xml"), str):
        return False
    available = result.get("available")
    if available is True:
        if not isinstance(result.get("chunk"), str) or not result["chunk"]:
            return False
        inputs = result.get("inputs")
        if not isinstance(inputs, list):
            return False
        return all(
            isinstance(item, dict)
            and isinstance(item.get("path"), str)
            and isinstance(item.get("in_catalog"), bool)
            for item in inputs
        )
    if available is False:
        reason = result.get("reason")
        return isinstance(reason, str) and bool(reason.strip())
    return False


def _normalise_file_ref(value: str) -> str:
    text = (value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _catalog_supports(path: Path) -> bool:
    """Whether the catalog exposes this file.

    ``catalog.scan_catalog`` indexes CSV/CSV.GZ/XLSX files anywhere under
    extdata, and XML files in the model's xml, policy and extra directories.
    Anything else is readable by lineage but not in the catalog.
    """
    try:
        resolved = path.resolve()
    except OSError:
        return False
    name = resolved.name.casefold()
    suffix = resolved.suffix.casefold()
    if suffix == ".xml":
        try:
            return any(resolved.parent == base.resolve()
                       for base in (PATHS.baseline_xml, PATHS.policy_dir, PATHS.extra_dir))
        except OSError:
            return False
    if suffix == ".csv" or suffix == ".xlsx" or name.endswith(".csv.gz"):
        try:
            return resolved.is_relative_to(PATHS.extdata.resolve())
        except OSError:
            return False
    return False


def _resolve_file(value: str) -> tuple[Path | None, bool, str, list[str]]:
    """Return ``(path, in_catalog, logical_path, missing_candidates)``.

    The candidate list is recorded in the cache entry when a FILE declaration
    cannot be resolved, so creating that file later invalidates the entry.
    """
    rel = _normalise_file_ref(value)
    if not rel:
        return None, False, rel, []
    if rel.casefold().startswith("inst/extdata/"):
        rel = rel[len("inst/extdata/"):]
    candidates = [rel]
    suffix = Path(rel).suffix.casefold()
    if suffix not in (".csv", ".xml", ".rds", ".rda", ".txt", ".emk"):
        candidates.extend([f"{rel}.csv", f"{rel}.xml", f"{rel}.rds"])
    extdata = PATHS.extdata
    for candidate in candidates:
        try:
            path = (extdata / candidate).resolve()
            if path.is_file():
                return path, _catalog_supports(path), path.relative_to(extdata.resolve()).as_posix(), []
        except (OSError, ValueError):
            continue
    for base in (PATHS.gcamdata, PATHS.root):
        for candidate in candidates:
            try:
                path = (base / candidate).resolve()
                if path.is_file():
                    return path, _catalog_supports(path), path.relative_to(base.resolve()).as_posix(), []
            except (OSError, ValueError):
                continue
    missing: list[str] = []
    for base in (extdata, PATHS.gcamdata, PATHS.root):
        for candidate in candidates:
            try:
                missing.append(_norm_path((base / candidate).resolve()))
            except (OSError, ValueError):
                continue
    return None, False, rel, list(dict.fromkeys(missing))


def _source_stat(path: str) -> dict[str, Any] | None:
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    return {"path": path, "mtime_ns": stat.st_mtime_ns, "size": stat.st_size}


def _unavailable(xml: str, reason: str, chunk: str | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"xml": xml, "available": False, "reason": reason}
    if chunk:
        result["chunk"] = chunk
    return result


def _analyse(index: dict[str, Any], xml_name: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    producers = sorted(set(index.get("xml_index", {}).get(xml_name.casefold(), [])))
    if not producers:
        return _unavailable(xml_name, "未找到生成该 XML 的 gcamdata 源码 chunk。"), [], []
    if len(producers) > 1:
        return _unavailable(xml_name, "多个 gcamdata chunk 声明生成该 XML，无法确定唯一来源。"), [], []

    chunk_name = producers[0]
    chunks = index.get("chunks", {})
    table_index = index.get("table_index", {})

    visited_chunks: set[str] = set()
    visited_tables: set[str] = set()
    inputs: list[dict[str, Any]] = []
    seen_inputs: set[str] = set()
    missing_files: list[str] = []
    missing_tables: list[str] = []
    missing_paths: list[str] = []
    sources: dict[str, dict[str, Any]] = {}

    stack = [chunk_name]
    while stack:
        current = stack.pop(0)
        if current in visited_chunks:
            continue
        visited_chunks.add(current)
        chunk = chunks.get(current)
        if chunk is None:
            missing_tables.append(current)
            continue
        stat = _source_stat(chunk["file"])
        if stat is not None:
            sources[stat["path"]] = stat

        for value in chunk.get("files", []):
            path, in_catalog, logical, candidates = _resolve_file(value)
            if path is None:
                missing_files.append(value)
                missing_paths.extend(candidates)
                continue
            real = _norm_path(path)
            file_stat = _source_stat(real)
            if file_stat is not None:
                sources[real] = file_stat
            if real in seen_inputs:
                continue
            seen_inputs.add(real)
            inputs.append({"path": logical, "in_catalog": in_catalog})

        for table in chunk.get("tables", []):
            if table in visited_tables:
                continue
            visited_tables.add(table)
            producers_for_table = sorted(set(table_index.get(table, [])))
            if len(producers_for_table) == 1:
                stack.append(producers_for_table[0])
            elif len(producers_for_table) > 1:
                missing_tables.append(table)
            else:
                missing_tables.append(table)

    tracked_missing = list(dict.fromkeys(missing_paths))
    if not inputs:
        parts = [f"已找到 chunk {chunk_name}，但没有解析到实际 extdata 源数据。"]
        if missing_tables:
            parts.append("缺失中间数据映射：" + "、".join(missing_tables[:4]))
        if missing_files:
            parts.append("缺失源文件：" + "、".join(missing_files[:4]))
        unavailable = _unavailable(xml_name, " ".join(parts), chunk_name)
        return unavailable, list(sources.values()), tracked_missing

    result = {"xml": xml_name, "chunk": chunk_name, "inputs": inputs, "available": True}
    return result, list(sources.values()), tracked_missing


def _entry_path(root: str, xml_name: str) -> Path:
    digest = hashlib.sha256(f"{root}|{xml_name.casefold()}".encode("utf-8")).hexdigest()[:32]
    return _cache_dir() / f"{digest}.json"


def _entry_is_valid(entry: dict[str, Any], root: str, signature_hash: str) -> bool:
    if entry.get("version") != CACHE_VERSION:
        return False
    if entry.get("model_root") != root or entry.get("index_signature") != signature_hash:
        return False
    sources = entry.get("sources")
    if not isinstance(sources, list):
        return False
    for source in sources:
        if not isinstance(source, dict) or not isinstance(source.get("path"), str):
            return False
        try:
            path = Path(source["path"])
            stat = path.stat()
        except (KeyError, OSError, TypeError):
            return False
        if stat.st_mtime_ns != source.get("mtime_ns") or stat.st_size != source.get("size"):
            return False
    missing = entry.get("missing")
    if not isinstance(missing, list):
        return False
    for item in missing:
        if not isinstance(item, str):
            return False
        try:
            if Path(item).is_file():
                # A declared FILE that was absent is now available: rebuild.
                return False
        except OSError:
            continue
    return _result_is_valid(entry.get("result"))


def _read_entry(path: Path, root: str, signature_hash: str) -> dict[str, Any] | None:
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(entry, dict) or not _entry_is_valid(entry, root, signature_hash):
        return None
    return entry["result"]


def _write_entry(path: Path, root: str, signature_hash: str, xml_name: str,
                 result: dict[str, Any], sources: list[dict[str, Any]],
                 missing: list[str]) -> None:
    entry = {
        "version": CACHE_VERSION,
        "model_root": root,
        "index_signature": signature_hash,
        "xml": xml_name,
        "sources": sources,
        "missing": missing,
        "result": result,
    }
    try:
        with _WRITE_LOCK:
            _atomic_write(path, json.dumps(entry, ensure_ascii=False, sort_keys=True))
    except OSError:
        pass


def lineage_for_xml(xml: str) -> dict[str, Any]:
    """Return the best-effort lineage for one generated XML file."""
    raw = (xml or "").strip().replace("\\", "/")
    name = raw.rsplit("/", 1)[-1]
    if not name or not _XML_NAME.match(name):
        return {"xml": name or raw, "available": False, "reason": "xml 参数必须是 XML 文件名。"}

    if not (PATHS.gcamdata / "R").is_dir():
        return _unavailable(name, "未找到 gcamdata R 源码目录（input/gcamdata/R）。")

    root = _norm_path(PATHS.root)
    try:
        index = _load_index()
        signature_hash = _signature_hash(index.get("signature") or [])
        path = _entry_path(root, name)
        cached = _read_entry(path, root, signature_hash)
        if cached is not None:
            return cached

        result, sources, missing = _analyse(index, name)
    except Exception:
        logging.getLogger(__name__).exception("Could not build gcamdata lineage for %s", name)
        return _unavailable(name, "解析 gcamdata 源数据关联时发生内部错误，暂时无法给出结果。")
    _write_entry(path, root, signature_hash, name, result, sources, missing)
    return result
