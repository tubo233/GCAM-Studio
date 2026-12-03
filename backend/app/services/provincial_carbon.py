"""Static diagnosis of provincial CO2 coverage in a GCAM-China find-path run.

The module deliberately does not import the application configuration.  Every
path it uses is supplied by the caller, so a profile whose effective inputs were
renamed or materialised in a cache directory can still be inspected.  It reads
XML only; it never writes model inputs, launches GCAM, or claims that a price
link proves an economic/physical response.

The main entry point is :func:`assess`::

    report = assess(components, target_year=2025)

``components`` is the ordered list of *effective* scenario-component paths from
the pre-check (strings, Path objects, or mappings with a ``path`` plus an
optional ``source``/``label``).  The return value is JSON serialisable.

A second, independent helper :func:`generate_link_xml` builds an additive XML
fragment for provinces that are not covered.  It is a pure function and returns
bytes; the caller decides whether and where to save/use it.
"""
from __future__ import annotations

from collections import defaultdict, deque
from functools import lru_cache
import hashlib
import mmap
import os
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from lxml import etree


CO2 = "CO2"
CO2_LTG = "CO2_LTG"
CO2_NEAR_TERM = "CO2_NearTerm"
CHINA = "China"
GLOBAL = "global"

# GCAM's YearVector default for a missing price-adjust year.  This is a model
# convention, not a province list.
DEFAULT_START_YEAR = 1975
_MAX_CHAIN_DEPTH = 8

_DELETE_VALUES = frozenset({"1", "true", "yes", "y", "on", "delete"})
_TRUE_VALUES = frozenset({"1", "true", "yes", "y", "on"})
_POLICY_TAGS = frozenset({"ghgpolicy", "linked-ghg-policy"})
_SOCIO_TAGS = frozenset({"demographics", "nationalAccountContainer"})
_TWO_LETTER = re.compile(r"^[A-Za-z]{2}$")


# ---------------------------------------------------------------------------
# Small XML helpers
# ---------------------------------------------------------------------------


def _local(tag: Any) -> str:
    """Return a tag name without an optional XML namespace."""
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _is_delete(node: etree._Element) -> bool:
    return (node.get("delete") or "").strip().casefold() in _DELETE_VALUES


def _is_true(value: Any) -> bool:
    return str(value or "").strip().casefold() in _TRUE_VALUES


def _child_text(node: etree._Element, *names: str) -> str | None:
    """Read the first non-empty direct child with one of ``names``."""
    wanted = set(names)
    for child in node:
        if _local(child.tag) in wanted:
            text = (child.text or "").strip()
            if text:
                return text
    return None


def _attribute_or_child(node: etree._Element, *names: str) -> str | None:
    for name in names:
        value = (node.get(name) or "").strip()
        if value:
            return value
    return _child_text(node, *names)


def _as_int(value: Any) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _clear_element(node: etree._Element) -> None:
    """Release an iterparse subtree without retaining the whole document."""
    parent = node.getparent()
    node.clear()
    if parent is not None:
        while node.getprevious() is not None:
            del parent[0]


def _read_head(path: Path, size: int = 262_144) -> bytes:
    with path.open("rb") as stream:
        return stream.read(size)


def _content_fingerprint(path: Path, stat: os.stat_result) -> str:
    """Hash small inputs (policies/socio files) so cache edits are visible.

    Large baseline XML files are keyed by their stat values instead; hashing
    hundreds of megabytes would defeat the fast pre-filter.
    """
    if stat.st_size > 4 * 1024 * 1024:
        return ""
    try:
        with path.open("rb") as stream:
            return hashlib.sha256(stream.read()).hexdigest()
    except OSError:
        return ""


def _lower_head(head: bytes) -> bytes:
    """Lower-case a small XML head, including UTF-16 BOM documents."""
    encoding = ""
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    elif head.startswith(b"<\x00"):
        encoding = "utf-16-le"
    elif head.startswith(b"\x00<"):
        encoding = "utf-16-be"
    if encoding:
        try:
            return head.decode(encoding, errors="ignore").casefold().encode("utf-8")
        except UnicodeError:
            pass
    return head.lower()


def _token_variants(token: bytes, head: bytes) -> list[bytes]:
    variants = [token]
    utf16 = None
    if head.startswith(b"\xff\xfe") or head.startswith(b"<\x00"):
        utf16 = "utf-16-le"
    elif head.startswith(b"\xfe\xff") or head.startswith(b"\x00<"):
        utf16 = "utf-16-be"
    if utf16:
        try:
            variants.append(token.decode("ascii").encode(utf16))
        except UnicodeDecodeError:
            pass
    return variants


def _contains_any(path: Path, tokens: Sequence[bytes]) -> bool:
    """Fast byte pre-filter before an XML parse of a potentially huge file."""
    try:
        with path.open("rb") as stream:
            head = stream.read(4)
            stream.seek(0)
            variants = [v for token in tokens for v in _token_variants(token, head)]
            try:
                with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    return any(data.find(token) >= 0 for token in variants)
            except (OSError, ValueError):
                pass
            overlap = max((len(v) for v in variants), default=1) - 1
            carry = b""
            while True:
                chunk = stream.read(1_048_576)
                if not chunk:
                    return False
                buffer = carry + chunk
                if any(token in buffer for token in variants):
                    return True
                carry = buffer[-overlap:] if overlap else b""
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Component descriptors
# ---------------------------------------------------------------------------


def _component_entries(components: Any) -> list[dict[str, Any]]:
    """Normalise paths, Path objects and pre-check descriptor mappings.

    Accepted descriptor keys intentionally cover the labels already used by the
    Studio pre-check (``source``/``label``/``name``) and common effective-path
    spellings.  The source label is only a hint; content is authoritative.
    """
    if components is None:
        return []
    if isinstance(components, (str, os.PathLike, Mapping)):
        items: Iterable[Any] = [components]
    else:
        try:
            items = list(components)
        except TypeError:
            items = [components]

    result: list[dict[str, Any]] = []
    for item in items:
        label: str | None = None
        path_value: Any = None
        if isinstance(item, Mapping):
            for key in (
                "path", "effective_path", "effectivePath", "file", "xml_path",
                "xmlPath", "resolved_path", "resolvedPath", "value",
            ):
                if item.get(key):
                    path_value = item[key]
                    break
            for key in ("source", "label", "name", "component", "kind", "description"):
                if item.get(key):
                    label = str(item[key])
                    break
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            first, second = item
            if isinstance(second, (str, os.PathLike)):
                path_value, label = second, str(first)
            else:
                path_value, label = first, str(second)
        else:
            path_value = item
        if path_value is None:
            continue
        path_text = str(path_value).strip()
        if not path_text:
            continue
        path = Path(os.path.expanduser(path_text))
        result.append({"path": path, "label": label or str(path)})
    return result


