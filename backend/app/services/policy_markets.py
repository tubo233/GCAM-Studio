"""Read-only policy catalogue, policy series and carbon-market connection view.

The B5 endpoints deliberately share the preflight/policy scanners instead of
inventing a second interpretation of GCAM XML:

* ghgpolicy declarations and links use the existing provincial policy state;
* standards and direct consumers honor XML deletions in component load order.
  Direct consumers use :func:`preflight.collect_direct_consumers`, a complete
  per-file multi-market index (the run pre-check keeps its first-proof fast path);
* provincial applicability comes from ``provincial_integration`` /
  ``provincial_carbon``.

Large files are never retained as lxml trees.  All caches store compact,
JSON-like records keyed by the real source path plus ``st_size`` and
``st_mtime_ns``, so an overlay switch, an external edit, enabling/disabling a
component or deleting a file is immediately visible on the next request.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import mmap
import re
import threading
from collections import OrderedDict, defaultdict
from pathlib import Path
from typing import Any, Iterable

from lxml import etree

from .. import config as app_config
from ..config import PATHS
from . import preflight, profiles, provincial_carbon, provincial_integration, scenario_config

POLICY_TYPE_LABELS: dict[str, str] = {
    "carbon_tax": "碳税",
    "emission_cap": "排放上限",
    "net_zero": "净零约束",
    "target_finder": "目标搜索",
    "uct": "统一碳税",
    "ffict": "化石燃料碳税",
    "forcing_target": "辐射强迫目标",
    "linked_ghg": "温室气体链接",
    "provincial": "省级覆盖",
    "renewable_standard": "可再生能源配额",
    "other": "其他政策",
}

_BUILTIN_CO2 = "CO2"
_CO2_LTG = "CO2_LTG"
_STANDARD_TAGS = {
    "policy-portfolio-standard",
    "renewable-portfolio-standard",
    "renewable-standard",
}
_POLICY_DECL_TAGS = _STANDARD_TAGS | {"ghgpolicy"}
_LINK_TAG = "linked-ghg-policy"
_DELETE_VALUES = frozenset({"1", "true", "yes", "y", "on", "delete"})
_PARSE_CACHE_LIMIT = 256
_MARKETS_CACHE_LIMIT = 64
_FILE_INDEX_CACHE_LIMIT = 512
_POLICY_NODE_CACHE_LIMIT = 2048

# A policy is recognised only from real XML element names.  The same set is
# used for candidate discovery and for rejecting comment/name-only lookalikes.
_POLICY_NODE_TAGS = {
    "ghgpolicy",
    "policy-portfolio-standard",
    "renewable-portfolio-standard",
    "renewable-standard",
    "linked-ghg-policy",
    "policy-target-runner",
}
_POLICY_NODE_TOKENS = tuple(
    token.encode("utf-8")
    for token in (
        "ghgpolicy",
        "policy-portfolio-standard",
        "renewable-portfolio-standard",
        "renewable-standard",
        "linked-ghg-policy",
        "policy-target-runner",
    )
)

_PARSE_CACHE: "OrderedDict[tuple[Any, ...], dict[str, Any]]" = OrderedDict()
_MARKETS_CACHE: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
# node tag, name and year for each element on the path from the root
_XmlPath = tuple[tuple[str, str, str], ...]
_FileEdits = tuple[dict[_XmlPath, int], list[tuple[_XmlPath, int, str]]]
_MARKET_EDIT_TOKENS = (b"delete", *(tag.encode("ascii") for tag in sorted(_STANDARD_TAGS)))
_MARKET_EDITS_CACHE: "OrderedDict[tuple[str, int, int], _FileEdits]" = OrderedDict()
_FILE_INDEX_CACHE: "OrderedDict[tuple[tuple[str, int, int], frozenset[_XmlPath]], dict[str, Any]]" = OrderedDict()
_POLICY_NODE_CACHE: "OrderedDict[tuple[str, int, int], bool]" = OrderedDict()
_CACHE_LOCK = threading.RLock()


class UnknownPolicyError(ValueError):
    """Raised when a series id does not belong to this profile's candidates."""


# ---------------------------------------------------------------------------
# Small XML helpers (streaming oriented)
# ---------------------------------------------------------------------------


