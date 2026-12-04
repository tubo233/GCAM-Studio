from __future__ import annotations

import json
import os
import re
import stat as stat_module
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lxml import etree

from ..config import PATHS
from . import csv_engine, model_modules

# Bump whenever catalog item fields or the incremental cache format change so
# an old cache cannot hide new fields.
CACHE_SCHEMA = 3

MODULE_LABELS = {
    "energy": "能源",
    "gcam-china": "中国省级",
    "gcam-usa": "美国模块（中国模型不使用）",
    "aglu": "农业与土地利用",
    "water": "水资源",
    "emissions": "排放",
    "socioeconomics": "社会经济",
    "common": "通用",
    "tests": "测试",
}

MODULE_ORDER = ["gcam-china", "energy", "aglu", "water", "emissions", "socioeconomics", "common", "gcam-usa", "tests"]

# In-process cache.  Keys are (gcam root, cache directory) so separate model
# roots (and separate test data dirs) can never share entries.
_MEMORY_CATALOG: dict[tuple[str, str], dict[str, Any]] = {}
_CACHE_LOCK = threading.RLock()

_SOURCE_SUFFIXES = (".csv", ".gz", ".xlsx")


def classify_xml(name: str, parent: str) -> str:
    n = name.lower()
    if parent == "policy":
        return "政策"
    if parent == "extra":
        return "额外组件"
    if "usa" in n:
        return "USA 专用"
    if re.search(r"ssp[1-5]", n):
        return "SSP 情景"
    if any(k in n for k in ("hector", "magicc", "climate")):
        return "气候"
    if any(k in n for k in ("ccs", "nuclear", "wind", "solar", "geo", "hydro", "cost")):
        return "技术成本/资源"
    if any(k in n for k in ("policy", "tax", "cap", "budget", "uct", "subsid")):
        return "政策"
    return "核心"


def _cache_key() -> tuple[str, str]:
    return (str(PATHS.root), str(PATHS.cache))


def _is_source_file(path: Path) -> bool:
    suffix = path.suffix.lower()
    if suffix not in _SOURCE_SUFFIXES:
        return False
    return suffix != ".gz" or path.name.lower().endswith(".csv.gz")


def _same_file_state(item: dict[str, Any], stat: os.stat_result) -> bool:
    return item.get("mtime_ns") == stat.st_mtime_ns and item.get("size") == stat.st_size


def _has_current_fields(item: dict[str, Any]) -> bool:
    """Reject a cached item that predates fields the API now promises."""
    required = ("module", "module_label", "module_id", "file_type", "size", "mtime", "mtime_ns")
    return all(key in item for key in required)


def _current_module_id(rel: str, suffix: str) -> str | None:
    """Classify with the mapping table currently shipped with the backend.

    Classification is not part of the file's stat signature: a cache written
    before the mapping table gained entries must be repaired without re-reading
    the CSV.
    """
    if suffix == ".xlsx":
        return None
    return model_modules.classify_source_file(rel)


def _source_item(path: Path, rel: str, suffix: str, stat: os.stat_result) -> dict[str, Any]:
    parts = rel.split("/")
    module = parts[0] if len(parts) > 1 else "common"
    item: dict[str, Any] = {
        "id": rel,
        "kind": "data",
        "path": rel,
        "module": module,
        "module_label": MODULE_LABELS.get(module, module),
        "module_id": _current_module_id(rel, suffix),
        "subdir": "/".join(parts[1:-1]),
        "name": path.name,
        "size": stat.st_size,
        "mtime": stat.st_mtime,
        "mtime_ns": stat.st_mtime_ns,
        "file_type": "xlsx" if suffix == ".xlsx" else "csv",
        "china_relevant": module != "gcam-usa",
    }
    if suffix == ".xlsx":
        item.update({"title": path.stem, "units": "", "columns": [], "rows": 0, "year_columns": [], "long_format": False})
    else:
        try:
            info = csv_engine.file_info(path)
            item.update(
                {
                    "title": info["title"] or path.stem,
                    "units": info["units"],
                    "description": info["description"],
                    "columns": info["columns"],
                    "column_types": info["column_types"],
                    "rows": info["rows"],
                    "year_columns": info["year_columns"],
                    "long_format": info["long_format"],
                    "key_columns": info["key_columns"],
                }
            )
        except Exception as exc:
            item.update({"title": path.stem, "units": "", "columns": [], "rows": 0, "error": str(exc)})
    return item