# ---------------------------------------------------------------------------
# Cached file scans
# ---------------------------------------------------------------------------


@lru_cache(maxsize=256)
def _scan_file_cached(
    path_text: str,
    label: str,
    size: int,
    mtime_ns: int,
    ctime_ns: int,
    inode: int,
    device: int,
    content_fingerprint: str = "",
) -> dict[str, Any]:
    """Scan one file.  The stat values are part of the cache key.

    A changed file therefore gets a fresh key even when its path is unchanged.
    ``clear_cache`` is provided for tests and long-lived processes.
    """
    path = Path(path_text)
    result: dict[str, Any] = {
        "path": str(path),
        "label": label,
        "socio": None,
        "target_tax_name": None,
        "events": [],
        "error": None,
        "kinds": [],
    }
    try:
        head = _read_head(path)
        lower_head = _lower_head(head)
        label_name = Path(label).name if label else ""
        lower_label = (label_name + " " + path.name).casefold()

        target_hint = b"<policy-target-runner" in lower_head or "policy-target" in lower_label
        socio_hint = (
            any(tag.lower() in lower_head for tag in (b"demographics", b"nationalaccountcontainer"))
            or (
                ("socio" in lower_label or "demograph" in lower_label or "population" in lower_label)
                and ("china" in lower_label or "chn" in lower_label)
            )
        )
        policy_hint = (
            b"linked-ghg-policy" in lower_head
            or b"<ghgpolicy" in lower_head
        )
        if not policy_hint:
            policy_hint = _contains_any(path, (b"linked-ghg-policy", b"<ghgpolicy"))
        if not policy_hint and size <= 1024 * 1024:
            has_delete = re.search(rb"delete\s*=", lower_head) is not None or _contains_any(
                path, (b"delete=",),
            )
            if has_delete:
                # Small override files may contain only region/policy deletions.
                # A long prolog may push ``<scenario>`` past the head, so
                # confirm the document root against the whole file.
                policy_hint = (
                    b"<scenario" in lower_head
                    or _contains_any(path, (b"<scenario",))
                )
        # Only scenario XML documents can carry GCAM policy state.  A long
        # leading comment can push ``<scenario>`` beyond the 256 KiB head, so
        # confirm against the whole file before rejecting a policy candidate.
        if policy_hint and b"<scenario" not in lower_head:
            policy_hint = _contains_any(path, (b"<scenario",))
        if socio_hint and b"<scenario" not in lower_head:
            socio_hint = False
        if not target_hint and not socio_hint:
            target_hint = _contains_any(path, (b"<policy-target-runner",))

        if target_hint:
            try:
                root = etree.parse(
                    str(path),
                    etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True),
                ).getroot()
                if _local(root.tag) == "policy-target-runner":
                    result["target_tax_name"] = (
                        _child_text(root, "tax-name") or root.get("tax-name") or "CO2"
                    ).strip()
                    result["kinds"].append("target")
            except (OSError, etree.XMLSyntaxError, ValueError) as exc:
                result["error"] = f"无法读取目标文件 {label}：{exc}"
                result["kinds"].append("target")

        if socio_hint:
            try:
                socio = _parse_socio_file(path)
                result["socio"] = socio
                result["kinds"].append("socio")
            except (OSError, etree.XMLSyntaxError, ValueError) as exc:
                result["error"] = f"无法读取社会经济文件 {label}：{exc}"
                result["kinds"].append("socio")

        if policy_hint:
            try:
                result["events"] = _parse_policy_file(path, label)
                result["kinds"].append("policy")
            except (OSError, etree.XMLSyntaxError, ValueError) as exc:
                result["error"] = f"无法读取政策文件 {label}：{exc}"
                result["kinds"].append("policy")
    except OSError as exc:
        result["error"] = f"无法读取输入 {label}：{exc}"
    return result


def clear_cache() -> None:
    """Drop cached file scans (useful after tests or external edits)."""
    _scan_file_cached.cache_clear()


def _scan_file(path: Path, label: str) -> dict[str, Any]:
    try:
        stat = path.stat()
    except OSError as exc:
        return {
            "path": str(path),
            "label": label,
            "socio": None,
            "target_tax_name": None,
            "events": [],
            "error": f"输入不存在或不可读：{label}：{exc}",
            "kinds": [],
        }
    if not path.is_file():
        return {
            "path": str(path),
            "label": label,
            "socio": None,
            "target_tax_name": None,
            "events": [],
            "error": f"输入不是文件：{label}",
            "kinds": [],
        }
    return _scan_file_cached(
        str(path.resolve()),
        label,
        stat.st_size,
        stat.st_mtime_ns,
        getattr(stat, "st_ctime_ns", 0),
        getattr(stat, "st_ino", 0),
        getattr(stat, "st_dev", 0),
        _content_fingerprint(path, stat),
    )


def _parse_socio_file(path: Path) -> dict[str, Any]:
    """Read the region list of a socio-economic scenario file.

    The scan is streaming and clears each region as it ends.  Only region names
    and the presence of demographic/national-account containers are retained.
    """
    regions: list[str] = []
    seen: set[str] = set()
    evidence: set[str] = set()
    stack: list[str] = []
    root_tag = ""
    with path.open("rb") as stream:
        for event, elem in etree.iterparse(
            stream,
            events=("start", "end"),
            resolve_entities=False,
            no_network=True,
            huge_tree=True,
        ):
            tag = _local(elem.tag)
            if event == "start":
                if not root_tag:
                    root_tag = tag
                if tag == "region":
                    name = (elem.get("name") or "").strip()
                    stack.append(name)
                    if name and name not in seen:
                        regions.append(name)
                        seen.add(name)
                elif stack and tag in _SOCIO_TAGS:
                    evidence.add(stack[-1])
            else:
                if tag == "region" and stack:
                    stack.pop()
                _clear_element(elem)
    return {"root": root_tag, "regions": regions, "evidence": sorted(evidence)}


