"""Whole-scenario carbon-policy gate for the B11 CCS capacity hint.

The provincial capacity hint is only meaningful when storage could actually be
used: a scenario with no carbon policy creates no comparable storage demand.
This gate therefore answers one question for the *entire scenario*: do the
enabled inputs contain a carbon policy that B5 classifies as creating a price
or cap?  It never restricts the resulting warning to the regions a policy
covers.

Only enabled ``ScenarioComponents`` are inspected, so commented-out or merely
catalogued policies cannot trigger the hint.  Each XML file is judged
declaration by declaration: a ``ghgpolicy`` only counts when its own subtree
carries a ``fixedTax`` or ``constraint``, and a deletion on the declaration or
any of its ancestors invalidates it.  A renewable portfolio standard can
therefore no longer mask a carbon policy in the same file, evidence cannot be
borrowed across sibling declarations, and the answer does not depend on XML
declaration order.  File names are only B5's secondary discriminator.

Every enabled component is screened with one streaming byte pass for literal
policy element names; only a file that actually contains such a name is
parsed.  XML element names cannot be hidden in character references, so a
miss is proof that the file holds no policy entry at all -- large sector
tables stay cheap without being declared ``absent`` by file name or size.
Only an unreadable or non-regular input is ``uncertain``: the caller treats
that conservatively as if a policy might exist.  Verdicts are persisted in the
shared :mod:`policy_market_index` under the ``carbon_gate`` section, keyed by
the real path plus ``st_size`` and ``st_mtime_ns``.  A restart, a sibling
scenario or a repeated preflight therefore reads the compact verdict instead
of re-screening a multi-GB sector table; an external edit, overlay switch or
component replacement changes the key and is rescanned on the next check.
"""
from __future__ import annotations

import mmap
from pathlib import Path
from typing import Any, Iterable

from lxml import etree

# B5 policy types that can create CCS demand.  ``renewable_standard``,
# ``negative_emissions_budget`` and ``other`` deliberately do not: they do not
# establish a CO2 price or cap.
CARBON_POLICY_TYPES = frozenset({
    "carbon_tax",
    "emission_cap",
    "uct",
    "ffict",
    "net_zero",
    "linked_ghg",
    "provincial",
})

_DECL_TAGS = frozenset({
    "ghgpolicy",
    "policy-portfolio-standard",
    "renewable-portfolio-standard",
    "renewable-standard",
})
_LINK_TAG = "linked-ghg-policy"
_POLICY_TAGS = _DECL_TAGS | {_LINK_TAG, "policy-target-runner"}
_TOKENS = tuple(sorted(tag.encode("ascii") for tag in _POLICY_TAGS))
# Every real policy tag contains one of these literals.  A cheap miss on both
# avoids scanning a multi-GB sector table once per exact tag.
_GATE_TOKENS = (b"policy", b"-standard")
_DELETE_VALUES = frozenset({"1", "true", "yes", "y", "on", "delete"})

SECTION = "carbon_gate"


