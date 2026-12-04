"""Parameter identities and per-cell edits shared by the editor and the GCAM runner."""

from __future__ import annotations

from collections import OrderedDict
from contextlib import ExitStack, closing
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import pickle
import sqlite3
from tempfile import TemporaryFile
from threading import RLock

from lxml import etree

from ..config import PATHS
from . import profiles, r_build, scenario_config

EDIT_LOCK = RLock()
# The ten editable techno-economic fields required by the 0.3 parameter view.
PARAMETER_FIELDS = (
    "capital-overnight",
    "OM-fixed",
    "OM-var",
    "input-cost",
    "efficiency",
    "coefficient",
    "share-weight",
    "lifetime",
    "income-elasticity",
    "price-elasticity",
)
LABELS = {
    "totalPop": "人口",
    "GDP": "GDP",
    "constraint": "排放或数量上限",
    "fixedTax": "固定碳价",
    "target-value": "全球目标值",
    "target-type": "目标类型",
    "tax-name": "目标碳市场",
    "capital-overnight": "隔夜投资成本",
    "OM-fixed": "固定运维成本",
    "OM-var": "可变运维成本",
    "input-cost": "投入成本",
    "efficiency": "技术效率",
    "coefficient": "投入系数",
    "share-weight": "份额权重",
    "lifetime": "寿命",
    "income-elasticity": "收入弹性",
    "price-elasticity": "价格弹性",
    "share-of-sector-output": "部门产出占比",
}
EDIT_FORMAT_VERSION = "byte-edit-v1"
# Full, ordered classification context, shared by row indexing and summaries.
SECTOR_CONTEXT_KEYS = (
    "supplysector", "subsector", "technology", "resource", "subresource", "sector",
)


def read_tree(path):
    return etree.parse(
        str(path),
        etree.XMLParser(no_network=True, resolve_entities=False, huge_tree=True),
    )


def file_key(text):
    path = (PATHS.exe_dir / text.strip()).resolve()
    return (
        path.relative_to(PATHS.root.resolve()).as_posix()
        if path.is_relative_to(PATHS.root.resolve())
        else str(path)
    )


def config_values(root):
    return {
        f"{group}/{node.get('name')}": (node.text or "").strip()
        for group in ("Strings", "Bools", "Ints", "Doubles", "Files")
        for node in root.findall(group + "/Value")
    }


def edit_file(pid):
    return profiles.overlay_root(pid) / "parameters.json"


def edits(pid):
    path = edit_file(pid)
    return json.loads(path.read_text("utf-8")) if path.is_file() else {}


@lru_cache(maxsize=8192)
def _digest(path, size, stamp, inode):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def digest(path):
    stat = path.stat()
    return _digest(path, stat.st_size, stat.st_mtime_ns, stat.st_ino)


def _landmark(node):
    return node.tag, tuple(
        sorted((k, v) for k, v in node.attrib.items() if k not in ("unit", "units"))
    )


def _row_context(node, landmark, parent, ordinal, inherited, include_path=False):
    tag, attrs = landmark
    token = json.dumps(
        [parent, tag, attrs, ordinal], ensure_ascii=False, separators=(",", ":")
    )
    key = hashlib.blake2b(token.encode(), digest_size=16).hexdigest()
    context = inherited.copy()
    if include_path:
        # Year-independent structural path for series grouping only.
        normal = tuple(
            sorted(
                (k, v)
                for k, v in node.attrib.items()
                if k not in ("unit", "units", "year")
            )
        )
        context["_path"] = inherited.get("_path", ()) + ((tag, normal, ordinal),)
    name = node.get("name")
    if name:
        local = _local_name(tag)
        lowered = local.casefold()
        if lowered == "region":
            context["region"] = name
        for field in _structural_context_keys(tag):
            context[field] = name
        if "policy" in lowered:
            context["policy"] = name
        if lowered.startswith("input-") or lowered.endswith("-input"):
            context["input"] = name
    if node.get("year"):
        context["year"] = node.get("year")
    unit = (
        node.get("unit")
        or node.get("units")
        or {"totalPop": "千人", "share-of-sector-output": "比例"}.get(tag)
    )
    if unit:
        context["unit"] = unit
    return key, context