def _parse_policy_file(path: Path, label: str) -> list[dict[str, Any]]:
    """Stream policy declarations/links in document order.

    Later components are applied later by :func:`_apply_state`, which gives the
    same last-definition-wins and delete semantics as a scenario merge for the
    XML shapes used by GCAM-China.
    """
    events: list[dict[str, Any]] = []
    stack: list[dict[str, Any]] = []
    order = 0
    with path.open("rb") as stream:
        for event, elem in etree.iterparse(
            stream,
            events=("start", "end"),
            resolve_entities=False,
            no_network=True,
            huge_tree=True,
        ):
            tag = _local(elem.tag)
            if event == "start":
                if tag == "region":
                    stack.append(
                        {
                            "name": (elem.get("name") or "").strip(),
                            "delete": _is_delete(elem),
                            "order": order,
                        }
                    )
                continue

            if tag in _POLICY_TAGS:
                # Policies normally live under a region; a document-level
                # policy is merged as the global pseudo-region rather than
                # being silently dropped from the B5 market inventory.
                region = stack[-1]["name"] if stack else "global"
                if region:
                    record = _policy_event(elem, tag, region, label, order)
                    if record is not None:
                        events.append(record)
                        order += 1
                _clear_element(elem)
            elif tag == "region" and stack:
                frame = stack.pop()
                if frame["delete"]:
                    events.append(
                        {
                            "kind": "region_delete",
                            "region": frame["name"],
                            "source": label,
                            "order": order,
                        }
                    )
                    order += 1
                _clear_element(elem)
            # Child tags (market, price-adjust, ...) must not be cleared before
            # their parent policy element is processed, or the parent would
            # lose the values we need to read.
    return events


def _policy_event(
    elem: etree._Element, tag: str, region: str, label: str, order: int
) -> dict[str, Any] | None:
    name = (elem.get("name") or "").strip()
    if _is_delete(elem):
        if tag == "ghgpolicy":
            return {
                "kind": "policy_delete",
                "region": region,
                "policy": name,
                "source": label,
                "order": order,
            }
        return {
            "kind": "link_delete",
            "region": region,
            "name": name or (_attribute_or_child(elem, "policy-name", "policy_name") or "").strip(),
            "source": label,
            "order": order,
        }

    if tag == "ghgpolicy":
        if not name:
            return None
        return {
            "kind": "policy",
            "region": region,
            "policy": name,
            "market": _attribute_or_child(elem, "market"),
            "source": label,
            "order": order,
        }

    policy_name = (
        _attribute_or_child(elem, "policy-name", "policy_name") or name
    ).strip()
    link_name = name or policy_name
    linked_policy = _attribute_or_child(elem, "linked-policy", "linked_policy")
    market = _attribute_or_child(elem, "market")
    start_text = _attribute_or_child(elem, "start-year", "start_year", "year")
    start_year = _as_int(start_text)
    start_invalid = bool(start_text) and start_year is None
    price_points: list[dict[str, Any]] = []
    demand_points: list[dict[str, Any]] = []
    for child in elem:
        child_tag = _local(child.tag)
        if child_tag not in {"price-adjust", "demand-adjust"}:
            continue
        point_text = (child.text or "").strip()
        point_year = _as_int(child.get("year")) if child.get("year") else DEFAULT_START_YEAR
        point = {
            "year": point_year,
            "value": _as_float(point_text),
            "fillout": _is_true(child.get("fillout")),
        }
        if child_tag == "price-adjust":
            price_points.append(point)
        else:
            demand_points.append(point)
    invalid = not policy_name or not linked_policy or start_invalid
    return {
        "kind": "link",
        "region": region,
        "name": link_name,
        "policy": policy_name,
        "market": market,
        "linked_policy": linked_policy,
        "start_year": start_year,
        "start_invalid": start_invalid,
        "price_adjust": price_points,
        "demand_adjust": demand_points,
        "price_unit": _child_text(elem, "price-unit"),
        "output_unit": _child_text(elem, "output-unit"),
        "source": label,
        "order": order,
        "invalid": invalid,
    }


# ---------------------------------------------------------------------------
# Effective policy state
# ---------------------------------------------------------------------------


def _apply_state(scans: Sequence[dict[str, Any]]) -> dict[str, Any]:
    policies: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    links: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    deleted_regions: set[str] = set()
    invalid_links: list[dict[str, Any]] = []
    order = 0

    for scan in scans:
        for event in scan.get("events", []):
            kind = event.get("kind")
            region = (event.get("region") or "").strip()
            if not region:
                continue
            if kind == "region_delete":
                policies.pop(region, None)
                links.pop(region, None)
                deleted_regions.add(region)
                order += 1
            elif kind == "policy":
                policy = (event.get("policy") or "").strip()
                if not policy:
                    continue
                policies[region][policy] = {
                    "region": region,
                    "policy": policy,
                    "market": (event.get("market") or "").strip() or None,
                    "source": event.get("source"),
                    "order": order,
                }
                deleted_regions.discard(region)
                order += 1
            elif kind == "policy_delete":
                policy = (event.get("policy") or "").strip()
                if policy:
                    policies.get(region, {}).pop(policy, None)
                order += 1
            elif kind == "link":
                name = (event.get("name") or "").strip()
                policy = (event.get("policy") or "").strip()
                if not name:
                    name = f"{policy or 'invalid'}@{region}"
                record = dict(event)
                record["name"] = name
                record["region"] = region
                record["policy"] = policy
                record["order"] = order
                links[region][name] = record
                if record.get("invalid"):
                    invalid_links.append(record)
                deleted_regions.discard(region)
                order += 1
            elif kind == "link_delete":
                name = (event.get("name") or "").strip()
                if name:
                    links.get(region, {}).pop(name, None)
                order += 1

    return {
        "policies": {r: dict(v) for r, v in policies.items()},
        "links": {r: dict(v) for r, v in links.items()},
        "deleted_regions": deleted_regions,
        "invalid_links": invalid_links,
    }


def _state_index(state: Mapping[str, Any]) -> dict[str, Any]:
    policies_by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    created_by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for region, policies in state["policies"].items():
        for policy, record in policies.items():
            policies_by_name[policy].append(record)
    for region, links in state["links"].items():
        for link in links.values():
            policy = (link.get("policy") or "").strip()
            if policy:
                created_by_name[policy].append(
                    {
                        "region": region,
                        "market": (link.get("market") or "").strip() or region,
                        "order": link.get("order", 0),
                        "source": link.get("source"),
                    }
                )
    return {
        "policies_by_name": {k: list(v) for k, v in policies_by_name.items()},
        "created_by_name": {k: list(v) for k, v in created_by_name.items()},
    }