def _local(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _is_delete(node) -> bool:
    return (node.get("delete") or "").strip().casefold() in _DELETE_VALUES


def _contains_policy_element(path: Path) -> bool | None:
    """Byte prefilter for real policy element names; ``None`` is unreadable.

    XML element names cannot be hidden in character references, so a file
    without a literal tag token cannot contain one.  UTF-16 inputs are checked
    with their actual encoding when the signature says so.
    """
    try:
        with path.open("rb") as stream:
            prefix = stream.read(4)
            variants = list(_TOKENS)
            gate_variants = list(_GATE_TOKENS)
            if prefix.startswith((b"\xff\xfe", b"<\x00")):
                variants.extend(token.decode("ascii").encode("utf-16-le") for token in _TOKENS)
                gate_variants.extend(
                    token.decode("ascii").encode("utf-16-le") for token in _GATE_TOKENS
                )
            elif prefix.startswith((b"\xfe\xff", b"\x00<")):
                variants.extend(token.decode("ascii").encode("utf-16-be") for token in _TOKENS)
                gate_variants.extend(
                    token.decode("ascii").encode("utf-16-be") for token in _GATE_TOKENS
                )
            stream.seek(0)
            try:
                with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    if not any(data.find(token) >= 0 for token in gate_variants):
                        return False
                    return any(data.find(token) >= 0 for token in variants)
            except (OSError, ValueError):
                pass
            overlap = max(len(token) for token in variants) - 1
            gate_hit = False
            carry = b""
            while True:
                chunk = stream.read(1 << 20)
                if not chunk:
                    return False
                buffer = carry + chunk
                if not gate_hit and any(token in buffer for token in gate_variants):
                    gate_hit = True
                if gate_hit and any(token in buffer for token in variants):
                    return True
                carry = buffer[-overlap:] if overlap else b""
    except OSError:
        return None


def _classify_stream(path: Path) -> str:
    """Return B5's policy type, or ``uncertain`` when the file is unusable.

    Classification is per declaration, not per file.  Open declarations keep
    their own evidence, so a ``constraint`` under one ``ghgpolicy`` never
    promotes a sibling, and a renewable entry never overrides a carbon entry.
    """
    # Imported lazily so preflight and policy_markets can keep their existing
    # import graph; B5 is the single source of policy type semantics.
    from .policy_markets import _detect_policy_type

    root_tag = ""
    target_type = ""
    declarations: list[dict[str, Any]] = []
    open_decls: list[dict[str, Any]] = []
    delete_depth = 0
    try:
        with path.open("rb") as stream:
            for event, node in etree.iterparse(
                stream, events=("start", "end"), resolve_entities=False,
                no_network=True, huge_tree=True,
            ):
                tag = _local(node.tag)
                if event == "start":
                    if not root_tag:
                        root_tag = tag
                        if tag == "policy-target-runner":
                            target_type = (node.get("target-type") or "").strip()
                    if tag in _DECL_TAGS or tag == _LINK_TAG:
                        frame = {
                            "tag": tag,
                            "name": (node.get("name") or "").strip(),
                            "delete": _is_delete(node),
                            "base_delete": delete_depth,
                            "has_fixed_tax": False,
                            "has_constraint": False,
                            "linked": "",
                        }
                        declarations.append(frame)
                        open_decls.append(frame)
                    if _is_delete(node):
                        delete_depth += 1
                    continue

                if tag in _DECL_TAGS or tag == _LINK_TAG:
                    if open_decls and open_decls[-1]["tag"] == tag:
                        open_decls.pop()
                elif open_decls:
                    frame = open_decls[-1]
                    # Evidence belongs to the nearest declaration and only
                    # when neither it nor any ancestor inside it is deleted.
                    if delete_depth == frame["base_delete"]:
                        value = (node.text or "").strip()
                        if tag in ("fixedTax", "fixed-tax", "fixed_tax", "tax"):
                            frame["has_fixed_tax"] = True
                        elif tag in ("constraint", "cap", "emission-cap"):
                            frame["has_constraint"] = True
                        elif tag in ("linked-policy", "linked_policy"):
                            frame["linked"] = value
                        elif tag in ("policy-name", "policy_name"):
                            if not frame["name"]:
                                frame["name"] = value
                elif root_tag == "policy-target-runner" and tag == "target-type":
                    value = (node.text or "").strip()
                    if value:
                        target_type = value

                if _is_delete(node) and delete_depth:
                    delete_depth -= 1
                node.clear()
                parent = node.getparent()
                if parent is not None:
                    while node.getprevious() is not None:
                        del parent[0]
    except (OSError, etree.XMLSyntaxError, ValueError):
        return "uncertain"

    carbon_types: list[str] = []
    for frame in declarations:
        if frame["base_delete"] or frame["delete"]:
            continue
        flags: dict[str, Any] = {
            "has_ghgpolicy": False,
            "has_linked": False,
            "has_fixed_tax": False,
            "has_constraint": False,
            "renewable": False,
            "target_type": "",
        }
        names: list[str] = []
        if frame["tag"] == "ghgpolicy":
            flags["has_ghgpolicy"] = True
            flags["has_fixed_tax"] = frame["has_fixed_tax"]
            flags["has_constraint"] = frame["has_constraint"]
            if frame["name"]:
                names.append(frame["name"])
        elif frame["tag"] == _LINK_TAG:
            flags["has_linked"] = True
            target = frame["linked"].strip()
            if frame["name"] or target:
                names.append(frame["name"] or target)
        else:
            flags["renewable"] = True
            if frame["name"]:
                names.append(frame["name"])
        kind = _detect_policy_type("", path.name, flags, names)
        if kind in CARBON_POLICY_TYPES:
            carbon_types.append(kind)

    if carbon_types:
        return carbon_types[0]
    if root_tag == "policy-target-runner":
        return _detect_policy_type(
            root_tag, path.name, {"target_type": target_type}, [],
        )
    return "other"


def _classify(path: Path) -> str:
    """Screen one file; called only on an index miss.

    ``absent`` is proof from a byte miss, not a name or size guess.
    """
    token = _contains_policy_element(path)
    if token is None:
        return "uncertain"
    if not token:
        return "absent"
    return _classify_stream(path)


def _state_for(path: Path, key) -> str:
    from . import policy_market_index as index

    return index.get_section(
        path, SECTION, _classify, key=key, copy_result=False,
    )


def assess(components: Iterable[tuple[str, Path]], *, find_path: bool) -> dict[str, Any]:
    """Classify the scenario's enabled inputs for carbon-policy evidence.

    ``components`` are the effective ``(component name, path)`` pairs from the
    resolved configuration, already including overlays and parameter edits.
    ``status`` is ``enabled``, ``absent``, or ``uncertain``.  An uncertain
    result is intentionally treated like ``enabled`` by the caller: the hint
    is kept rather than silently suppressed.

    Every regular file is screened, regardless of its name or size.  A neutral
    custom component may therefore still be recognised when a policy entry
    appears at its tail, while a genuine sector table with no policy element
    is cheaply proven ``absent`` instead of becoming ``uncertain``.  The
    verdict is shared through the persistent index, so neither a restart nor a
    second scenario re-reads the same input.
    """
    if find_path:
        return {"status": "enabled", "reason": "find_path", "carbon_policies": []}

    from . import policy_market_index as index

    found: list[dict[str, str]] = []
    uncertain = False
    seen: set[str] = set()
    for _label, raw in components:
        path = Path(raw)
        key = index.file_key(path)
        if key is None:
            uncertain = True
            continue
        canonical = key[0]
        if canonical in seen:
            continue
        seen.add(canonical)
        state = _state_for(path, key)
        if state == "uncertain":
            uncertain = True
        elif state in CARBON_POLICY_TYPES:
            found.append({"file": path.name, "type": state})

    if found:
        return {"status": "enabled", "reason": "policy", "carbon_policies": found}
    if uncertain:
        return {"status": "uncertain", "reason": "unreadable_or_unparseable",
                "carbon_policies": []}
    return {"status": "absent", "reason": "no_carbon_policy", "carbon_policies": []}


def clear_cache() -> None:
    """Drop in-process verdicts; persisted records remain valid by stat."""
    from . import policy_market_index as index

    index.clear_memory_section(SECTION)