def _local_name(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else tag


@lru_cache(maxsize=4096)
def _structural_context_keys(tag: str) -> tuple[str, ...]:
    """Structural dimensions shared by parameter rows and sector summaries."""
    lowered = _local_name(tag).casefold()
    keys = []
    if "sector" in lowered:
        keys.append("sector")
        if "supplysector" in lowered or lowered.endswith("pass-through-sector"):
            keys.append("supplysector")
        elif "subsector" in lowered:
            keys.append("subsector")
    if "technology" in lowered:
        keys.append("technology")
    # GCAM's renewable subresource tag spells out the sub- prefix.
    if "subresource" in lowered or lowered == "sub-renewable-resource":
        keys.append("subresource")
    elif "resource" in lowered:
        keys.append("resource")
    return tuple(keys)


def _is_input_container(tag):
    local = _local_name(tag).casefold()
    return local == "input" or local.endswith("-input")


_TREE_MAX_BYTES = 8_000_000
_CHILD_LANDMARK_LIMIT = 4096
_PENDING_INPUT_ROWS = 128


class _SiblingOrdinals:
    """Keep exact row IDs even for a flat file with many distinct siblings."""

    def __init__(self):
        self.spill = None

    def next(self, parent, landmark):
        counts = parent["children"]
        ordinal = counts.get(landmark)
        if ordinal is not None or len(counts) < _CHILD_LANDMARK_LIMIT:
            ordinal = ordinal or 0
            counts[landmark] = ordinal + 1
            return ordinal
        if self.spill is None:
            self.spill = sqlite3.connect("")  # A private, temporary on-disk database.
            self.spill.execute("PRAGMA temp_store=FILE")
            self.spill.execute("PRAGMA cache_size=-1024")
            self.spill.execute("PRAGMA journal_mode=OFF")
            self.spill.execute(
                "CREATE TABLE siblings (parent TEXT, landmark TEXT, n INTEGER, "
                "PRIMARY KEY (parent, landmark)) WITHOUT ROWID"
            )
        parent["spilled"] = True
        key = (parent["key"], json.dumps(landmark, ensure_ascii=False))
        (count,) = self.spill.execute(
            "INSERT INTO siblings VALUES (?, ?, 1) "
            "ON CONFLICT (parent, landmark) DO UPDATE SET n=n+1 RETURNING n", key
        ).fetchone()
        return count - 1

    def finish(self, entry):
        if entry.get("spilled"):
            self.spill.execute("DELETE FROM siblings WHERE parent=?", (entry["key"],))

    def close(self):
        if self.spill is not None:
            self.spill.close()


class _PendingRows:
    """Rows waiting for a later market name, in document order."""

    def __init__(self):
        self.head = []
        self.tail = None

    def append(self, record):
        if len(self.head) < _PENDING_INPUT_ROWS:
            self.head.append(record)
        else:
            if self.tail is None:
                self.tail = TemporaryFile(mode="w+b")
            pickle.dump(record, self.tail, protocol=pickle.HIGHEST_PROTOCOL)

    def __iter__(self):
        yield from self.head
        if self.tail is not None:
            self.tail.seek(0)
            while True:
                try:
                    yield pickle.load(self.tail)
                except EOFError:
                    break

    def close(self):
        if self.tail is not None:
            self.tail.close()


def _route_input_row(inputs, key, row):
    if inputs and (
        "market" not in row or any(entry["pending"] is not None for entry in inputs)
    ):
        entry = inputs[-1]
        if entry["pending"] is None:
            entry["pending"] = _PendingRows()
        entry["pending"].append((key, row))
    else:
        yield key, None, row


def _flush_pending(entry, parents, market):
    pending = entry["pending"]
    if pending is None:
        return
    entry["pending"] = None
    with closing(pending):
        for key, row in pending:
            if market:
                row.setdefault("market", market)
            yield from _route_input_row(parents, key, row)


def _walk(events, wanted, release, include_path=False, *, row_ids=None, market=True):
    inputs = []
    with closing(_SiblingOrdinals()) as ordinals:
        try:
            yield from _walk_events(
                events, wanted, release, include_path, row_ids, market, inputs, ordinals
            )
        finally:
            for entry in inputs:
                if entry["pending"] is not None:
                    entry["pending"].close()


def _walk_events(events, wanted, release, include_path, row_ids, market, inputs, ordinals):
    stack = []
    for event, node in events:
        if not isinstance(node.tag, str):
            continue
        local = _local_name(node.tag)
        if event == "start":
            parent = stack[-1] if stack else None
            landmark = _landmark(node)
            ordinal = ordinals.next(parent, landmark) if parent else 0
            key, context = _row_context(
                node,
                landmark,
                parent["key"] if parent else "",
                ordinal,
                parent["context"] if parent else {},
                include_path,
            )
            if market and "policy" in local and node.findtext("market"):
                context["market"] = node.findtext("market").strip()
            entry = {
                "key": key,
                "context": context,
                "children": {},
                "pending": None,
                "input": market and _is_input_container(node.tag),
            }
            stack.append(entry)
            if entry["input"]:
                inputs.append(entry)
            continue
        entry = stack.pop()
        if entry["input"]:
            inputs.pop()
        value = (node.text or "").strip()
        if market and local in ("market", "market-name") and stack:
            stack[-1]["context"]["market"] = value
            if inputs and value:
                # Resolve earlier rows as soon as their first later market is known.
                yield from _flush_pending(inputs[-1], inputs[:-1], value)
        if (
            not entry["children"]
            and not entry.get("spilled")
            and value
            and (not wanted or node.tag in wanted)
            and (row_ids is None or entry["key"] in row_ids)
        ):
            row = dict(
                entry["context"],
                field=node.tag,
                label=LABELS.get(node.tag, node.tag),
                value=value,
            )
            if inputs:
                yield from _route_input_row(inputs, entry["key"], row)
            else:
                yield entry["key"], node, row
        if entry["input"]:
            yield from _flush_pending(entry, inputs, entry["context"].get("market"))
        ordinals.finish(entry)
        if release:
            node.clear()
            parent_node = node.getparent()
            if parent_node is not None:
                while node.getprevious() is not None:
                    del parent_node[0]


def rows(root, wanted=None, include_path=False):
    return _walk(
        etree.iterwalk(root, events=("start", "end")), wanted, False, include_path
    )


def file_rows(path, wanted=None, include_path=False, *, row_ids=None, market=True):
    """Yield rows in XML order. ID/value consumers can skip market lookahead."""
    path = Path(path)
    release = path.stat().st_size > _TREE_MAX_BYTES
    with ExitStack() as resources:
        if release:
            stream = resources.enter_context(path.open("rb"))
            events = etree.iterparse(
                stream,
                events=("start", "end"),
                no_network=True,
                resolve_entities=False,
                huge_tree=True,
            )
        else:
            # Small policy files may declare their market after the value records.
            events = etree.iterwalk(read_tree(path).getroot(), events=("start", "end"))
        parsed = resources.enter_context(closing(_walk(
            events, wanted, release, include_path, row_ids=row_ids, market=market
        )))
        for key, _, row in parsed:
            # File consumers get plain data and cannot hold the parse tree alive.
            yield key, None, row


# Pages and individual series share one budget. Cached objects contain only
# original values and metadata, so edits can be applied at request time.
_ROW_CACHE_LOCK = RLock()
_ROW_CACHE = OrderedDict()
_ROW_CACHE_ENTRIES = 128
_ROW_CACHE_ENTRY_ROWS = 4096
_ROW_CACHE_TOTAL_ROWS = 16_384
_ROW_CACHE_TOTAL = 0


def clear_row_cache(kind=None):
    global _ROW_CACHE_TOTAL
    with _ROW_CACHE_LOCK:
        if kind is None:
            _ROW_CACHE.clear()
            _ROW_CACHE_TOTAL = 0
        else:
            for key in list(_ROW_CACHE):
                if key[3] == kind:
                    weight, _ = _ROW_CACHE.pop(key)
                    _ROW_CACHE_TOTAL -= weight


def _file_version(path):
    path = Path(path).resolve()
    stat = path.stat()
    return path, stat.st_size, stat.st_mtime_ns


def _version_matches(version):
    try:
        return _file_version(version[0]) == version
    except FileNotFoundError:
        return False


def _cached_rows(key):
    with _ROW_CACHE_LOCK:
        cached = _ROW_CACHE.get(key)
        if cached is not None:
            _ROW_CACHE.move_to_end(key)
            return cached[1]


def _cache_rows(key, result, count):
    global _ROW_CACHE_TOTAL
    weight = max(1, count)
    if weight > min(_ROW_CACHE_ENTRY_ROWS, _ROW_CACHE_TOTAL_ROWS):
        return
    with _ROW_CACHE_LOCK:
        previous = _ROW_CACHE.pop(key, None)
        if previous is not None:
            _ROW_CACHE_TOTAL -= previous[0]
        _ROW_CACHE[key] = (weight, result)
        _ROW_CACHE_TOTAL += weight
        while (
            len(_ROW_CACHE) > _ROW_CACHE_ENTRIES
            or _ROW_CACHE_TOTAL > _ROW_CACHE_TOTAL_ROWS
        ):
            _, (evicted, _) = _ROW_CACHE.popitem(last=False)
            _ROW_CACHE_TOTAL -= evicted


def apply_edits(source, changes, dest):
    if not changes:
        return 0
    from . import parameter_xml_edit

    return parameter_xml_edit.apply_edits(
        source, changes, dest, rows=lambda path: file_rows(path, market=False)
    )


def effective_file(pid, key, source, overrides, directory=None, warnings=None, warning_context=None):
    changes = overrides.get(key)
    if not changes or not source.is_file():
        return source
    identity = [key, digest(source), changes, EDIT_FORMAT_VERSION]
    checksum = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    dest = (
        (directory or profiles.profile_dir(pid) / "parameter-cache")
        / checksum
        / ("policy" if key.lower().startswith("input/policy/") else "xml")
        / source.name
    )
    marker = dest.parent / (dest.name + ".unmatched")
    if not dest.is_file() or not marker.is_file():
        missing = apply_edits(source, changes, dest)
        scenario_config.write_config(marker, str(missing).encode("ascii"))
    if warnings is not None or warning_context is not None:
        missing = int(marker.read_text("ascii"))
        if missing:
            message = (
                f"{source.name} 有 {missing} 项指定值已找不到对应参数。本次使用其余可匹配的指定值，可在统一参数表中清除此文件指定值。"
            )
            if warnings is not None:
                warnings.append(message)
            if warning_context is not None:
                warning_context.append({"message": message, "source": key})
    return dest


def sources(pid, *, build_dir=None, materialize=True, include_auxiliary=False):
    from .gcam_run import _resolve_component

    tree = scenario_config.parse_config(
        (profiles.profile_dir(pid) / "config.xml").read_bytes()
    )
    build = r_build.latest_build(pid) if build_dir is None else None
    xml_dir = build_dir or (Path(build["xml_dir"]) if build else PATHS.baseline_xml)
    selected = tree.findall("ScenarioComponents/Value")
    if scenario_config.summary(tree)["find_path"]:
        selected += tree.findall("Files/Value[@name='policy-target-file']")
    if include_auxiliary:
        selected += [
            n
            for n in tree.findall("Files/Value")
            if n.get("name") in ("xmlInputFileName", "GHGInputFileName")
        ]
    overrides = edits(pid) if materialize else {}
    result = {}
    for node in selected:
        text = (node.text or "").strip()
        if text:
            key = file_key(text)
            path = Path(_resolve_component(text, xml_dir, pid))
            result[key] = effective_file(pid, key, path, overrides)
    return result


def source_for(pid, source, materialize=False):
    path = sources(pid, materialize=materialize).get(source)
    if not path or not path.is_file():
        raise ValueError("该文件未启用或不存在，请重新选择来源。")
    return path


def search_rows(
    pid,
    source=None,
    query="",
    fields="",
    offset=0,
    limit=60,
    region=None,
    supplysector=None,
    subsector=None,
    technology=None,
    node=None,
):
    words = query.replace("四川", "SC").replace("重庆", "CQ").casefold().split()
    wanted = set(fields.split(",")) if fields else None
    filters = [
        (name, value)
        for name, value in (
            ("region", region),
            ("supplysector", supplysector),
            ("subsector", subsector),
            ("technology", technology),
        )
        if value not in (None, "")
    ]
    if node is not None:
        return _search_node_rows(pid, source, node, words, wanted, filters, offset, limit)

    path = source_for(pid, source)
    overrides = edits(pid).get(source, {})
    # With keywords, overlays can affect whether a row matches at all.
    # Scan that combination live rather than retaining overlay state in a cache.
    cache_key = None
    if not (words and overrides):
        cache_key = (
            *_file_version(path),
            "page",
            source if words else None,
            tuple(words),
            frozenset(wanted or ()),
            tuple(filters),
            offset,
            limit,
        )
        path = cache_key[0]
    page = _cached_rows(cache_key) if cache_key is not None else None
    if page is None:
        from . import parameter_index

        found, total, more = parameter_index.query_page(
            path,
            source_key=source,
            words=words,
            fields=wanted,
            filters=filters,
            offset=offset,
            limit=limit,
            overrides=overrides,
        )
        page = (tuple(found), more, total)
        if cache_key is not None and _version_matches(cache_key[:3]):
            _cache_rows(cache_key, page, len(found))
    found, more, total = page
    return {
        "rows": [_display_row(key, row, overrides) for key, row in found],
        "more": more,
        "total": total,
        "source": source,
        "overrides": len(overrides),
    }


def _search_node_rows(pid, source, node, words, fields, filters, offset, limit):
    from . import parameter_node_index, sector_tree

    if node not in sector_tree.LEAF_IDS:
        raise sector_tree.InvalidNode()
    if source is None:
        paths = {
            key: path for key, path in sources(pid, materialize=False).items()
            if path.is_file()
        }
    else:
        paths = {source: source_for(pid, source)}
    overrides = edits(pid)
    found, total = parameter_node_index.query_page(
        paths, node, words=words, fields=fields, filters=filters,
        offset=offset, limit=limit, overrides=overrides, skip_invalid=source is None,
    )
    return {
        "rows": [
            dict(_display_row(key, row, overrides.get(name, {})), source=name)
            for name, key, row in found
        ],
        "more": offset + len(found) < total,
        "total": total,
        "source": source,
        "overrides": sum(len(overrides.get(name, {})) for name in paths),
    }


def _display_row(key, original, overrides):
    row = {k: v for k, v in original.items() if not k.startswith("_")}
    row.update(
        id=key,
        original=row["value"],
        value=overrides.get(key, row["value"]),
        specified=key in overrides,
    )
    row.setdefault("year", None)
    row.setdefault("unit", None)
    return row


def save_rows(pid, source, updates, clear=False):
    path = source_for(pid, source)
    with EDIT_LOCK:
        settings = edits(pid)
        changes = settings.setdefault(source, {})
        if clear:
            changes.clear()
        else:
            requested = {r["id"]: r for r in updates}
            if not requested:
                raise ValueError("请选择要修改的参数。")
            with closing(file_rows(path, row_ids=requested, market=False)) as stream:
                for key, _, row in stream:
                    update = requested.pop(key)
                    if changes.get(key, row["value"]) != update["before"]:
                        raise ValueError("该项已被修改，请刷新后重试。")
                    if update.get("value") in (None, row["value"]):
                        changes.pop(key, None)
                    else:
                        changes[key] = str(update["value"])
                    if not requested:
                        break
            if requested:
                raise ValueError("参数所在位置已改变，请刷新后重试。")
        if not changes:
            settings.pop(source, None)
        p = edit_file(pid)
        p.parent.mkdir(parents=True, exist_ok=True)
        scenario_config.write_config(
            p, json.dumps(settings, ensure_ascii=False).encode()
        )


@lru_cache(maxsize=8192)
def _fields_present(path, size, stamp, fields):
    import mmap

    if not size:
        return False
    with (
        path.open("rb") as stream,
        mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data,
    ):
        return any(
            data.find(("<" + field + ending).encode()) >= 0
            for field in fields
            for ending in (">", " ")
        )


def list_sources(pid, requested):
    paths = sources(pid, materialize=False)
    if not requested:
        return list(paths)
    fields = tuple(
        f for f in requested.split(",") if f in LABELS or f == "first-tax-year"
    )
    selected = []
    for key, path in paths.items():
        if path.is_file():
            stat = path.stat()
            if _fields_present(path, stat.st_size, stat.st_mtime_ns, fields):
                selected.append(key)

    def priority(key):
        name = Path(key).name.lower()
        if "totalPop" in fields or "GDP" in fields:
            return 0 if name.startswith("socioeconomics_china") else 1
        if "constraint" in fields or "target-value" in fields:
            return 0 if "/policy/" in key else 1
        return (
            0
            if name.startswith("electricity_china")
            else 1
            if name.startswith("electricity")
            else 2
        )

    return sorted(selected, key=priority)


def raw_overlay(pid, key):
    for prefix, kind in [
        ("input/gcamdata/xml/", "xml"),
        ("input/policy/", "policy"),
        ("input/extra/", "extra"),
    ]:
        if key.startswith(prefix):
            return profiles.overlay_path(pid, kind, key[len(prefix) :])
    return (
        profiles.overlay_root(pid)
        / "component-files"
        / hashlib.sha256(key.encode()).hexdigest()
        / Path(key).name
    )


@lru_cache(maxsize=512)
def policy_overview(path, checksum):
    tree = read_tree(path)
    root = tree.getroot()
    if root.tag == "policy-target-runner":
        return " · ".join(
            i
            for i in (
                root.findtext("target-type"),
                root.findtext("target-value"),
                root.findtext("tax-name"),
            )
            if i
        )
    regions, markets, years = [], [], set()
    for region in root.iter("region"):
        for policy in region.xpath(
            ".//ghgpolicy | .//policy-portfolio-standard | .//linked-ghg-policy"
        ):
            name = region.get("name")
            if name and name not in regions:
                regions.append(name)
            market = policy.findtext("market")
            if market and market not in markets:
                markets.append(market)
            years.update(
                int(n.get("year")) for n in policy if (n.get("year") or "").isdecimal()
            )
    display = {"SC": "四川", "CQ": "重庆"}
    parts = [
        "、".join(display.get(r, r) for r in regions[:5])
        + (f" 等 {len(regions)} 个地区" if len(regions) > 5 else "")
    ]
    if years:
        parts.append(
            str(min(years))
            if min(years) == max(years)
            else f"{min(years)}–{max(years)}"
        )
    if markets:
        parts.append("市场 " + "、".join(markets[:5]))
    return " · ".join(filter(bool, parts))


def summaries(paths):
    result = {}
    for key, path in paths.items():
        if not path.is_file():
            continue
        stat = path.stat()
        # Component folders alone are insufficient for hand-written policy files.
        if "/policy/" not in key.replace("\\", "/").lower() and (
            stat.st_size > 2_000_000
            or not _fields_present(
                path,
                stat.st_size,
                stat.st_mtime_ns,
                (
                    "ghgpolicy",
                    "policy-portfolio-standard",
                    "linked-ghg-policy",
                    "policy-target-runner",
                ),
            )
        ):
            continue
        try:
            result[key] = policy_overview(path, digest(path))
        except etree.XMLSyntaxError:
            result[key] = "自定义 XML"
    return result