def _node_for_policy(record: Mapping[str, Any]) -> tuple[str, str]:
    region = str(record.get("region") or "")
    return (str(record.get("market") or region), str(record.get("policy") or ""))


def _resolve_parent(
    link: Mapping[str, Any], state: Mapping[str, Any], index: Mapping[str, Any]
) -> tuple[tuple[str, str] | None, str | None, list[tuple[str, str]]]:
    """Resolve a link's ``linked-policy`` conservatively.

    GCAM resolves policies within the region of the link in normal inputs, but
    many global files (for example CO2_LTG) repeat the same policy/market in
    every region.  We accept a same-region declaration first, then a declaration
    in the child market, then a globally unambiguous market.  Anything else is
    reported as ambiguous rather than guessed.
    """
    parent_name = (link.get("linked_policy") or "").strip()
    if not parent_name:
        return None, "missing_linked_policy", []
    link_order = int(link.get("order", 0))
    link_region = str(link.get("region") or "")

    local = state["policies"].get(link_region, {}).get(parent_name)
    candidates: list[dict[str, Any]] = []
    late_candidates: list[dict[str, Any]] = []
    if local:
        if int(local.get("order", 0)) < link_order:
            return _node_for_policy(local), None, [_node_for_policy(local)]
        late_candidates.append(local)

    child_market = (link.get("market") or "").strip()
    if child_market:
        by_market = state["policies"].get(child_market, {}).get(parent_name)
        if by_market:
            if int(by_market.get("order", 0)) < link_order:
                return _node_for_policy(by_market), None, [_node_for_policy(by_market)]
            late_candidates.append(by_market)

    for record in index.get("policies_by_name", {}).get(parent_name, []):
        if int(record.get("order", 0)) < link_order:
            candidates.append(record)
        else:
            late_candidates.append(record)
    for record in index.get("created_by_name", {}).get(parent_name, []):
        if int(record.get("order", 0)) < link_order:
            candidates.append(record)
        else:
            late_candidates.append(record)

    nodes: list[tuple[str, str]] = []
    for record in candidates:
        node = _node_for_policy(record)
        if node not in nodes:
            nodes.append(node)
    if len(nodes) == 1:
        return nodes[0], None, nodes
    if len(nodes) > 1:
        # A same-market candidate is an explicit, non-guessed preference.
        for record in candidates:
            if (record.get("market") or record.get("region")) == child_market:
                node = _node_for_policy(record)
                return node, None, [node]
        return None, "ambiguous_parent", nodes
    if late_candidates:
        return None, "parent_after_link", []
    return None, "missing_parent", []


def _price_factor(points: Sequence[Mapping[str, Any]], year: int) -> tuple[float | None, str | None]:
    if not points:
        return 1.0, None
    valid = [p for p in points if p.get("year") is not None]
    if not valid:
        return None, "invalid_price_adjust"
    applicable = [p for p in valid if int(p["year"]) <= year]
    if not applicable:
        # A link may legitimately start before its first adjustment record.
        return 1.0, "default_before_first_adjustment"
    latest = max(applicable, key=lambda p: (int(p["year"]), points.index(p)))
    value = latest.get("value")
    if value is None:
        return None, "invalid_price_adjust"
    if int(latest["year"]) != year and not latest.get("fillout"):
        return None, "price_adjust_not_filled_out"
    return float(value), None


def _link_activity(link: Mapping[str, Any], year: int) -> dict[str, Any]:
    if link.get("invalid"):
        return {"status": "uncertain", "reason": "invalid_link_definition"}
    start_year = link.get("start_year")
    if start_year is None:
        start_year = DEFAULT_START_YEAR
    if int(start_year) > year:
        return {"status": "future", "start_year": int(start_year), "reason": "starts_after_target_year"}
    factor, reason = _price_factor(link.get("price_adjust") or [], year)
    if factor is None:
        return {"status": "uncertain", "reason": reason or "price_adjust_unavailable"}
    if factor == 0:
        return {"status": "zero", "price_factor": 0.0, "reason": "zero_price_adjust"}
    return {"status": "active", "price_factor": factor, "start_year": int(start_year)}


def _link_summary(link: Mapping[str, Any], activity: Mapping[str, Any] | None = None) -> dict[str, Any]:
    out = {
        "region": link.get("region"),
        "name": link.get("name"),
        "policy": link.get("policy"),
        "market": link.get("market"),
        "linked_policy": link.get("linked_policy"),
        "start_year": link.get("start_year"),
        "price_factor": (activity or {}).get("price_factor"),
        "source": link.get("source"),
    }
    return out


# ---------------------------------------------------------------------------
# Province diagnosis
# ---------------------------------------------------------------------------


def _shortest_paths(
    start: tuple[str, str],
    adjacency: Mapping[tuple[str, str], list[dict[str, Any]]],
    max_depth: int = _MAX_CHAIN_DEPTH,
) -> list[list[dict[str, Any]]]:
    queue: deque[tuple[tuple[str, str], list[dict[str, Any]], set[tuple[str, str]]]] = deque(
        [(start, [], {start})]
    )
    found: list[list[dict[str, Any]]] = []
    while queue:
        node, path, seen = queue.popleft()
        if len(path) >= max_depth:
            continue
        for edge in adjacency.get(node, []):
            parent = edge["parent_node"]
            if parent in seen:
                continue
            next_path = path + [edge]
            if parent[1] == CO2_LTG:
                found.append(next_path)
                if len(found) >= 3:
                    return found
                continue
            queue.append((parent, next_path, seen | {parent}))
    return found