def _local(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _text(node) -> str:
    return (node.text or "").strip()


def _as_int(value: Any) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _as_number(value: Any) -> int | float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        if re.fullmatch(r"[-+]?\d+", text):
            return int(text)
        number = float(text)
    except (TypeError, ValueError, OverflowError):
        return None
    # NaN/Infinity cannot be represented by a strict JSON response.  Treat
    # them like any other unparsable/undefined value instead of leaking them.
    return number if math.isfinite(number) else None


def _is_delete(node) -> bool:
    return (node.get("delete") or "").strip().casefold() in _DELETE_VALUES


def _clear_node(node) -> None:
    parent = node.getparent()
    node.clear()
    if parent is not None:
        while node.getprevious() is not None:
            del parent[0]


def _gas_for(*names: Any) -> str | None:
    """Return a recognised gas name only when the market name says so."""
    text = " ".join(str(name) for name in names if name).upper()
    for gas in ("CO2", "CH4", "N2O", "SF6", "GHG"):
        if gas in text:
            return gas
    return None


def _unit_for_node(node, *names: str) -> str | None:
    """Read an explicit unit from a value element or its direct children.

    GCAM inputs put the unit either on the year element itself or in a sibling
    ``<price-unit>``/``<output-unit>`` child of the enclosing policy.  This
    helper is only for a *point* unit, so a value like ``unit="U1"`` wins over
    any later policy default.
    """
    for name in names:
        value = (node.get(name) or "").strip()
        if value:
            return value
    for child in node:
        if _local(child.tag) in names:
            value = _text(child)
            if value:
                return value
    return None


def _contains_policy_token(path: Path, tokens: tuple[bytes, ...] = _POLICY_NODE_TOKENS) -> bool:
    """Fast byte pre-filter before asking lxml for real policy elements or edits."""
    try:
        with path.open("rb") as stream:
            prefix = stream.read(4)
            stream.seek(0)
            variants: list[bytes] = []
            utf16 = None
            if prefix.startswith(b"\xff\xfe") or prefix.startswith(b"<\x00"):
                utf16 = "utf-16-le"
            elif prefix.startswith(b"\xfe\xff") or prefix.startswith(b"\x00<"):
                utf16 = "utf-16-be"
            for token in tokens:
                variants.append(token)
                if utf16:
                    variants.append(token.decode("ascii").encode(utf16))
            try:
                with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    return any(data.find(token) >= 0 for token in variants)
            except (OSError, ValueError):
                pass
            overlap = max((len(token) for token in variants), default=1) - 1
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


def _dedupe(items: Iterable[Any]) -> list[Any]:
    out: list[Any] = []
    seen: set[Any] = set()
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# Streaming policy parser
# ---------------------------------------------------------------------------


def _empty_meta() -> dict[str, Any]:
    return {
        "root": "",
        "type": "other",
        "regions": [],
        "markets": [],
        "series": [],
        "declarations": [],
        "links": [],
        "years": [],
        "first_tax_year": None,
        "target_market": "",
        "target_type": "",
    }


def _detect_policy_type(root: str, filename: str, flags: dict[str, Any],
                        policy_names: list[str]) -> str:
    name = filename.casefold()
    names = " ".join(policy_names).casefold()
    if root == "policy-target-runner":
        target_type = str(flags.get("target_type") or "").casefold()
        if ("forcing" in name or "forcing" in target_type
                or "temperature" in target_type or "rcp-forcing" in target_type):
            return "forcing_target"
        return "target_finder"
    if flags.get("renewable"):
        return "renewable_standard"
    if flags.get("has_ghgpolicy"):
        if ("net_zero" in name or "netzero" in name or "net0" in name
                or "net_zero" in names or "netzero" in names or "net0" in names):
            return "net_zero"
        if flags.get("has_fixed_tax"):
            return "carbon_tax"
        if flags.get("has_constraint"):
            return "emission_cap"
    if flags.get("has_linked"):
        if "provincial" in name or "provincial" in names:
            return "provincial"
        if "uct" in name or "uct" in names:
            return "uct"
        if "ffict" in name or "ffict" in names:
            return "ffict"
        # A file called ``*_target_finder.xml`` that structurally contains only
        # linked-ghg-policy entries is a link policy, not a target-runner
        # setting: structure wins over the misleading file name.
        return "linked_ghg"
    if flags.get("has_ghgpolicy"):
        if "uct" in name:
            return "uct"
        if "ffict" in name:
            return "ffict"
        return "other"
    # No structural evidence means this is not an active policy.  File names
    # containing ``tax``/``cap`` are deliberately not treated as proof: a data
    # file or a comment-only XML must not become a fake policy curve.
    return "other"


def _parse_policy_file(path: Path) -> dict[str, Any]:
    """Parse one policy XML into compact markets/series.

    The file is processed with ``iterparse`` and every completed subtree is
    released, so even an unusually large policy override does not leave a full
    lxml tree resident.  Only values explicitly present in the file are
    returned (no assumed GCAM units/tax years).
    """
    meta = _empty_meta()
    flags: dict[str, Any] = {
        "has_ghgpolicy": False,
        "has_linked": False,
        "has_fixed_tax": False,
        "has_constraint": False,
        "renewable": False,
        "target_type": "",
    }
    regions: list[str] = []
    regions_seen: set[str] = set()
    declarations: list[str] = []
    links: list[dict[str, Any]] = []
    market_keys: set[tuple[str, str, str | None]] = set()
    markets: list[dict[str, Any]] = []
    series_map: "OrderedDict[tuple[str, str, str, str | None], dict[str, Any]]" = OrderedDict()
    policy_stack: list[dict[str, Any]] = []
    region_stack: list[str] = []
    policy_names: list[str] = []
    root_tag = ""

    def add_region(name: str) -> None:
        name = (name or "").strip()
        if name and name not in regions_seen:
            regions_seen.add(name)
            regions.append(name)

    def add_market(name: str, kind: str, *gas_names: Any) -> None:
        name = (name or "").strip()
        if not name:
            return
        gas = _gas_for(name, *(gas_names or ()))
        key = (name, kind, gas)
        if key in market_keys:
            return
        market_keys.add(key)
        markets.append({"name": name, "kind": kind, "gas": gas})

    def add_points(name: str, region: str, kind: str, unit: str | None,
                   points: dict[int, int | float]) -> None:
        if not name or not points:
            return
        key = (name, region or "global", kind, unit or None)
        group = series_map.get(key)
        if group is None:
            group = {
                "name": name,
                "region": region or "global",
                "kind": kind,
                "unit": unit or None,
                "points": {},
            }
            series_map[key] = group
        group["points"].update(points)

    def _group_points(raw: dict[int, dict[str, Any]], defaults: Iterable[str | None]
                      ) -> "OrderedDict[str | None, dict[int, int | float]]":
        """Group points by their effective unit, preserving first-seen order.

        A point's own unit wins.  Otherwise the policy default appropriate to
        that kind is used (price-unit for taxes, output-unit for caps).  A
        generic ``unit`` is only a last fallback; if neither exists the unit is
        genuinely unknown and stays ``None`` (JSON null).
        """
        default_list = [str(value).strip() for value in defaults if str(value or "").strip()]
        grouped: "OrderedDict[str | None, dict[int, int | float]]" = OrderedDict()
        for year, entry in raw.items():
            unit = str(entry.get("unit") or "").strip() or (default_list[0] if default_list else None)
            grouped.setdefault(unit, {})[year] = entry["value"]
        return grouped

    def finish_policy(policy: dict[str, Any]) -> None:
        tag = policy["tag"]
        region = (policy.get("region") or "global").strip() or "global"
        add_region(region)
        if tag == "ghgpolicy":
            flags["has_ghgpolicy"] = True
            name = (policy.get("name") or "").strip()
            if not name:
                return
            declarations.append(name)
            policy_names.append(name)
            tax_points: dict[int, dict[str, Any]] = policy["points"].get("tax", {})
            cap_points: dict[int, dict[str, Any]] = policy["points"].get("cap", {})
            if tax_points:
                add_market(name, "tax", name)
                for unit, points in _group_points(
                    tax_points, (policy.get("price_unit"), policy.get("unit")),
                ).items():
                    add_points(name, region, "tax", unit, points)
            if cap_points:
                add_market(name, "cap", name)
                for unit, points in _group_points(
                    cap_points, (policy.get("output_unit"), policy.get("unit")),
                ).items():
                    add_points(name, region, "cap", unit, points)
            if not tax_points and not cap_points:
                add_market(name, "declaration", name)
        elif tag == _LINK_TAG:
            flags["has_linked"] = True
            link_name = (policy.get("name") or "").strip()
            target = (policy.get("linked") or "").strip()
            if not link_name:
                link_name = target
            if target:
                links.append({
                    "name": link_name,
                    "target": target,
                    "region": region,
                    "start_year": policy.get("start_year"),
                })
                add_market(target, "link", target, link_name)
                policy_names.append(link_name or target)
            # ``price-adjust``/``demand-adjust`` inside a link are dimensionless
            # multipliers applied to the linked policy.  They are connections,
            # never a tax/price/cap curve, so they deliberately create no series.
        else:  # policy-portfolio-standard / renewable-standard
            flags["renewable"] = True
            name = (policy.get("name") or "").strip()
            if not name:
                return
            declarations.append(name)
            policy_names.append(name)
            add_market(name, "standard", name)
            points: dict[int, dict[str, Any]] = policy["points"].get("cap", {})
            if points:
                for unit, grouped in _group_points(
                    points, (policy.get("output_unit"), policy.get("unit")),
                ).items():
                    add_points(name, region, "standard", unit, grouped)

    try:
        with path.open("rb") as stream:
            for event, node in etree.iterparse(
                stream,
                events=("start", "end"),
                resolve_entities=False,
                no_network=True,
                huge_tree=True,
            ):
                tag = _local(node.tag)
                if event == "start":
                    if not root_tag:
                        root_tag = tag
                        meta["root"] = tag
                        if tag == "policy-target-runner":
                            if (node.get("tax-name") or "").strip():
                                meta["target_market"] = node.get("tax-name").strip()
                            if (node.get("target-type") or "").strip():
                                meta["target_type"] = node.get("target-type").strip()
                                flags["target_type"] = meta["target_type"]
                            if (node.get("first-tax-year") or "").strip():
                                meta["first_tax_year"] = _as_int(node.get("first-tax-year"))
                    if tag == "region":
                        region_stack.append((node.get("name") or "").strip())
                    elif tag in _POLICY_DECL_TAGS or tag == _LINK_TAG:
                        policy = {
                            "tag": tag,
                            "name": (node.get("name") or "").strip(),
                            "region": region_stack[-1] if region_stack else "",
                            "points": defaultdict(dict),
                            "unit": (node.get("unit") or "").strip(),
                            "price_unit": (node.get("price-unit") or node.get("price_unit") or "").strip(),
                            "output_unit": (node.get("output-unit") or node.get("output_unit") or "").strip(),
                            "linked": "",
                            "market": "",
                            "start_year": None,
                            "delete": _is_delete(node),
                        }
                        policy_stack.append(policy)
                    continue

                if tag in _POLICY_DECL_TAGS or tag == _LINK_TAG:
                    policy = policy_stack.pop() if policy_stack and policy_stack[-1]["tag"] == tag else None
                    if policy is not None and not policy.get("delete"):
                        finish_policy(policy)
                elif tag == "region":
                    if region_stack:
                        region_stack.pop()
                elif policy_stack:
                    policy = policy_stack[-1]
                    value = _text(node)
                    year = _as_int(node.get("year")) if node.get("year") else None
                    number = _as_number(value)
                    if tag in ("fixedTax", "fixed-tax", "fixed_tax", "tax"):
                        flags["has_fixed_tax"] = True
                        point_unit = _unit_for_node(node, "unit", "price-unit", "price_unit")
                        if year is not None and number is not None:
                            policy["points"]["tax"][year] = {
                                "value": number,
                                "unit": point_unit,
                            }
                    elif tag in ("constraint", "cap", "emission-cap"):
                        flags["has_constraint"] = True
                        point_unit = _unit_for_node(node, "unit", "output-unit", "output_unit")
                        if year is not None and number is not None:
                            policy["points"]["cap"][year] = {
                                "value": number,
                                "unit": point_unit,
                            }
                    elif tag == "price-adjust":
                        # A linked-policy multiplier; kept out of ``series``.
                        # Its unit is dimensionless and must not become a tax
                        # unit default either.
                        pass
                    elif tag == "demand-adjust":
                        pass
                    elif tag in ("linked-policy", "linked_policy"):
                        policy["linked"] = value
                    elif tag == "market":
                        policy["market"] = value
                    elif tag in ("price-unit", "price_unit"):
                        policy["price_unit"] = value
                    elif tag in ("output-unit", "output_unit"):
                        policy["output_unit"] = value
                    elif tag in ("unit", "units"):
                        policy["unit"] = value
                    elif tag in ("start-year", "start_year"):
                        policy["start_year"] = _as_int(value)
                    elif tag in ("policy-name", "policy_name"):
                        if not policy.get("name"):
                            policy["name"] = value
                elif root_tag == "policy-target-runner":
                    if tag == "tax-name":
                        target_name = _text(node)
                        if target_name:
                            meta["target_market"] = target_name
                    elif tag == "target-type":
                        target_type = _text(node)
                        if target_type:
                            meta["target_type"] = target_type
                            flags["target_type"] = target_type
                    elif tag == "first-tax-year":
                        first_year = _as_int(_text(node))
                        if first_year is not None:
                            meta["first_tax_year"] = first_year
                _clear_node(node)
    except (OSError, etree.XMLSyntaxError, ValueError):
        # An unreadable candidate still appears in the catalogue as "other" so
        # the UI can show the file; it must never look like a working policy.
        meta["series"] = []
        meta["markets"] = []
        meta["regions"] = regions
        meta["declarations"] = _dedupe(declarations)
        meta["links"] = links
        meta["type"] = _detect_policy_type(root_tag, path.name, flags, policy_names)
        return meta

    meta["regions"] = regions
    meta["declarations"] = _dedupe(declarations)
    meta["links"] = links
    data_markets = {
        (market["name"], market["gas"])
        for market in markets
        if market["kind"] != "declaration"
    }
    meta["markets"] = [
        market for market in markets
        if market["kind"] != "declaration"
        or (market["name"], market["gas"]) not in data_markets
    ]
    if root_tag == "policy-target-runner" and meta["target_market"]:
        meta["markets"] = [{
            "name": meta["target_market"],
            "kind": "target",
            "gas": _gas_for(meta["target_market"]),
        }]
    meta["series"] = []
    all_years: set[int] = set()
    for group in series_map.values():
        points = [
            {"year": year, "value": group["points"][year]}
            for year in sorted(group["points"])
        ]
        all_years.update(point["year"] for point in points)
        meta["series"].append({
            "name": group["name"],
            "region": group["region"],
            "kind": group["kind"],
            "unit": group["unit"],
            "points": points,
        })
    if all_years:
        meta["years"] = [min(all_years), max(all_years)]
    elif meta["first_tax_year"] is not None:
        meta["years"] = [meta["first_tax_year"]]
    meta["type"] = _detect_policy_type(root_tag, path.name, flags, policy_names)
    return meta


def _file_key(path: Path) -> tuple[str, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (_canonical_key(path), stat.st_size, stat.st_mtime_ns)


def _parse_policy_cached(path: Path) -> dict[str, Any]:
    key = _file_key(path)
    if key is None:
        return _empty_meta()
    with _CACHE_LOCK:
        cached = _PARSE_CACHE.get(key)
        if cached is not None:
            _PARSE_CACHE.move_to_end(key)
            return copy.deepcopy(cached)
    meta = _parse_policy_file(path)
    with _CACHE_LOCK:
        _PARSE_CACHE[key] = copy.deepcopy(meta)
        _PARSE_CACHE.move_to_end(key)
        while len(_PARSE_CACHE) > _PARSE_CACHE_LIMIT:
            _PARSE_CACHE.popitem(last=False)
    return meta


def clear_cache() -> None:
    """Drop all compact policy/market caches (tests and explicit refresh)."""
    with _CACHE_LOCK:
        _PARSE_CACHE.clear()
        _MARKETS_CACHE.clear()
        _FILE_INDEX_CACHE.clear()
        _MARKET_EDITS_CACHE.clear()
        _POLICY_NODE_CACHE.clear()


# ---------------------------------------------------------------------------
# Profile context and candidate discovery
# ---------------------------------------------------------------------------


def _model_relative(path: Path) -> Path | None:
    """Return a model-root-relative path, also accepting the SUBST alias."""
    roots: list[Path] = [PATHS.root]
    alias = getattr(app_config, "MODEL_ALIAS", None)
    if isinstance(alias, Path):
        roots.append(alias)
    for base in roots:
        for value in (path, _resolved(path)):
            try:
                if value.is_relative_to(base):
                    return value.relative_to(base)
                resolved_base = _resolved(base)
                if value.is_relative_to(resolved_base):
                    return value.relative_to(resolved_base)
            except (OSError, ValueError):
                continue
    return None


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _canonical_key(path: Path) -> str:
    relative = _model_relative(path)
    if relative is not None:
        return str((_resolved(PATHS.root) / relative)).casefold()
    return str(_resolved(path)).casefold()


def _display_path(path: Path) -> str:
    relative = _model_relative(path)
    if relative is not None:
        return relative.as_posix()
    return str(path).replace("\\", "/")


def _logical_policy_display(path: Path, profile_id: str) -> str:
    resolved = _resolved(path)
    for kind, prefix in (
        ("policy", "input/policy"),
        ("xml", "input/gcamdata/xml"),
        ("gcamdata", "input/gcamdata"),
        ("extra", "input/extra"),
    ):
        overlay_root = _resolved(profiles.overlay_root(profile_id) / kind)
        if resolved.is_relative_to(overlay_root):
            return prefix + "/" + resolved.relative_to(overlay_root).as_posix()
    # A parameter-edited policy is materialised under
    # ``data/profiles/<pid>/parameter-cache/<digest>/policy/<rel>``.  Keep the
    # same logical id as the configured ``input/policy/<rel>`` file so the
    # catalogue and its series never diverge after a parameter/config change.
    data_root = _resolved(PATHS.data)
    if resolved.is_relative_to(data_root):
        parts = resolved.relative_to(data_root).parts
        if (len(parts) >= 6 and parts[0].casefold() == "profiles"
                and parts[2].casefold() == "parameter-cache"
                and parts[4].casefold() == "policy"):
            return "input/policy/" + "/".join(parts[5:])
    relative = _model_relative(path)
    if relative is not None:
        parts = relative.as_posix()
        if parts.casefold().startswith("input/policy/"):
            return parts
    policy_root = _resolved(PATHS.policy_dir)
    if resolved.is_relative_to(policy_root):
        return "input/policy/" + resolved.relative_to(policy_root).as_posix()
    return _display_path(path)


def _profile_context(profile_id: str) -> dict[str, Any]:
    meta = profiles.load_profile(profile_id)
    pid = str(meta.get("id") or profile_id)
    resolved, source, warnings = preflight.resolve_active_tree(pid)
    raw = (profiles.profile_dir(pid) / "config.xml").read_bytes()
    info = scenario_config.summary(resolved)
    target_text = resolved.findtext("./Files/Value[@name='policy-target-file']", "").strip()
    target_path = Path(target_text) if target_text else None
    if target_path is not None and not target_path.is_absolute():
        target_path = (PATHS.exe_dir / target_path).resolve()
    return {
        "profile_id": pid,
        "meta": meta,
        "resolved": resolved,
        "source": source,
        "warnings": warnings,
        "raw": raw,
        "info": info,
        "target_path": target_path,
    }


def _find_path_info(context: dict[str, Any]) -> dict[str, Any]:
    target_path = context.get("target_path")
    market = ""
    if isinstance(target_path, Path) and target_path.is_file():
        market = str(provincial_integration.read_target_info(target_path).get("market") or "")
    return {
        "enabled": bool(context["info"].get("find_path")),
        "target_file": _logical_policy_display(target_path, context["profile_id"]) if isinstance(target_path, Path) else "",
        "market": market,
    }


def _is_policy_path(path: Path) -> bool:
    """Return whether the path is inside a policy directory.

    File names are not proof: an unrelated data file named
    ``carbon_tax_notes.xml`` (or a comment mentioning ``ghgpolicy``) must not be
    promoted to an active policy.  Real XML elements are checked separately by
    :func:`_looks_like_policy`.
    """
    return "policy" in {part.casefold() for part in path.parts}


def _contains_delete_override(path: Path) -> bool:
    """Small override files may contain only ``<region delete="1">``.

    They carry real scenario-merge semantics even though they contain no
    ``ghgpolicy`` element; parse them to distinguish a region deletion from an
    unrelated data file.  The size limit keeps a huge sector table cheap.
    """
    try:
        if path.stat().st_size > 1024 * 1024:
            return False
        data = path.read_bytes().lower()
    except OSError:
        return False
    return b"<scenario" in data and re.search(rb"delete\s*=", data) is not None


def _looks_like_policy(path: Path) -> bool:
    """Detect real policy elements anywhere in the document, not just its head.

    The old 256 KiB prefix check missed legitimate components preceded by a
    long comment.  The byte pre-filter still keeps huge non-policy data files
    cheap, while lxml decides whether a token is an actual element or only text
    in a comment/attribute.
    """
    key = _file_key(path)
    if key is None:
        return False
    with _CACHE_LOCK:
        cached = _POLICY_NODE_CACHE.get(key)
        if cached is not None:
            _POLICY_NODE_CACHE.move_to_end(key)
            return cached
    result = False
    if _contains_policy_token(path) or _contains_delete_override(path):
        try:
            for _event, node in etree.iterparse(
                str(path), events=("start",), resolve_entities=False,
                no_network=True, huge_tree=True,
            ):
                if not isinstance(node.tag, str):
                    continue
                tag = _local(node.tag)
                if tag in _POLICY_NODE_TAGS:
                    result = True
                    break
                if tag == "region" and _is_delete(node):
                    result = True
                    break
        except (OSError, etree.XMLSyntaxError, ValueError):
            result = False
    with _CACHE_LOCK:
        _POLICY_NODE_CACHE[key] = result
        _POLICY_NODE_CACHE.move_to_end(key)
        while len(_POLICY_NODE_CACHE) > _POLICY_NODE_CACHE_LIMIT:
            _POLICY_NODE_CACHE.popitem(last=False)
    return result


def _commented_policy_refs(root) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for comment in root.xpath("./ScenarioComponents/comment()"):
        text = comment.text or ""
        pattern = re.compile(
            r'<Value\b[^>]*\bname\s*=\s*["\']([^"\']+)["\'][^>]*>\s*([^<>]*?\.xml)\s*</Value\b',
            re.I | re.S,
        )
        for match in pattern.finditer(text):
            out.append((match.group(1).strip(), match.group(2).strip()))
    return out


def _resolve_config_ref(ref: str, profile_id: str) -> Path | None:
    text = (ref or "").strip()
    if not text:
        return None
    path = Path(text)
    if path.is_absolute():
        return path
    norm = text.replace("\\", "/").removeprefix("./")
    while norm.startswith("../"):
        norm = norm[3:]
    if norm.startswith("input/policy/"):
        rel = norm[len("input/policy/"):]
        try:
            overlay = profiles.overlay_path(profile_id, "policy", rel)
            if overlay.is_file():
                return overlay
            return profiles.safe_relative(PATHS.policy_dir, rel)
        except ValueError:
            return None
    try:
        return (PATHS.exe_dir / path).resolve()
    except OSError:
        return None


def _external_policy_id(path: Path, profile_id: str) -> tuple[str, str]:
    logical = _logical_policy_display(path, profile_id)
    if logical.startswith("input/policy/"):
        rel = logical[len("input/policy/"):]
        return f"policy:{rel}", logical
    root_relative = _display_path(path)
    if not Path(root_relative).is_absolute() and not re.match(r"^[A-Za-z]:", root_relative):
        return f"policy:{root_relative}", root_relative
    try:
        digest = hashlib.sha1(str(path.resolve()).casefold().encode("utf-8")).hexdigest()[:12]
    except OSError:
        digest = hashlib.sha1(str(path).casefold().encode("utf-8")).hexdigest()[:12]
    return f"policy:external:{digest}:{path.name}", root_relative


def _policy_candidates(profile_id: str, context: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    context = context or _profile_context(profile_id)
    pid = context["profile_id"]
    candidates: dict[str, dict[str, Any]] = {}

    def add(path: Path, *, rel: str | None = None, overlay: bool = False,
            component: str | None = None, enabled: bool = False) -> None:
        path = Path(path)
        if path.suffix.casefold() != ".xml" or not path.is_file():
            return
        if not overlay:
            resolved_path = _resolved(path)
            for kind in ("policy", "xml", "extra", "gcamdata"):
                if resolved_path.is_relative_to(_resolved(profiles.overlay_root(pid) / kind)):
                    overlay = True
                    break
        if rel is not None:
            logical = f"input/policy/{rel}"
            policy_id = f"policy:{rel}"
        else:
            policy_id, logical = _external_policy_id(path, pid)
        existing = candidates.get(policy_id)
        if existing is None:
            candidates[policy_id] = {
                "id": policy_id,
                "path": path,
                "logical_path": logical,
                "overlay": bool(overlay),
                "component": component,
                "enabled": bool(enabled),
            }
            return
        existing["overlay"] = bool(existing["overlay"] or overlay)
        if enabled:
            # The resolved component is the actual source a run will read.
            # It can be an overlay or a parameter-cache materialisation; keep
            # that path so catalogue metadata, series and the market view all
            # describe the same file under the same logical id.
            existing["path"] = path
            existing["enabled"] = True
            existing["component"] = component or existing.get("component")
        elif component and not existing.get("component"):
            existing["component"] = component

    overlay_root = profiles.overlay_root(pid) / "policy"
    if overlay_root.is_dir():
        for path in sorted(overlay_root.rglob("*.xml")):
            rel = path.relative_to(overlay_root).as_posix()
            add(path, rel=rel, overlay=True)

    if PATHS.policy_dir.is_dir():
        for path in sorted(PATHS.policy_dir.rglob("*.xml")):
            rel = path.relative_to(PATHS.policy_dir).as_posix()
            if f"policy:{rel}" in candidates:
                continue  # the profile overlay is the actual file
            add(path, rel=rel, overlay=False)

    for node in context["resolved"].findall("./ScenarioComponents/Value"):
        text = (node.text or "").strip()
        if not text:
            continue
        path = Path(text)
        name = node.get("name", "")
        if not path.is_file():
            continue
        if _is_policy_path(path) or _looks_like_policy(path):
            add(path, component=name, enabled=True)

    target_path = context.get("target_path")
    if isinstance(target_path, Path) and target_path.is_file():
        if _is_policy_path(target_path) or _looks_like_policy(target_path):
            add(target_path, component="find-path", enabled=bool(context["info"].get("find_path")))

    raw_root = scenario_config.parse_config(context["raw"])
    for name, ref in _commented_policy_refs(raw_root):
        path = _resolve_config_ref(ref, pid)
        if path is not None and path.is_file():
            if _is_policy_path(path) or _looks_like_policy(path):
                add(path, component=name, enabled=False)

    return candidates


def _policy_type_meta(meta: dict[str, Any], filename: str) -> tuple[str, str]:
    policy_type = str(meta.get("type") or "other")
    if policy_type not in POLICY_TYPE_LABELS:
        policy_type = "other"
    return policy_type, POLICY_TYPE_LABELS[policy_type]


# ---------------------------------------------------------------------------
# Public read APIs
# ---------------------------------------------------------------------------


def list_policies(profile_id: str) -> dict[str, Any]:
    context = _profile_context(profile_id)
    candidates = _policy_candidates(profile_id, context)
    items: list[dict[str, Any]] = []
    for candidate in candidates.values():
        meta = _parse_policy_cached(candidate["path"])
        policy_type, type_label = _policy_type_meta(meta, candidate["path"].name)
        items.append({
            "id": candidate["id"],
            "path": candidate["logical_path"],
            "name": candidate["path"].stem,
            "type": policy_type,
            "type_label": type_label,
            "enabled": bool(candidate["enabled"]),
            "component": candidate.get("component") or None,
            "markets": meta.get("markets") or [],
            "regions": meta.get("regions") or [],
            "years": meta.get("years") or [],
            "overlay": bool(candidate["overlay"]),
        })
    items.sort(key=lambda item: (not item["enabled"], str(item["path"]).casefold(), item["id"].casefold()))
    return {"items": items, "find_path": _find_path_info(context)}


def policy_series(profile_id: str, policy_id: str) -> dict[str, Any]:
    policy_id = (policy_id or "").strip()
    if not policy_id:
        raise UnknownPolicyError("政策 id 不能为空。")
    candidates = _policy_candidates(profile_id)
    candidate = candidates.get(policy_id)
    if candidate is None:
        raise UnknownPolicyError(f"未找到当前 Profile 的政策文件：{policy_id}。")
    if not candidate["path"].is_file():
        raise UnknownPolicyError(f"政策文件已不存在：{candidate['logical_path']}。")
    meta = _parse_policy_cached(candidate["path"])
    return {"markets": meta.get("series") or []}


# ---------------------------------------------------------------------------
# Market declarations / consumers / provincial applicability
# ---------------------------------------------------------------------------


def _component_entries(context: dict[str, Any]) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    for node in context["resolved"].findall("./ScenarioComponents/Value"):
        text = (node.text or "").strip()
        if text:
            out.append((node.get("name", ""), Path(text)))
    return out


def _policy_like_components(context: dict[str, Any]) -> list[Path]:
    """Enabled components that really contain policy elements, in load order.

    Duplicate loads are intentionally preserved: a scenario may load A, B, A
    and the final merged state depends on that order.  The underlying parse is
    still cached by path/size/mtime.  The target-runner is a parameter file, not
    a scenario component, so it is never a declaration/consumer source.
    """
    out: list[Path] = []
    target_path = context.get("target_path")
    target_key = _canonical_key(target_path) if isinstance(target_path, Path) else ""
    for _name, path in _component_entries(context):
        if not path.is_file():
            continue
        if target_key and _canonical_key(path) == target_key:
            continue
        if _is_policy_path(path) or _looks_like_policy(path):
            out.append(path)
    return out


def _xml_path(node: etree._Element | None) -> _XmlPath:
    parts = []
    while node is not None:
        year = (node.get("year") or "").strip()
        number = _as_int(year)
        parts.append((_local(node.tag), (node.get("name") or "").strip(),
                      str(number) if number is not None else year))
        node = node.getparent()
    return tuple(reversed(parts))


def _market_xml_edits(path: Path) -> _FileEdits:
    """Cache only tombstone paths and standards, with their XML event positions."""
    key = _file_key(path)
    if key is None:
        return {}, []
    with _CACHE_LOCK:
        cached = _MARKET_EDITS_CACHE.get(key)
        if cached is not None:
            _MARKET_EDITS_CACHE.move_to_end(key)
            return cached

    deletes: dict[_XmlPath, int] = {}
    standards: list[tuple[_XmlPath, int, str]] = []
    if _contains_policy_token(path, _MARKET_EDIT_TOKENS):
        try:
            for position, (event, node) in enumerate(etree.iterparse(
                str(path), events=("start", "end"), resolve_entities=False,
                no_network=True, huge_tree=True,
            )):
                if event == "end":
                    _clear_node(node)
                    continue
                deleting = _is_delete(node)
                standard = _local(node.tag) in _STANDARD_TAGS
                if not (deleting or standard) or any(_is_delete(p) for p in node.iterancestors()):
                    continue
                if deleting:
                    deletes[_xml_path(node)] = position
                elif name := (node.get("name") or "").strip():
                    standards.append((_xml_path(node), position, name))
        except (OSError, etree.XMLSyntaxError, ValueError):
            return {}, []

    with _CACHE_LOCK:
        _MARKET_EDITS_CACHE[key] = deletes, standards
        _MARKET_EDITS_CACHE.move_to_end(key)
        while len(_MARKET_EDITS_CACHE) > _FILE_INDEX_CACHE_LIMIT:
            _MARKET_EDITS_CACHE.popitem(last=False)
    return deletes, standards


def _masked(identity: _XmlPath, position: int, deletes: dict[_XmlPath, int],
            later_deletes: frozenset[_XmlPath]) -> bool:
    # A tombstone affects earlier matches at that exact path or below it.
    # A subsequent add lives after the tombstone and cannot revive earlier nodes.
    for depth in range(len(identity), 0, -1):
        prefix = identity[:depth]
        if prefix in later_deletes or deletes.get(prefix, -1) > position:
            return True
    return False


def _market_components(context: dict[str, Any]) -> tuple[
    list[tuple[Path, dict[_XmlPath, int], frozenset[_XmlPath]]], list[tuple[str, str]],
]:
    """Resolve standard declarations and deletion masks in reverse load order."""
    target_path = context.get("target_path")
    target_key = _canonical_key(target_path) if isinstance(target_path, Path) else ""
    sources = []
    standards: list[tuple[str, str]] = []
    seen: set[_XmlPath] = set()
    later_deletes: frozenset[_XmlPath] = frozenset()
    # Duplicate loads are distinct occurrences. A, delete, A restores the
    # declarations and consumers supplied by the final A.
    for _name, path in reversed(_component_entries(context)):
        if path.suffix.casefold() != ".xml" or not path.is_file() or _canonical_key(path) == target_key:
            continue
        deletes, declarations = _market_xml_edits(path)
        sources.append((path, deletes, later_deletes))
        for identity, position, name in reversed(declarations):
            if identity not in seen and not _masked(identity, position, deletes, later_deletes):
                standards.append((name, _logical_policy_display(path, context["profile_id"])))
                seen.add(identity)
        if deletes:
            later_deletes = later_deletes.union(deletes)
    return sources[::-1], standards[::-1]


def _direct_consumer_index(path: Path, markets: tuple[str, ...], deletes: dict[_XmlPath, int],
                           later_deletes: frozenset[_XmlPath]) -> dict[str, list[dict[str, Any]]]:
    """Keep one compact multi-market index per source stat and deletion mask."""
    file_key = _file_key(path)
    if file_key is None:
        return {}
    key = (file_key, later_deletes)
    wanted = tuple(sorted({name for name in markets if name}))
    with _CACHE_LOCK:
        cached = _FILE_INDEX_CACHE.get(key)
        if cached is not None:
            _FILE_INDEX_CACHE.move_to_end(key)
            cached_markets = set(cached.get("markets") or ())
            if set(wanted) <= cached_markets:
                index = cached.get("index") or {}
                return {name: copy.deepcopy(index.get(name) or []) for name in wanted}
            wanted = tuple(sorted(cached_markets | set(wanted)))

    if deletes or later_deletes:
        def accept_node(node: etree._Element, position: int) -> bool:
            if deletes and any(_is_delete(p) for p in (node, *node.iterancestors())):
                return False
            return not _masked(_xml_path(node), position, deletes, later_deletes)

        index = preflight.collect_direct_consumers(path, wanted, accept_node=accept_node)
    else:
        index = preflight.collect_direct_consumers(path, wanted)
    with _CACHE_LOCK:
        _FILE_INDEX_CACHE[key] = {"markets": wanted, "index": copy.deepcopy(index)}
        _FILE_INDEX_CACHE.move_to_end(key)
        while len(_FILE_INDEX_CACHE) > _FILE_INDEX_CACHE_LIMIT:
            _FILE_INDEX_CACHE.popitem(last=False)
    return index


def _link_consumers(state: dict[str, Any], market: str) -> list[dict[str, Any]]:
    """Consumers proven by the *effective* (merged/deleted) link state."""
    out: list[dict[str, Any]] = []
    for region, links in (state.get("links") or {}).items():
        if not isinstance(links, dict):
            continue
        for link in links.values():
            if not isinstance(link, dict):
                continue
            if str(link.get("linked_policy") or "").strip() != market:
                continue
            if link.get("invalid"):
                continue
            out.append({
                "region": str(link.get("region") or region or "global"),
                "via": "linked-ghg-policy",
                "file": str(link.get("source") or ""),
            })
    return out


def _collect_consumers(market: str, state: dict[str, Any],
                       direct: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Aggregate effective connections, deduplicated by region/via/file."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    def remember(region: Any, via: Any, file: Any) -> None:
        region_text = str(region or "global").strip() or "global"
        via_text = str(via or "").strip()
        file_text = str(file or "").strip()
        key = (region_text, via_text, file_text)
        if key in seen:
            return
        seen.add(key)
        out.append({"region": region_text, "via": via_text, "file": file_text})

    for item in _link_consumers(state, market):
        remember(item["region"], item["via"], item["file"])

    for item in direct:
        remember(item["region"], item["via"], item["file"])
    return out


def _markets_cache_key(context: dict[str, Any]) -> str:
    files: list[list[Any]] = []
    for _name, path in _component_entries(context):
        try:
            stat = path.stat()
            files.append([str(path), stat.st_size, stat.st_mtime_ns])
        except OSError:
            files.append([str(path), None, None])
    target_path = context.get("target_path")
    target_stat: list[Any] = []
    if isinstance(target_path, Path):
        try:
            stat = target_path.stat()
            target_stat = [str(target_path), stat.st_size, stat.st_mtime_ns]
        except OSError:
            target_stat = [str(target_path), None, None]
    payload = {
        "profile": context["profile_id"],
        "revision": scenario_config.revision(context["raw"]),
        "tree": hashlib.sha256(etree.tostring(context["resolved"])).hexdigest(),
        "files": files,
        "target": target_stat,
        "intent": provincial_integration.intent_from_meta(context["meta"]),
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _build_markets(context: dict[str, Any]) -> dict[str, Any]:
    pid = context["profile_id"]
    policy_files = _policy_like_components(context)
    scans: list[dict[str, Any]] = []
    component_sources, standard_declarations = _market_components(context)
    for path in policy_files:
        label = _logical_policy_display(path, pid)
        try:
            scan = provincial_carbon._scan_file(path, label)
        except (OSError, ValueError):
            continue
        scans.append(scan)

    # The merged state is authoritative for declarations and links: it applies
    # region/policy/link delete and last-definition-wins semantics across the
    # enabled components.  Raw per-file scans would resurrect overridden links.
    state = provincial_carbon._apply_state(scans)

    declared_map: dict[str, list[str]] = defaultdict(list)
    for policies in (state.get("policies") or {}).values():
        if not isinstance(policies, dict):
            continue
        for name, record in policies.items():
            source = str(record.get("source") or "").strip()
            if source and source not in declared_map[name]:
                declared_map[name].append(source)
    for name, source in standard_declarations:
        if name and source and source not in declared_map[name]:
            declared_map[name].append(source)

    find_path = _find_path_info(context)
    market_names: list[str] = []
    seen_markets: set[str] = set()

    def add_market(name: Any) -> None:
        text = str(name or "").strip()
        if text and text not in seen_markets:
            seen_markets.add(text)
            market_names.append(text)

    for policies in (state.get("policies") or {}).values():
        for policy in policies:
            add_market(policy)
    for name, _source in standard_declarations:
        add_market(name)
    for links in (state.get("links") or {}).values():
        for link in links.values():
            if not isinstance(link, dict) or link.get("invalid"):
                continue
            add_market(link.get("linked_policy"))
            add_market(link.get("policy"))

    if find_path["enabled"]:
        add_market(find_path["market"])
    # Every GCAM-China model has the built-in CO2 market, even when no policy
    # file declares it.  Keep it as a candidate, but only return it when some
    # active input actually names/consumes it (or it is the target market).
    add_market(_BUILTIN_CO2)

    markets_tuple = tuple(sorted(seen_markets))
    direct_evidence: dict[str, list[dict[str, str]]] = defaultdict(list)
    for path, deletes, later_deletes in component_sources:
        try:
            index = _direct_consumer_index(path, markets_tuple, deletes, later_deletes)
        except OSError:
            continue
        if not any(index.values()):
            continue
        label = _logical_policy_display(path, pid)
        for market in markets_tuple:
            for item in index.get(market) or []:
                direct_evidence[market].append({
                    "region": item["region"], "via": item["tag"], "file": label,
                })

    intent = provincial_integration.intent_from_meta(context["meta"])
    provincial_report: dict[str, Any] = {}
    try:
        provincial_report = provincial_integration.assess_config(
            context["resolved"],
            mode=intent.get("mode"),
            start_year=intent.get("start_year"),
            target_market=find_path["market"],
        )
    except (OSError, ValueError):
        provincial_report = {}
    province_codes = [str(code) for code in (provincial_report.get("province_codes") or [])]
    uncertain = {str(code) for code in (provincial_report.get("uncertain") or [])}
    provincial_applicable = bool(provincial_report.get("applicable")) and find_path["market"] == _CO2_LTG

    items: list[dict[str, Any]] = []
    for market in market_names:
        consumers = _collect_consumers(market, state, direct_evidence.get(market, []))
        consumer_regions = _dedupe([item["region"] for item in consumers if item.get("region")])
        consumer_set = set(consumer_regions)
        if market == _CO2_LTG and provincial_applicable:
            # linked_regions is the complete global connection list.  Province
            # classification only labels the province subset; a USA consumer
            # must never disappear just because the profile has AH/BJ scope.
            linked_regions = consumer_regions
            uncertain_provinces = [code for code in province_codes if code in uncertain]
            province_consumers = [code for code in province_codes if code in consumer_set]
            unlinked = [
                code for code in province_codes
                if code not in consumer_set and code not in uncertain
            ]
            not_applicable: list[str] = []
            if not province_consumers:
                status = "unlinked"
            elif unlinked or uncertain_provinces:
                status = "partial"
            else:
                status = "linked"
        else:
            linked_regions = consumer_regions
            unlinked = []
            not_applicable = list(province_codes)
            uncertain_provinces = []
            status = "linked" if consumers else "unlinked"
        declared = list(declared_map.get(market) or [])
        if market == _BUILTIN_CO2 and not consumers and not declared and find_path["market"] != _BUILTIN_CO2:
            continue
        items.append({
            "name": market,
            "declared_in": declared,
            "consumers": consumers,
            "linked_regions": linked_regions,
            "unlinked_provinces": unlinked,
            "not_applicable_provinces": not_applicable,
            "status": status,
            "uncertain_provinces": uncertain_provinces,
        })
    return {"items": items}


def list_markets(profile_id: str) -> dict[str, Any]:
    context = _profile_context(profile_id)
    key = _markets_cache_key(context)
    with _CACHE_LOCK:
        cached = _MARKETS_CACHE.get(key)
        if cached is not None:
            _MARKETS_CACHE.move_to_end(key)
            return copy.deepcopy(cached)
    result = _build_markets(context)
    with _CACHE_LOCK:
        _MARKETS_CACHE[key] = copy.deepcopy(result)
        _MARKETS_CACHE.move_to_end(key)
        while len(_MARKETS_CACHE) > _MARKETS_CACHE_LIMIT:
            _MARKETS_CACHE.popitem(last=False)
    return result
