"""Read-only provincial onshore CO2 storage capacity hints for run preflight."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from decimal import Context, Decimal, DecimalException, Inexact
from functools import lru_cache
from pathlib import Path
from stat import S_ISREG
from sys import float_info
from typing import Any, BinaryIO, Iterable

from lxml import etree

ONSHORE_RESOURCE = "onshore carbon-storage"
OUTPUT_UNIT_MTC = "MtC"
_PROVINCE_CODE = re.compile(r"^[A-Z]{2}$")
_XML_SPACE = b" \t\r\n"
_SKIP_SPACE = re.compile(rb"[ \t\r\n]*")
_ATTRIBUTE_SPACE = bytes.maketrans(b"\t\r\n", b"   ")
_XML_DECLARATION = re.compile(
    rb'''<\?xml\s+version\s*=\s*(['"])1\.0\1'''
    rb'''(?:\s+encoding\s*=\s*(['"])([A-Za-z][A-Za-z0-9._-]*)\2)?'''
    rb'''(?:\s+standalone\s*=\s*(['"])(?:yes|no)\4)?\s*\?>'''
)
_SCAN_BLOCK = 4 * 1024 * 1024
_TAG_NAMES = (b"<region", b"<resource")
_TAG_START = re.compile(rb"<re(gion|source)(?=[ \t\r\n/>])")
_TAG_END = re.compile(rb'''[^<>"']*(?:(?:"[^"]*"|'[^']*')[^<>"']*)*>''')
_REGION_NAME = re.compile(rb'''\sname\s*=\s*(['"])\s*([A-Z]{2})\s*\1''')
_ONSHORE_BYTES = ONSHORE_RESOURCE.encode("ascii")
_LEVELS = ("scenario", "world", "region", "resource", "subresource", "grade")
_MAX_DOUBLE = Decimal.from_float(float_info.max)
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")

# One comparable real SSP3 path, using the original provincial input.
HISTORICAL_MTC = {"YN": Decimal("53.44"), "GZ": Decimal("148.64")}


@dataclass
class _Declaration:
    name: str
    delete: bool = False
    no_create: bool = False
    children: list[_Declaration] = field(default_factory=list)
    fields: dict[str, str | None] = field(default_factory=dict)


@dataclass
class _Entry:
    children: dict[str, _Entry] = field(default_factory=dict)
    fields: dict[str, tuple[str | None, str]] = field(default_factory=dict)


_FileSignature = tuple[str, int, int]


def _flag(value: str | None) -> bool:
    if value is None:
        return False
    text = value.strip().casefold()
    if text in {"1", "true", "yes", "y"}:
        return True
    if text in {"0", "false", "no", "n"}:
        return False
    raise ValueError("unrecognized XML merge flag")


def _is_onshore(name: str) -> bool:
    return name.casefold() == ONSHORE_RESOURCE


def _float(value: Decimal) -> float | None:
    try:
        result = float(value)
    except (OverflowError, ValueError):
        return None
    if (not math.isfinite(result) or (result == 0 and value != 0)
            or (result == float_info.max and value > _MAX_DOUBLE)):
        return None
    return 0.0 if result == 0 else result


def _decimal(value: str | None) -> Decimal | None:
    text = (value or "").strip()
    if not _NUMBER.fullmatch(text):
        return None
    try:
        number = Decimal(text)
    except DecimalException:
        return None
    if number < 0 or _float(number) is None:
        return None
    return number


def _plain_ascii_markup(data: bytes) -> bool:
    """Prove the byte scan can recognize markup without decoding the file."""
    head = data[:4]
    if (b"\0" in head or head == b"\x4c\x6f\xa7\x94"
            or head.startswith((b"\xff\xfe", b"\xfe\xff"))):
        # UTF-16/32 signatures (with or without a BOM), or EBCDIC.
        return False
    start = 3 if head.startswith(b"\xef\xbb\xbf") else 0
    if data[start:start + 5] == b"<?xml" and data[start + 5:start + 6] in _XML_SPACE:
        end = data.find(b"?>", start + 5)
        decl = _XML_DECLARATION.fullmatch(data, start, end + 2) if end >= 0 else None
        if decl is None or (decl[3] or b"UTF-8").upper() not in {b"UTF-8", b"US-ASCII"}:
            return False
        start = end + 2

    # A valid DTD can only occur before the root. Skip comments and processing
    # instructions in the prolog without searching the body for a DOCTYPE.
    while True:
        start = _SKIP_SPACE.match(data, start).end()
        if data[start:start + 4] == b"<!--":
            closing = b"-->"
        elif data[start:start + 2] == b"<?":
            closing = b"?>"
        else:
            return data[start:start + 1] == b"<" and len(data) > start + 1 and (
                data[start + 1:start + 2] not in (b"!", b"/")
            )
        end = data.find(closing, start + 2)
        if end < 0:
            return False
        start = end + len(closing)


def _pending_start(data: bytes, start: int) -> bool:
    """Can the last '<' be an unfinished region/resource start tag?"""
    for token in _TAG_NAMES:
        pos = start + len(token)
        if token.startswith(data[start:pos]):
            if pos >= len(data):
                return True
            if data[pos:pos + 1] in _XML_SPACE + b"/>":
                return _TAG_END.match(data, pos) is None
    return False


def _possible_regions(stream: BinaryIO) -> frozenset[str] | None:
    """Return possible region names in an unrelated file, or request parsing.

    Plain XML cannot hide an element or attribute name in a character
    reference. Attribute *values* can be escaped, so those tags go to lxml.
    DTDs can also change effective names or introduce markup via entities.
    Literal starts may include comments or other scopes, so region names
    collected here can only rule out existence, never establish it.
    """
    block = stream.read(_SCAN_BLOCK)
    if not _plain_ascii_markup(block):
        # An unfamiliar encoding or incomplete prolog is validated by lxml.
        return None
    names = set()
    tail = b""
    while block:
        data = tail + block
        limit = len(data)
        last = data.rfind(b"<")
        if last >= 0 and _pending_start(data, last):
            limit = last
        tail = data[limit:]
        if len(tail) >= _SCAN_BLOCK:
            return None  # Unusually long tag; let lxml handle it.
        for start in _TAG_START.finditer(data, 0, limit):
            end = _TAG_END.match(data, start.end(), limit)
            if end is None:
                return None
            tag = data[start.end():end.end()]
            if b"&" in tag or not tag.isascii():
                return None
            if start[1] == b"source":
                # Literal XML whitespace in attribute values normalizes to
                # spaces. Quoted '>' characters can precede the name field.
                normalized = tag.replace(b"\r\n", b" ").translate(_ATTRIBUTE_SPACE).lower()
                if _ONSHORE_BYTES in normalized:
                    return None
            else:
                if b"delete" in tag or b"nocreate" in tag or b"no-create" in tag:
                    return None
                names.update(match[2].decode("ascii") for match in _REGION_NAME.finditer(tag))
        block = stream.read(_SCAN_BLOCK)
    return None if tail else frozenset(names)


def _read_inventory(path: Path) -> dict[str, Any]:
    """Read direct scenario/world/region/... declarations in document order."""
    root = _Declaration("")
    stack: list[_Declaration | None] = []
    try:
        events = etree.iterparse(
            str(path), events=("start", "end"), resolve_entities=False,
            no_network=True, huge_tree=True, remove_comments=True, remove_pis=True,
        )
        for event, node in events:
            # GCAM element names are unprefixed. This also accepts the same
            # unprefixed names with a default xmlns, as in the byte filter.
            tag = node.tag.rsplit("}", 1)[-1] if node.prefix is None else ""
            if event == "start":
                depth = len(stack)
                branch = None
                if depth == 0:
                    if node.getroottree().docinfo.doctype:
                        raise ValueError("XML with a DTD is not supported for CCS")
                    if tag == _LEVELS[0]:
                        branch = root
                elif depth < len(_LEVELS) and tag == _LEVELS[depth]:
                    parent = stack[-1]
                    if parent is not None and not parent.delete:
                        if depth == 1:
                            branch = root
                        else:
                            name = (node.get("name") or "").strip()
                            if ((tag != "region" or _PROVINCE_CODE.fullmatch(name))
                                    and (tag != "resource" or _is_onshore(name))):
                                # The shipped inputs use nocreate. Retain the
                                # alias already supported by Studio overlays.
                                flags = [_flag(node.attrib[attr]) for attr in ("nocreate", "no-create")
                                         if attr in node.attrib]
                                if len(flags) == 2 and flags[0] != flags[1]:
                                    raise ValueError("conflicting XML merge flags")
                                branch = _Declaration(name, _flag(node.get("delete")), any(flags))
                                parent.children.append(branch)
                stack.append(branch)
                continue

            stack.pop()
            parent = stack[-1] if stack else None
            if parent is not None and not parent.delete and (
                (len(stack) == 4 and tag in {"market", "output-unit"})
                or (len(stack) == 6 and tag == "available")
            ):
                # A present but empty or non-scalar field overrides an older
                # field, whereas an omitted field does not.
                parent.fields[tag] = None if len(node) else node.text
            node.clear()
            parent_node = node.getparent()
            if parent_node is not None:
                while node.getprevious() is not None:
                    del parent_node[0]
    except (etree.XMLSyntaxError, OSError, ValueError):
        return {"status": "unparseable"}
    return {"status": "ok", "operations": root.children}


@lru_cache(maxsize=512)
def _cached_inventory(path_text: str, size: int, mtime_ns: int,
                      force_parse: bool = False) -> dict[str, Any]:
    """Cache discovery and ordered operations by path, size and mtime."""
    if not size:
        return {"status": "absent", "possible_regions": frozenset()}
    path = Path(path_text)
    if not force_parse:
        try:
            with path.open("rb") as stream:
                possible = _possible_regions(stream)
                if possible is not None:
                    return {"status": "absent", "possible_regions": possible}
        except OSError:
            return {"status": "unreadable"}
    return _read_inventory(path)


def clear_cache() -> None:
    _cached_inventory.cache_clear()


def _apply_declaration(entries: dict[str, _Entry], op: _Declaration, file: str) -> None:
    if op.delete:
        entries.pop(op.name, None)
        return
    entry = entries.get(op.name)
    if entry is None:
        if op.no_create:
            return
        entry = entries[op.name] = _Entry()
    for name, value in op.fields.items():
        # Repeating existing metadata alongside a cost edit does not supply
        # new capacity or change the basis of the existing capacity.
        if name != "available" and name in entry.fields:
            old_text = entry.fields[name][0]
            if (old_text or "").strip() == (value or "").strip():
                continue
        entry.fields[name] = value, file
    for child in op.children:
        _apply_declaration(entry.children, child, file)


def _resolve_region(region: str, deferred: list[_FileSignature]) -> bool | None:
    """A province may have first been created by a component without CCS."""
    uncertain = False
    for signature in deferred:
        inventory = _cached_inventory(*signature, force_parse=True)
        if inventory["status"] != "ok":
            uncertain = True
        elif any(op.name == region and not op.no_create and not op.delete
                 for op in inventory["operations"]):
            return True
    # Deferred files were already screened for region deletes, including
    # escapes and DTDs, so a proven creation cannot be undone by one here.
    return None if uncertain else False


def _province_rows(
    state: dict[str, _Entry], *, uncertain: bool, uncertain_regions: set[str],
) -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    degraded = bool(uncertain_regions)
    for region, region_entry in sorted(state.items()):
        local = []
        unknown_market = False
        for resource in region_entry.children.values():
            market = (resource.fields.get("market", (None, ""))[0] or "").strip()
            if not market:
                unknown_market = True
                degraded = True
            elif market == region:
                local.append(resource)
        if not local:
            continue

        units = {(resource.fields.get("output-unit", (None, ""))[0] or "").strip()
                 for resource in local}
        unit = (next(iter(units)) or None) if len(units) == 1 else None
        values: list[Decimal] = []
        complete = not (uncertain or region in uncertain_regions or unknown_market or len(units) > 1)
        source_files: set[str] = set()
        for resource in local:
            source_files.update(file for _text, file in resource.fields.values())
            for sub in resource.children.values():
                for grade in sub.children.values():
                    text, file = grade.fields.get("available", (None, ""))
                    if file:
                        source_files.add(file)
                    number = _decimal(text)
                    if number is None:
                        complete = False
                    else:
                        values.append(number)

        total = None
        available = None
        if complete and values:
            # 700 digits spans the double magnitude range with room for
            # significant digits. Trap loss of precision at the risk boundary.
            context = Context(prec=700, traps=[Inexact])
            try:
                total = Decimal(0)
                for value in values:
                    if value:
                        total = context.add(total, value)
            except DecimalException:
                total = None
            if total is not None:
                available = _float(total)
        comparable = available is not None and unit == OUTPUT_UNIT_MTC
        reference = HISTORICAL_MTC.get(region) if comparable else None
        risk = None
        if available is not None and total is not None:
            if total == 0:
                risk = "zero_capacity"
            elif reference is not None and total <= reference:
                risk = "historical_exhaustion"
        if not comparable:
            degraded = True
        rows.append({
            "region": region,
            "market": region,
            "available": available,
            "unit": unit,
            "source_files": sorted(source_files),
            "reference_available": _float(reference) if reference is not None else None,
            "risk": risk,
        })
    return rows, degraded


def assess(component_paths: Iterable[str | Path]) -> dict[str, Any]:
    """Assess effective enabled inputs (including overlays) in load order."""
    state: dict[str, _Entry] = {}
    deferred: dict[str, list[_FileSignature]] = {}
    uncertain_regions: set[str] = set()
    uncertain = False
    for raw in component_paths:
        path = Path(raw)
        try:
            stat = path.stat()
            if not S_ISREG(stat.st_mode):
                uncertain = True
                continue
        except OSError:
            uncertain = True
            continue
        signature = (str(path), stat.st_size, stat.st_mtime_ns)
        inventory = _cached_inventory(*signature)
        status = inventory["status"]
        if status == "absent":
            for region in inventory["possible_regions"]:
                if region not in state:
                    deferred.setdefault(region, []).append(signature)
            continue
        if status != "ok":
            uncertain = True
            continue
        for op in inventory["operations"]:
            if op.delete:
                uncertain_regions.discard(op.name)
            elif op.no_create and op.name not in state:
                exists = _resolve_region(op.name, deferred.get(op.name, []))
                if exists is None:
                    if op.children:
                        uncertain_regions.add(op.name)
                    continue
                if not exists:
                    continue
                state[op.name] = _Entry()
            _apply_declaration(state, op, path.name)
            deferred.pop(op.name, None)
    rows, degraded = _province_rows(state, uncertain=uncertain, uncertain_regions=uncertain_regions)
    status = "partial" if uncertain or degraded else "available" if rows else "unavailable"
    return {"status": status, "provinces": rows}