def _province_diagnosis(
    province: str,
    year: int,
    state: Mapping[str, Any],
    link_infos: Sequence[dict[str, Any]],
    adjacency: Mapping[tuple[str, str], list[dict[str, Any]]],
    parse_error: bool,
) -> dict[str, Any]:
    policies = state["policies"].get(province, {})
    co2_policy = policies.get(CO2)
    local_co2_links = [
        info
        for info in link_infos
        if info["link"].get("region") == province
        and info["link"].get("policy") == CO2
    ]
    if co2_policy:
        start_node = (
            str(co2_policy.get("market") or province),
            CO2,
        )
        has_local_policy = True
    elif local_co2_links:
        markets = {
            str(link["link"].get("market") or province)
            for link in local_co2_links
        }
        start_node = (next(iter(markets)) if len(markets) == 1 else province, CO2)
        has_local_policy = True
    else:
        # No declaration or provincial link creates the province's CO2
        # policy.  Do not treat a foreign link whose market merely points at
        # this province as proof of a local connection.
        start_node = (province, CO2)
        has_local_policy = False

    direct = [
        info
        for info in link_infos
        if info["link"].get("region") == province
        and info["link"].get("policy") == CO2
        and info["link"].get("linked_policy") == CO2_LTG
        and info["activity"].get("status") == "active"
        and info.get("parent_node") is not None
    ]
    if direct:
        return {
            "status": "direct",
            "direct": [_link_summary(info["link"], info["activity"]) for info in direct],
            "paths": [],
            "reasons": [],
            "uncertain_reasons": [],
        }

    paths = _shortest_paths(start_node, adjacency) if has_local_policy else []
    if paths:
        return {
            "status": "indirect",
            "direct": [],
            "paths": [
                [_link_summary(edge["link"], edge["activity"]) for edge in path]
                for path in paths
            ],
            "reasons": [],
            "uncertain_reasons": [],
        }

    if province in state.get("deleted_regions", set()):
        return {
            "status": "missing",
            "direct": [],
            "paths": [],
            "reasons": ["province_region_deleted"],
            "uncertain_reasons": [],
        }

    relevant = [
        info
        for info in link_infos
        if info["link"].get("region") == province
        or info.get("child_node") == start_node
        or (
            info["link"].get("policy") == CO2
            and (info["link"].get("market") or info["link"].get("region")) == start_node[0]
        )
    ]
    reasons: list[str] = []
    uncertain_reasons: list[str] = []
    if not has_local_policy:
        foreign_market_links = [
            info
            for info in link_infos
            if info["link"].get("region") != province
            and info.get("child_node") == (province, CO2)
        ]
        if foreign_market_links:
            uncertain_reasons.append("market_only_link")
    unsupported_custom = [
        info
        for info in link_infos
        if info["link"].get("region") == province
        and info["link"].get("linked_policy") == CO2_LTG
        and (info["link"].get("policy") or "") != CO2
        and str(info["link"].get("policy") or "").startswith("CO2_")
        and not str(info["link"].get("policy") or "").casefold().endswith("_link")
    ]
    if unsupported_custom:
        uncertain_reasons.append("unsupported_source_policy")
    for info in relevant:
        status = info["activity"].get("status")
        reason = info["activity"].get("reason")
        parent_reason = info.get("parent_reason")
        if status == "future":
            reasons.append(f"starts_{info['activity'].get('start_year', 'unknown')}")
        elif status == "zero":
            reasons.append("zero_price_adjust")
        elif status == "uncertain" or parent_reason:
            uncertain_reasons.append(parent_reason or reason or "unresolved_link")
        elif status == "active" and info.get("parent_node") is None:
            uncertain_reasons.append(parent_reason or "unresolved_parent")
    if parse_error:
        uncertain_reasons.append("policy_parse_error")
    if uncertain_reasons:
        return {
            "status": "uncertain",
            "direct": [],
            "paths": [],
            "reasons": list(dict.fromkeys(reasons)),
            "uncertain_reasons": list(dict.fromkeys(uncertain_reasons)),
        }
    if not reasons:
        if relevant:
            reasons.append("no_path_to_CO2_LTG")
        else:
            reasons.append("no_provincial_link")
    return {
        "status": "missing",
        "direct": [],
        "paths": [],
        "reasons": list(dict.fromkeys(reasons)),
        "uncertain_reasons": [],
    }


def _public_state(state: Mapping[str, Any]) -> dict[str, Any]:
    policies: dict[str, dict[str, Any]] = {}
    for region, values in state["policies"].items():
        policies[region] = {
            name: {
                "market": record.get("market"),
                "source": record.get("source"),
            }
            for name, record in values.items()
        }
    links: dict[str, dict[str, Any]] = {}
    for region, values in state["links"].items():
        links[region] = {
            name: {
                key: record.get(key)
                for key in (
                    "policy", "market", "linked_policy", "start_year",
                    "price_adjust", "demand_adjust", "source", "invalid",
                )
            }
            for name, record in values.items()
        }
    return {
        "policies": policies,
        "links": links,
        "deleted_regions": sorted(state.get("deleted_regions", set())),
    }


# ---------------------------------------------------------------------------
# Public assessment API
# ---------------------------------------------------------------------------


def _coerce_year(target_year: Any) -> int:
    if isinstance(target_year, bool):
        raise ValueError("target_year 必须是整数年份，不能是布尔值。")
    try:
        year = int(target_year)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"target_year 必须是整数年份：{target_year!r}") from exc
    if year < 1 or year > 3000:
        raise ValueError(f"target_year 超出合理范围：{year}")
    return year