def _refresh_source_files(previous: list[dict[str, Any]] | None) -> tuple[list[dict[str, Any]], bool]:
    """Reuse unchanged file entries and re-read only changed/added files."""
    known = {item["path"]: item for item in (previous or []) if item.get("path")}
    extdata = PATHS.extdata
    if not extdata.is_dir():
        return [], bool(known)

    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    changed = False
    try:
        candidates = sorted(extdata.rglob("*"))
    except OSError:
        return [], bool(known)

    for path in candidates:
        try:
            stat = path.stat()
            if not stat_module.S_ISREG(stat.st_mode) or not _is_source_file(path):
                continue
            rel = path.relative_to(extdata).as_posix()
        except OSError:
            continue
        seen.add(rel)
        old = known.get(rel)
        if old is not None and _has_current_fields(old) and _same_file_state(old, stat):
            # Reuse the cached parse (rows/columns/metadata) but never a stale
            # module id: the mapping table ships with the code, not the data.
            module_id = _current_module_id(rel, path.suffix.lower())
            if old.get("module_id") != module_id:
                old = {**old, "module_id": module_id}
                changed = True
            items.append(old)
            continue
        items.append(_source_item(path, rel, path.suffix.lower(), stat))
        changed = True

    if seen != set(known):
        changed = True
    return items, changed


def scan_xml_dir(base: Path, kind: str, cached=()) -> list[dict[str, Any]]:
    known = {item["path"]: item for item in cached if item.get("path")}
    items = []
    for path in sorted(base.glob("*.xml")):
        stat = path.stat()
        old = known.get(path.name)
        if old and old.get("mtime_ns") == stat.st_mtime_ns and old.get("size") == stat.st_size:
            items.append(old)
            continue
        scenario = ""
        try:
            with path.open("rb") as stream:
                _, root = next(etree.iterparse(stream, events=("start",), huge_tree=True))
                if root.tag == "scenario":
                    scenario = root.get("name", "")
        except (OSError, etree.XMLSyntaxError, StopIteration):
            pass
        items.append({"id": f"{kind}:{path.name}", "kind": kind, "path": path.name, "name": path.stem,
                      "category": classify_xml(path.name, kind), "scenario_name": scenario,
                      "size": stat.st_size, "mtime": stat.st_mtime, "mtime_ns": stat.st_mtime_ns})
    return items


def _xml_signature(items: list[dict[str, Any]]) -> tuple:
    return tuple(
        (item.get("id"), item.get("kind"), item.get("path"), item.get("size"), item.get("mtime_ns"))
        for item in items
    )


def _refresh_xml(previous: list[dict[str, Any]] | None) -> tuple[list[dict[str, Any]], bool]:
    cached = list(previous or [])
    by_kind: dict[str, list[dict[str, Any]]] = {}
    for item in cached:
        by_kind.setdefault(str(item.get("kind") or ""), []).append(item)
    items: list[dict[str, Any]] = []
    for base, kind in ((PATHS.baseline_xml, "xml"), (PATHS.policy_dir, "policy"), (PATHS.extra_dir, "extra")):
        if base.is_dir():
            items.extend(scan_xml_dir(base, kind, by_kind.get(kind, ())))
    return items, _xml_signature(cached) != _xml_signature(items)


def _queries_stat() -> list[int] | None:
    try:
        stat = PATHS.main_queries.stat()
    except OSError:
        return None
    return [stat.st_mtime_ns, stat.st_size]


def _refresh_queries(catalog: dict[str, Any] | None) -> tuple[list[dict[str, Any]], bool, list[int] | None]:
    stat = _queries_stat()
    if (
        catalog is not None
        and stat is not None
        and catalog.get("queries_stat") == stat
        and isinstance(catalog.get("queries"), list)
    ):
        return catalog["queries"], False, stat
    if (
        catalog is not None
        and stat is None
        and catalog.get("queries_stat") is None
        and isinstance(catalog.get("queries"), list)
    ):
        return catalog["queries"], False, stat
    return scan_queries(), True, stat