def assess(
    components: Any,
    target_year: int = 2025,
    *,
    find_path: bool | None = None,
    target_file: str | Path | None = None,
) -> dict[str, Any]:
    """Assess provincial coverage of a CO2 -> CO2_LTG find-path policy.

    Parameters
    ----------
    components:
        Ordered effective XML paths from the pre-check.  Each item can be a
        string, ``Path``, or a mapping such as
        ``{"path": "...", "source": "input/gcamdata/xml/socioeconomics_CHINA_SSP3.xml"}``.
    target_year:
        Model year at which links must be active.
    find_path:
        Optional override supplied by the caller when the pre-check already
        knows whether find-path is enabled.  When omitted, a target runner with
        ``tax-name=CO2_LTG`` or an actual CO2 -> CO2_LTG link is required.
    target_file:
        Optional effective ``policy-target-runner`` path, useful when the target
        file is not part of the component list.

    Returns
    -------
    dict
        JSON-serialisable report with ``applicable``, ``province_codes``,
        ``direct``, ``indirect``, ``missing``, ``uncertain`` and details.
        A positive result is static XML evidence only; it does not prove that
        GCAM will transmit the price economically or physically.
    """
    year = _coerce_year(target_year)
    entries = _component_entries(components)
    warnings: list[str] = []
    errors: list[str] = []
    scans: list[dict[str, Any]] = []

    for entry in entries:
        scan = _scan_file(entry["path"], entry["label"])
        scans.append(scan)
        if scan.get("error"):
            errors.append(scan["error"])

    target_scans: list[dict[str, Any]] = []
    if target_file:
        target_path = Path(os.path.expanduser(str(target_file)))
        target_scan = _scan_file(target_path, str(target_path))
        target_scans.append(target_scan)
        if target_scan.get("error"):
            errors.append(target_scan["error"])

    # China socio-economic input: the last China-province candidate in load
    # order is the one that determines the active province scope.
    socio_candidates: list[dict[str, Any]] = []
    for scan in scans:
        socio = scan.get("socio")
        if not socio:
            continue
        regions = [str(r).strip() for r in socio.get("regions", []) if str(r).strip()]
        non_china = [r for r in regions if r.casefold() != CHINA.casefold()]
        label_name = Path(scan["label"]).name.casefold()
        label_hint = (
            ("socio" in label_name or "demograph" in label_name)
            and ("china" in label_name or "chn" in label_name)
        )
        all_two_letter = bool(non_china) and all(_TWO_LETTER.match(r) for r in non_china)
        has_china = any(r.casefold() == CHINA.casefold() for r in regions)
        china_like = bool(non_china) and (
            label_hint
            or (has_china and all_two_letter)
        )
        if china_like:
            socio_candidates.append(
                {
                    "scan": scan,
                    "provinces": list(dict.fromkeys(non_china)),
                    "regions": regions,
                    "label_hint": label_hint,
                }
            )

    if len(socio_candidates) > 1:
        warnings.append(
            "检测到多个 China 省级社会经济输入，按启用顺序采用最后一个："
            + socio_candidates[-1]["scan"]["label"]
        )

    selected_socio = socio_candidates[-1] if socio_candidates else None
    province_codes = list(selected_socio["provinces"]) if selected_socio else []
    province_codes = list(dict.fromkeys(province_codes))

    state = _apply_state(scans)
    index = _state_index(state)

    target_tax_names = [
        str(scan.get("target_tax_name"))
        for scan in (scans + target_scans)
        if scan.get("target_tax_name")
    ]
    co2_ltg_links = [
        link
        for values in state["links"].values()
        for link in values.values()
        if link.get("linked_policy") == CO2_LTG
    ]
    if find_path is None:
        if target_tax_names:
            effective_find_path = CO2_LTG in target_tax_names
        else:
            effective_find_path = bool(co2_ltg_links)
    else:
        effective_find_path = bool(find_path)

    if not province_codes and not socio_candidates:
        warnings.append("未找到包含省级地区的 China 社会经济输入；无法确定省级范围。")
    elif not province_codes:
        warnings.append("当前 China 社会经济输入不包含省级地区；无法进行省级覆盖诊断。")
    if not effective_find_path:
        if target_tax_names:
            warnings.append(
                "检测到的目标搜索不使用 CO2_LTG（tax-name=" + ", ".join(target_tax_names) + "）。"
            )
        else:
            warnings.append("未检测到 CO2_LTG find-path 目标或 CO2 → CO2_LTG 连接。")

    # Pre-compute link activity, parent resolution and graph edges once.  This
    # keeps the per-province pass cheap even for many provinces.
    link_infos: list[dict[str, Any]] = []
    adjacency: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for region, links in state["links"].items():
        for link in links.values():
            activity = _link_activity(link, year)
            parent_node, parent_reason, candidates = _resolve_parent(link, state, index)
            if activity.get("status") == "active" and parent_node is None:
                activity = {
                    "status": "uncertain",
                    "reason": parent_reason or "unresolved_parent",
                }
            info = {
                "link": link,
                "activity": activity,
                "parent_node": parent_node,
                "parent_reason": parent_reason,
                "parent_candidates": candidates,
                "child_node": (
                    str(link.get("market") or link.get("region") or ""),
                    str(link.get("policy") or ""),
                ),
            }
            link_infos.append(info)
            if activity.get("status") == "active" and parent_node is not None:
                adjacency[info["child_node"]].append(info)

    policy_parse_error = any(
        scan.get("error") and "policy" in scan.get("kinds", []) for scan in scans
    )

    results: dict[str, dict[str, Any]] = {}
    for province in province_codes:
        results[province] = _province_diagnosis(
            province, year, state, link_infos, adjacency, policy_parse_error
        )

    direct = [p for p in province_codes if results[p]["status"] == "direct"]
    indirect = [p for p in province_codes if results[p]["status"] == "indirect"]
    uncertain = [p for p in province_codes if results[p]["status"] == "uncertain"]
    missing = [p for p in province_codes if results[p]["status"] == "missing"]
    covered = [p for p in province_codes if p in direct or p in indirect]

    applicable = bool(province_codes) and effective_find_path
    if not province_codes:
        reason = "no_china_province_scope"
    elif not effective_find_path:
        reason = "not_a_co2_ltg_find_path"
    else:
        reason = None

    report: dict[str, Any] = {
        "applicable": applicable,
        "is_applicable": applicable,
        "reason": reason,
        "target_year": year,
        "year": year,
        "find_path": effective_find_path,
        "target_tax_names": target_tax_names,
        "province_codes": province_codes,
        "expected_provinces": list(province_codes),
        "expected_province_codes": list(province_codes),
        "provinces": list(province_codes),
        "province_source": (
            {
                "path": selected_socio["scan"]["path"],
                "label": selected_socio["scan"]["label"],
                "region_count": len(selected_socio["regions"]),
                "label_hint": selected_socio["label_hint"],
            }
            if selected_socio
            else None
        ),
        "direct": direct,
        "indirect": indirect,
        "covered": covered,
        "missing": missing,
        "uncertain": uncertain,
        "valid_direct": list(direct),
        "valid_indirect": list(indirect),
        "cannot_confirm": list(uncertain),
        "counts": {
            "expected": len(province_codes),
            "direct": len(direct),
            "indirect": len(indirect),
            "covered": len(covered),
            "missing": len(missing),
            "uncertain": len(uncertain),
        },
        "coverage": {
            "direct": list(direct),
            "indirect": list(indirect),
            "covered": list(covered),
            "missing": list(missing),
            "uncertain": list(uncertain),
        },
        "direct_links": {p: results[p]["direct"] for p in direct},
        "indirect_paths": {p: results[p]["paths"] for p in indirect},
        "uncertain_details": {p: results[p]["uncertain_reasons"] for p in uncertain},
        "missing_reasons": {p: results[p]["reasons"] for p in missing},
        "policy_state": _public_state(state),
        "input_files": [
            {
                "path": scan.get("path"),
                "label": scan.get("label"),
                "kinds": scan.get("kinds", []),
                "error": scan.get("error"),
            }
            for scan in scans + target_scans
        ],
        "warnings": warnings + errors,
        "notes": [
            "仅对 XML 中的 CO2 → CO2_LTG 政策连接做保守静态分析。",
            "不保证经济或物理传导，也不验证模型求解结果；正式结论须由集成方实机运行确认。",
            "缺少 start-year 时按 GCAM 基准年 1975 处理；价格因子按 fillout 规则向前填充。",
        ],
        "static_analysis": True,
        "economic_validation": False,
    }
    return report