def _assemble(
    files: list[dict[str, Any]],
    xmls: list[dict[str, Any]],
    queries: list[dict[str, Any]],
    queries_stat: list[int] | None,
) -> dict[str, Any]:
    modules = []
    for module in MODULE_ORDER:
        count = sum(1 for item in files if item["module"] == module)
        if count:
            modules.append({"id": module, "label": MODULE_LABELS.get(module, module), "file_count": count})
    return {
        "gcam_root": str(PATHS.root),
        "schema": CACHE_SCHEMA,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "files": files,
        "xml": xmls,
        "queries": queries,
        "queries_stat": queries_stat,
        "modules": modules,
        "stats": {
            "files": len(files),
            "xml": len(xmls),
            "queries": count_query_leaves(queries),
        },
    }


def scan_catalog(cached: dict[str, Any] | None = None) -> dict[str, Any]:
    """Scan the model inputs, reusing entries from ``cached`` when unchanged."""
    previous = cached or {}
    files, _ = _refresh_source_files(previous.get("files") if cached is not None else None)
    xmls, _ = _refresh_xml(previous.get("xml") if cached is not None else None)
    queries, _, queries_stat = _refresh_queries(cached if cached is not None else None)
    return _assemble(files, xmls, queries, queries_stat)


def _refresh_catalog(previous: dict[str, Any]) -> dict[str, Any] | None:
    files, files_changed = _refresh_source_files(previous.get("files"))
    xmls, xml_changed = _refresh_xml(previous.get("xml"))
    queries, queries_changed, queries_stat = _refresh_queries(previous)
    if not (files_changed or xml_changed or queries_changed):
        return None
    return _assemble(files, xmls, queries, queries_stat)


def _load_cached_catalog(cache: Path) -> dict[str, Any] | None:
    if not cache.is_file():
        return None
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("gcam_root") != str(PATHS.root) or data.get("schema") != CACHE_SCHEMA:
        return None
    if not isinstance(data.get("files"), list):
        return None
    return data


def _write_cached_catalog(cache: Path, data: dict[str, Any]) -> None:
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_name(f".{cache.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, cache)
    except OSError:
        pass
    finally:
        tmp.unlink(missing_ok=True)


def build_catalog(force: bool = False) -> dict[str, Any]:
    """Return the catalog, refreshing only files whose path/mtime/size changed.

    The directory tree is stat-ed on every call so additions, deletions and
    edits surface without ``force``; unchanged files are never re-parsed.
    """
    key = _cache_key()
    cache = PATHS.cache / "catalog.json"
    with _CACHE_LOCK:
        if not force:
            catalog = _MEMORY_CATALOG.get(key)
            if catalog is None:
                catalog = _load_cached_catalog(cache)
                if catalog is not None:
                    _MEMORY_CATALOG[key] = catalog
            if catalog is not None:
                refreshed = _refresh_catalog(catalog)
                if refreshed is None:
                    return catalog
                _MEMORY_CATALOG[key] = refreshed
                _write_cached_catalog(cache, refreshed)
                return refreshed
        data = scan_catalog()
        _MEMORY_CATALOG[key] = data
        _write_cached_catalog(cache, data)
        return data


def parse_query_groups(node: etree._Element, path: list[str], out: list[dict[str, Any]], counter: list[int]) -> None:
    for child in node:
        if not isinstance(child.tag, str):
            continue
        if child.tag == "queryGroup":
            name = child.get("name", "未命名")
            parse_query_groups(child, path + [name], out, counter)
        else:
            title = child.get("title") or child.get("name")
            if not title:
                continue
            counter[0] += 1
            out.append(
                {
                    "id": f"q{counter[0]:04d}",
                    "title": title,
                    "tag": etree.QName(child).localname,
                    "group": " / ".join(path),
                    "groups": path,
                }
            )


def scan_queries() -> list[dict[str, Any]]:
    p = PATHS.main_queries
    if not p.is_file():
        return []
    try:
        root = etree.parse(str(p)).getroot()
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    parse_query_groups(root, [], out, [0])
    return out


def count_query_leaves(queries: list[dict[str, Any]]) -> int:
    return len(queries)


def query_tree(queries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build a nested tree for the frontend."""
    root: list[dict[str, Any]] = []
    index: dict[tuple, dict[str, Any]] = {}

    def ensure(path: tuple) -> list[dict[str, Any]]:
        if not path:
            return root
        if path in index:
            return index[path]["children"]
        parent = ensure(path[:-1])
        node = {"key": "/".join(path), "title": path[-1], "children": []}
        parent.append(node)
        index[path] = node
        return node["children"]

    for q in queries:
        children = ensure(tuple(q["groups"]))
        children.append({"key": q["id"], "title": q["title"], "leaf": True, "tag": q["tag"], "group": q["group"]})
    return root