# ---------------------------------------------------------------------------
# Pure XML generation for explicit integration
# ---------------------------------------------------------------------------


def _market_from_record(record: Any) -> str | None:
    if isinstance(record, Mapping):
        value = record.get("market")
        return str(value).strip() if value else None
    if isinstance(record, str):
        return record.strip() or None
    return None


def _existing_market(policies: Mapping[str, Any], region: str, policy: str) -> str | None:
    region_policies = policies.get(region) or {}
    if not isinstance(region_policies, Mapping):
        return None
    return _market_from_record(region_policies.get(policy))


def _existing_policy_market(
    policies: Mapping[str, Any], links: Mapping[str, Any], region: str, policy: str
) -> str | None:
    """Return an existing declaration or link-child market, without guessing."""
    market = _existing_market(policies, region, policy)
    if market:
        return market
    region_links = links.get(region) or {}
    if not isinstance(region_links, Mapping):
        return None
    for record in region_links.values():
        if not isinstance(record, Mapping):
            continue
        if (record.get("policy") or "").strip() != policy:
            continue
        market = _market_from_record(record)
        if market:
            return market
    return None


def _existing_policy_present(
    policies: Mapping[str, Any], links: Mapping[str, Any], region: str, policy: str
) -> bool:
    region_policies = policies.get(region) or {}
    if isinstance(region_policies, Mapping) and policy in region_policies:
        return True
    region_links = links.get(region) or {}
    if not isinstance(region_links, Mapping):
        return False
    return any(
        isinstance(record, Mapping) and (record.get("policy") or "").strip() == policy
        for record in region_links.values()
    )


def _declared_policy_market(
    policies: Mapping[str, Any], region: str, policy: str
) -> tuple[bool, str | None]:
    """Return whether ``policy`` has an explicit declaration and its market.

    Unlike :func:`_existing_policy_market` this does not treat a link child as a
    declaration.  The distinction matters for user-created local CO2 policies:
    a link with a different market must not be silently reused or joined by a
    second same-named policy in the province market.
    """
    region_policies = policies.get(region) or {}
    if not isinstance(region_policies, Mapping) or policy not in region_policies:
        return False, None
    return True, _market_from_record(region_policies.get(policy))


def _existing_link_markets(
    links: Mapping[str, Any], region: str, policy: str
) -> list[str]:
    region_links = links.get(region) or {}
    if not isinstance(region_links, Mapping):
        return []
    markets: list[str] = []
    for record in region_links.values():
        if not isinstance(record, Mapping):
            continue
        if (record.get("policy") or "").strip() != policy:
            continue
        market = _market_from_record(record)
        if market and market not in markets:
            markets.append(market)
    return markets


def _existing_link(links: Mapping[str, Any], region: str, name: str) -> bool:
    region_links = links.get(region) or {}
    return isinstance(region_links, Mapping) and name in region_links


def _add_policy(parent: etree._Element, name: str, market: str) -> etree._Element:
    policy = etree.SubElement(parent, "ghgpolicy", name=name)
    etree.SubElement(policy, "market").text = market
    return policy


def _add_link(
    parent: etree._Element,
    *,
    name: str,
    policy: str,
    market: str,
    linked_policy: str,
    start_year: int,
) -> etree._Element:
    link = etree.SubElement(parent, "linked-ghg-policy", name=name)
    etree.SubElement(link, "price-adjust", fillout="1", year=str(DEFAULT_START_YEAR)).text = "1"
    etree.SubElement(link, "demand-adjust", fillout="1", year=str(DEFAULT_START_YEAR)).text = "1"
    etree.SubElement(link, "policy-name").text = policy
    etree.SubElement(link, "market").text = market
    etree.SubElement(link, "linked-policy").text = linked_policy
    etree.SubElement(link, "price-unit").text = "1990$/tC"
    etree.SubElement(link, "output-unit").text = "MtC"
    etree.SubElement(link, "start-year").text = str(start_year)
    return link


def generate_link_xml(
    province_codes: Iterable[str] | None = None,
    target_year: int = 2025,
    *,
    provinces: Iterable[str] | None = None,
    report: Mapping[str, Any] | None = None,
    existing_policies: Mapping[str, Any] | None = None,
    existing_links: Mapping[str, Any] | None = None,
    local_policy: str = CO2,
    near_term_policy: str = CO2_NEAR_TERM,
    long_term_policy: str = CO2_LTG,
    near_term_market: str = CHINA,
    long_term_market: str = GLOBAL,
    near_term_start_year: int = DEFAULT_START_YEAR,
    long_term_start_year: int | None = None,
    include_near_term: bool = True,
    include_long_term: bool = True,
    scenario_name: str | None = None,
    return_notes: bool = False,
) -> bytes | tuple[bytes, list[str]]:
    """Return an additive provincial-link XML fragment as UTF-8 bytes.

    The verified C2 structure is reproduced: each province gets at most the two
    parent ``ghgpolicy`` declarations (``CO2_NearTerm`` in China and
    ``CO2_LTG`` in global) and two ``linked-ghg-policy`` elements whose
    ``policy-name`` is CO2 and whose ``market`` is the province itself.  Those
    links create the province-local CO2 policy and switch it from the near-term
    to the long-term parent by ``start-year``; a third ``ghgpolicy`` named CO2 is
    deliberately not emitted.

    Existing declarations are never overwritten.  A user-created local CO2
    declaration (any market), or a CO2 link pointing at a different market,
    cannot be combined safely with the standard province-local links, so that
    province is skipped with an explanatory note and must be reviewed manually.
    Parent policies and same-named links are reused without modification.

    This is a pure function.  It does not write a file or modify a scenario.
    The bytes are an experimental candidate and must be validated by a full
    GCAM run by the integrator.

    ``province_codes=None`` uses ``report["missing"]``.  Only explicitly named
    provinces are emitted; no built-in province list is assumed.
    """
    _coerce_year(target_year)
    long_term_start_year = _coerce_year(target_year if long_term_start_year is None else long_term_start_year)
    notes: list[str] = []

    if province_codes is None and provinces is not None:
        province_codes = provinces
    if province_codes is None:
        if not report:
            raise ValueError("必须显式提供 province_codes，或传入 assess() 报告以使用其 missing 列表。")
        province_codes = list(report.get("missing") or [])
        notes.append("未显式指定省份，使用诊断报告中的 missing 列表。")
    if isinstance(province_codes, str):
        province_codes = [province_codes]
    codes: list[str] = []
    for code in province_codes:
        if code is None:
            continue
        text = str(code).strip()
        if not text or text.casefold() == CHINA.casefold():
            continue
        if text not in codes:
            codes.append(text)
    if not codes:
        notes.append("没有需要生成的省级地区。")

    state = (report or {}).get("policy_state") or {}
    policies = {
        str(region): dict(values)
        for region, values in (state.get("policies") or {}).items()
        if isinstance(values, Mapping)
    }
    links = {
        str(region): dict(values)
        for region, values in (state.get("links") or {}).items()
        if isinstance(values, Mapping)
    }
    if existing_policies:
        for region, values in existing_policies.items():
            policies.setdefault(str(region), {})
            if isinstance(values, Mapping):
                policies[str(region)].update(values)
    if existing_links:
        for region, values in existing_links.items():
            links.setdefault(str(region), {})
            if isinstance(values, Mapping):
                links[str(region)].update(values)

    root = etree.Element("scenario")
    if scenario_name:
        root.set("name", scenario_name)
    world = etree.SubElement(root, "world")

    for province in codes:
        declared, local_market = _declared_policy_market(policies, province, local_policy)
        if declared:
            notes.append(
                f"{province} 已有用户自建的 {local_policy} 政策声明"
                f"（市场 {local_market or '未填'}），为避免同名或不同市场冲突，"
                "已跳过该省生成；请人工核对。"
            )
            continue
        conflicting_markets = [
            market
            for market in _existing_link_markets(links, province, local_policy)
            if market != province
        ]
        if conflicting_markets:
            notes.append(
                f"{province} 已有用户自建的 {local_policy} 连接指向其他市场"
                f"（{'、'.join(conflicting_markets)}），为避免同名或不同市场冲突，"
                "已跳过该省生成；请人工核对。"
            )
            continue

        prov_links = links.get(province) or {}
        expected_links = {
            "CO2_NearTerm_Link": (local_policy, near_term_policy, province, near_term_start_year),
            "CO2_LongTerm_Link": (local_policy, long_term_policy, province, long_term_start_year),
        }
        conflict = False
        for name, rec in prov_links.items():
            rec_policy, rec_linked, rec_market, rec_start = (
                rec.get(k) if isinstance(rec, dict) else getattr(rec, k, None)
                for k in ("policy", "linked_policy", "market", "start_year")
            )
            if name not in expected_links:
                if rec_policy == local_policy:
                    notes.append(f"{province} 存在冲突记录 {name}（使用了本地政策 {local_policy}），已跳过该省份。")
                    conflict = True
                    break
                continue
            exp_policy, exp_linked, exp_market, exp_start = expected_links[name]
            if (
                rec_policy != exp_policy
                or rec_linked != exp_linked
                or rec_market != exp_market
                or (rec_start not in (None, "") and str(rec_start) != str(exp_start))
            ):
                notes.append(
                    f"{province} 的 {name} 配置冲突"
                    f"（policy={rec_policy}, linked_policy={rec_linked}, market={rec_market}, start_year={rec_start}），"
                    "已跳过该省份。"
                )
                conflict = True
                break
        if conflict:
            continue

        region = etree.SubElement(world, "region", name=province)
        near_market = (
            _existing_policy_market(policies, links, province, near_term_policy)
            or near_term_market
        )
        long_market = (
            _existing_policy_market(policies, links, province, long_term_policy)
            or long_term_market
        )
        if include_near_term and _existing_policy_present(policies, links, province, near_term_policy):
            notes.append(f"{province} 已有 {near_term_policy} 政策，沿用其市场 {near_market}，未覆盖。")
        if include_long_term and _existing_policy_present(policies, links, province, long_term_policy):
            notes.append(f"{province} 已有 {long_term_policy} 政策，沿用其市场 {long_market}，未覆盖。")

        declarations: list[tuple[str, str]] = []
        if include_near_term and not _existing_policy_present(policies, links, province, near_term_policy):
            declarations.append((near_term_policy, near_term_market))
        if include_long_term and not _existing_policy_present(policies, links, province, long_term_policy):
            declarations.append((long_term_policy, long_term_market))
        for name, market in declarations:
            _add_policy(region, name, market)

        if include_near_term:
            link_name = "CO2_NearTerm_Link"
            if _existing_link(links, province, link_name):
                notes.append(f"{province} 已存在 {link_name}，未覆盖。")
            else:
                _add_link(
                    region,
                    name=link_name,
                    policy=local_policy,
                    market=province,
                    linked_policy=near_term_policy,
                    start_year=near_term_start_year,
                )
        if include_long_term:
            link_name = "CO2_LongTerm_Link"
            if _existing_link(links, province, link_name):
                notes.append(f"{province} 已存在 {link_name}，未覆盖。")
            else:
                _add_link(
                    region,
                    name=link_name,
                    policy=local_policy,
                    market=province,
                    linked_policy=long_term_policy,
                    start_year=long_term_start_year,
                )
        if not declarations and not list(region):
            world.remove(region)

    data = etree.tostring(
        root,
        encoding="UTF-8",
        xml_declaration=True,
        pretty_print=True,
    )
    if return_notes:
        return data, notes
    return data


# Stable short aliases for integrations that prefer a different wording.
generate_provincial_link_xml = generate_link_xml
generate_provincial_links_xml = generate_link_xml
generate_provincial_links = generate_link_xml
generate_xml = generate_link_xml
build_provincial_link_xml = generate_link_xml
assess_components = assess


__all__ = [
    "assess",
    "assess_components",
    "generate_link_xml",
    "generate_provincial_link_xml",
    "generate_provincial_links_xml",
    "generate_provincial_links",
    "generate_xml",
    "build_provincial_link_xml",
    "clear_cache",
]
