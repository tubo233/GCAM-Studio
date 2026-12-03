"""Read-only policy catalogue, policy series and carbon-market connection view.

The B5 endpoints share provincial policy state and applicability with the
run checks. The market inventory additionally folds standards and direct
consumer witnesses in resolved component load order. Its byte filters only
skip files with no possible evidence. Positive evidence always comes from
XML parsing and is cached as compact facts by canonical source path and stat.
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
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, NamedTuple

from lxml import etree

from .. import config as app_config
from ..config import PATHS
from . import (
    policy_market_index as pm_index,
    preflight,
    profiles,
    provincial_carbon,
    provincial_integration,
    scenario_config,
)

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
    "negative_emissions_budget": "负排放预算",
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
_MARKETS_CACHE_LIMIT = 64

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
_MARKETS_CACHE: OrderedDict[str, dict[str, Any]] = OrderedDict()
# node tag, name and year for each element on the path from the root
_XmlPath = tuple[tuple[str, str, str], ...]
_POLICY_TOKENS = (b"policy",)
_DELETE_ATTRIBUTE = re.compile(rb"[ \t\r\n]delete[ \t\r\n]*=")
_DIRECT_TAGS = (_BUILTIN_CO2, *sorted(preflight.DIRECT_GAS_CONSUMER_TAGS),
                *sorted(preflight.DIRECT_PRICE_CONSUMER_TAGS))
_POLICY_CONTAINERS = _POLICY_DECL_TAGS | {_LINK_TAG}
_CACHE_LOCK = threading.RLock()
_MARKET_BUILD_LOCK = threading.Lock()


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


def _is_negative_budget(*names: Any) -> bool:
    """Recognise the released negative-emissions-budget policy names.

    The global file calls the portfolio standard ``negative_emiss_budget`` and
    the China file uses the same name under a ``negative_emissions_budget``
    file stem.  This is a structural portfolio standard, not a CO2 price or
    cap, so it must stay out of B11's carbon-policy gate.
    """
    return any(_NEGATIVE_BUDGET.search(str(name or "")) for name in names)


# Missing units are filled only where this GCAM-China release has an
# auditable fixed convention.  Shipped policy inputs are the primary evidence:
# ``input/policy/2025_target_finder.xml`` declares ``<price-unit>1990$/tC`` and
# ``<output-unit>MtC`` for CO2 / CO2_LTG linked policies, and
# ``input/policy/global_uct.xml`` repeats ``1990$/tC`` / ``MTC`` for CO2.
# The same target finder links ``CO2_NearTerm`` to gas ``CO2`` and declares
# ``1990$/tC`` / ``MtC`` for that linked market (lines 5-12 for USA, repeated
# per region).  A recorded run extracts ``USACO2_NearTerm`` with
# ``good_or_fuel=CO2_NearTerm``, ``price_unit=1990$/tC`` and
# ``demand_unit=MTC``:
# ``output/target-price-check-5f075b63-.../evidence/D2_prov_pos100_nt_own/
# markets_co2.csv``.
# The shipped gcamdata source fixes CO2 accounting in MtC as well:
# ``input/gcamdata/R/zemissions_L102.nonco2_ceds_R_S_Y.R`` converts CO2
# emissions from MtCO2 to MTC, and ``zemissions_L201.en_nonco2.R`` labels
# CO2_FUG emissions ``MTC`` (``CONV_C_CO2 = 44/12`` in ``constants.R``).
# Only names this release actually links to those units receive a default:
# built-in ``CO2``, ``CO2_LTG`` and the target-finder-linked ``CO2_NearTerm``.
# ``CO2_CN`` and ``CO2_RW`` are the remaining exact aliases.  The shipped
# ``input/policy/globalUCT_price_adj_1_CN.xml`` declares each alias once
# (market China / global) and then links the built-in ``CO2`` market to it with
# ``<price-unit>1990$/tC</price-unit>`` and ``<output-unit>MtC</output-unit>``;
# the caps written for the same aliases in
# ``input/policy/carbon_cap_net_zero_2060_CN.xml`` therefore carry MtC.  Only
# the cap kind is filled for those two exact names: that file states no price
# unit of its own, so their tax view stays unknown and no other kind is
# assumed.  An explicit point or policy unit always wins over these defaults.
# Name substrings are not evidence: ``NonCO2`` is an aggregate, ``CO2e-*`` is
# an equivalent, and any other custom ``CO2_*`` market has no verifiable gas
# or unit binding.  Those stay null, as do renewable standards, links and
# unknown markets.
_CO2_UNIT_MARKETS = frozenset({_BUILTIN_CO2, _CO2_LTG})
_CO2_FIXED_UNITS = {"tax": "1990$/tC", "cap": "MTC"}
_NEAR_TERM_MARKET = "CO2_NearTerm"
_NEAR_TERM_FIXED_UNITS = {"tax": "1990$/tC", "cap": "MTC"}
_LINKED_CAP_ALIASES = frozenset({"CO2_CN", "CO2_RW"})


def _default_unit(market: str, kind: str) -> str | None:
    if market == _NEAR_TERM_MARKET:
        return _NEAR_TERM_FIXED_UNITS.get(kind)
    if kind == "cap" and market in _LINKED_CAP_ALIASES:
        return _CO2_FIXED_UNITS["cap"]
    if market not in _CO2_UNIT_MARKETS:
        return None
    return _CO2_FIXED_UNITS.get(kind)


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


_XML_ENCODING = re.compile(rb"encoding\s*=\s*(['\"])([^'\"]+)\1")
_NEGATIVE_BUDGET = re.compile(r"negative[-_ ]?emiss(?:ions)?[-_ ]?budget", re.I)


def _plain_xml_bytes(data: mmap.mmap) -> bool:
    """Only UTF-8/ASCII markup can be excluded by the byte probes below."""
    head = data[:256].removeprefix(b"\xef\xbb\xbf")
    if b"\x00" in head or head[:4] == b"\x4c\x6f\xa7\x94":  # EBCDIC
        return False
    if head.startswith(b"<?xml") and head[5:6] in (b" ", b"\t", b"\r", b"\n"):
        end = head.find(b"?>")
        if end < 0:
            return False
        encoding = _XML_ENCODING.search(head[:end])
        if encoding and encoding[2].lower() not in (b"utf-8", b"us-ascii", b"ascii"):
            return False
    return True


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
    # A real CO2 tax/cap declaration outranks a mixed portfolio entry, and a
    # pure negative-emissions-budget portfolio must not be reported as a
    # renewable quota.  The parser supplies these flags per declaration; the
    # B11 gate leaves them unset and keeps its declaration-local behaviour.
    preferred = str(flags.get("preferred_kind") or "")
    if preferred:
        return preferred
    if flags.get("negative_budget"):
        return "negative_emissions_budget"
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
    carbon_kinds: list[str] = []
    negative_budget = False
    non_budget_policy = False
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

    def _group_points(raw: dict[int, dict[str, Any]], defaults: Iterable[str | None],
                      *, market: str, kind: str
                      ) -> "OrderedDict[str | None, dict[int, int | float]]":
        """Group points by their effective unit, preserving first-seen order.

        A point's own unit wins.  Otherwise the policy default appropriate to
        that kind is used (price-unit for taxes, output-unit for caps).  A
        generic ``unit`` is only a last fallback.  When the XML says nothing,
        only the auditable built-in CO2 / CO2_LTG convention and the verified
        cap aliases fill the gap; everything else is genuinely unknown and
        stays ``None`` (JSON null).
        """
        default_list = [str(value).strip() for value in defaults if str(value or "").strip()]
        grouped: "OrderedDict[str | None, dict[int, int | float]]" = OrderedDict()
        for year, entry in raw.items():
            unit = (str(entry.get("unit") or "").strip()
                    or (default_list[0] if default_list else None)
                    or _default_unit(market, kind))
            grouped.setdefault(unit, {})[year] = entry["value"]
        return grouped

    def finish_policy(policy: dict[str, Any]) -> None:
        nonlocal negative_budget, non_budget_policy
        tag = policy["tag"]
        region = (policy.get("region") or "global").strip() or "global"
        add_region(region)
        if tag == "ghgpolicy":
            flags["has_ghgpolicy"] = True
            non_budget_policy = True
            name = (policy.get("name") or "").strip()
            if not name:
                return
            declarations.append(name)
            policy_names.append(name)
            gas = _gas_for(name)
            tax_points: dict[int, dict[str, Any]] = policy["points"].get("tax", {})
            cap_points: dict[int, dict[str, Any]] = policy["points"].get("cap", {})
            decl_kind = _detect_policy_type(
                "", path.name,
                {"has_ghgpolicy": True, "has_fixed_tax": bool(tax_points),
                 "has_constraint": bool(cap_points)},
                [name],
            )
            if decl_kind in ("net_zero", "carbon_tax", "emission_cap"):
                carbon_kinds.append(decl_kind)
            if tax_points:
                add_market(name, "tax", name)
                for unit, points in _group_points(
                    tax_points, (policy.get("price_unit"), policy.get("unit")),
                    market=name, kind="tax",
                ).items():
                    add_points(name, region, "tax", unit, points)
            if cap_points:
                add_market(name, "cap", name)
                for unit, points in _group_points(
                    cap_points, (policy.get("output_unit"), policy.get("unit")),
                    market=name, kind="cap",
                ).items():
                    add_points(name, region, "cap", unit, points)
            if not tax_points and not cap_points:
                add_market(name, "declaration", name)
        elif tag == _LINK_TAG:
            flags["has_linked"] = True
            non_budget_policy = True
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
            if _is_negative_budget(name, path.name):
                negative_budget = True
            else:
                non_budget_policy = True
            if not name:
                return
            declarations.append(name)
            policy_names.append(name)
            add_market(name, "standard", name)
            points: dict[int, dict[str, Any]] = policy["points"].get("cap", {})
            if points:
                for unit, grouped in _group_points(
                    points, (policy.get("output_unit"), policy.get("unit")),
                    market=name, kind="standard",
                ).items():
                    add_points(name, region, "standard", unit, grouped)

    def apply_preferred() -> None:
        for kind in ("net_zero", "carbon_tax", "emission_cap"):
            if kind in carbon_kinds:
                flags["preferred_kind"] = kind
                return
        if negative_budget and not non_budget_policy:
            flags["negative_budget"] = True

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
        apply_preferred()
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
    apply_preferred()
    meta["type"] = _detect_policy_type(root_tag, path.name, flags, policy_names)
    return meta


def _parse_policy_cached(path: Path) -> dict[str, Any]:
    return pm_index.get_section(path, "catalogue", _parse_policy_file)


def clear_cache() -> None:
    """Drop in-process policy/market caches (tests and explicit refresh)."""
    with _CACHE_LOCK:
        _MARKETS_CACHE.clear()
    pm_index.clear_memory_cache()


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
        if path.is_relative_to(base):
            return path.relative_to(base)
    resolved = _resolved(path)
    for base in roots:
        canonical_base = _resolved(base)
        if resolved.is_relative_to(canonical_base):
            return resolved.relative_to(canonical_base)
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


def _target_market_cached(target_path: Path) -> str:
    meta = _parse_policy_cached(target_path)
    if str(meta.get("root") or "") != "policy-target-runner":
        return ""
    return str(meta.get("target_market") or "").strip() or _BUILTIN_CO2


def _find_path_info(context: dict[str, Any]) -> dict[str, Any]:
    target_path = context.get("target_path")
    market = ""
    if isinstance(target_path, Path) and target_path.is_file():
        market = _target_market_cached(target_path)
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


def _policy_discovery(path: Path, key: pm_index.FileKey | None = None) -> dict[str, Any]:
    return pm_index.get_section(path, "policy_probe", _scan_policy_presence, key=key, copy_result=False)


def _looks_like_policy(path: Path, key: pm_index.FileKey | None = None) -> bool:
    return _policy_discovery(path, key)["present"]


def _scan_policy_presence(path: Path) -> dict[str, Any]:
    """Find declarations anywhere with tag-filtered XML events.

    The catalogue also recognizes small region-only overrides per 69bcd41.
    The market merge independently handles deletions at any depth and size.
    """
    present = False
    standards: dict[str, None] = {}
    try:
        with path.open("rb") as stream:
            try:
                with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    small_override = len(data) <= 1024 * 1024
                    plain = _plain_xml_bytes(data)
                    scan_standards = not plain or data.find(b"-standard") >= 0
                    possible_policy = not plain or scan_standards or any(data.find(token) >= 0 for token in _POLICY_TOKENS)
                    scan_region = small_override and (not plain or data.find(b"delete") >= 0)
            except (OSError, ValueError):
                possible_policy, scan_standards, scan_region = True, True, True
            if not (possible_policy or scan_region):
                return {"present": False, "standards": []}
            tags = _POLICY_NODE_TAGS | ({"region"} if scan_region else set())
            for event, node in etree.iterparse(
                stream, events=("start", "end"), tag=tuple("{*}" + tag for tag in tags),
                resolve_entities=False, no_network=True, huge_tree=True,
            ):
                if event == "end":
                    _clear_node(node)
                    continue
                tag = _local(node.tag)
                if tag != "region" or _is_delete(node):
                    present = True
                    if not scan_standards:
                        break
                if tag in _STANDARD_TAGS and (name := (node.get("name") or "").strip()):
                    standards[name] = None
    except (OSError, etree.XMLSyntaxError, ValueError):
        pass
    return {"present": present, "standards": list(standards)}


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


def _might_have_province_facts(path: Path) -> bool:
    """Cheap gate before the full provincial scanner touches a large input.

    A component can only affect province coverage through real policy elements,
    a socio-economic region list, or a target runner.  The policy probe is
    already persisted by file key; socio/target files are recognised by the
    same 256 KiB head and name hints ``provincial_carbon._scan_file`` uses.
    """
    if _is_policy_path(path) or _looks_like_policy(path):
        return True
    try:
        with path.open("rb") as stream:
            head = provincial_carbon._lower_head(stream.read(262_144))
    except OSError:
        return True
    if b"<policy-target-runner" in head:
        return True
    if b"demographics" in head or b"nationalaccountcontainer" in head:
        return True
    name = path.name.casefold()
    return (
        ("socio" in name or "demograph" in name or "population" in name)
        and ("china" in name or "chn" in name)
    )


def _province_facts(path: Path, key: pm_index.FileKey | None = None) -> dict[str, Any]:
    """Per-file socio/policy/target facts, shared across scenarios.

    The scan uses the file's own name as label: ``provincial_carbon._scan_file``
    only uses the label for name hints and error text, and the basename is the
    one part that is invariant across logical ids, overlays and
    parameter-cache materialisations.  Scenario labels are restored when the
    scan is assembled below, so ``declared_in`` never leaks another profile's
    path.
    """
    def compute(source: Path) -> dict[str, Any]:
        if not _might_have_province_facts(source):
            return {"socio": None, "target_tax_name": None, "events": [], "kinds": [], "error": ""}
        scan = provincial_carbon._scan_file(source, source.name)
        return {
            "socio": scan.get("socio"),
            "target_tax_name": scan.get("target_tax_name"),
            "events": scan.get("events") or [],
            "kinds": list(scan.get("kinds") or []),
            "error": str(scan.get("error") or ""),
        }

    return pm_index.get_section(path, "province", compute, key=key, copy_result=False)


def _province_scan_cached(path: Path, label: str, key: pm_index.FileKey) -> dict[str, Any]:
    facts = _province_facts(path, key)
    events = []
    for event in facts.get("events") or []:
        item = dict(event)
        item["source"] = label
        events.append(item)
    return {
        "path": str(path),
        "label": label,
        "socio": copy.deepcopy(facts.get("socio")),
        "target_tax_name": facts.get("target_tax_name"),
        "events": events,
        "error": str(facts.get("error") or ""),
        "kinds": list(facts.get("kinds") or []),
    }


def _assess_tree(context: dict[str, Any]):
    """Drop components whose own scan proves they cannot affect provinces.

    Provincial coverage only reads socio region lists and policy/link/target
    declarations.  Non-policy, non-socio components contribute nothing, so the
    unchanged :func:`provincial_integration.assess_config` can run on a reduced
    tree without changing province codes, uncertainty or link semantics.
    """
    relevant: set[str] = set()
    total = 0
    for _name, path in _component_entries(context):
        total += 1
        facts = _province_facts(path)
        kinds = {str(kind) for kind in facts.get("kinds") or []}
        if facts.get("socio") or facts.get("target_tax_name") or kinds & {"policy", "socio", "target"}:
            relevant.add(pm_index.canonical_path(path))
    if len(relevant) >= total:
        return context["resolved"]
    tree = copy.deepcopy(context["resolved"])
    for node in list(tree.findall("./ScenarioComponents/Value")):
        text = (node.text or "").strip()
        if not text:
            continue
        if pm_index.canonical_path(Path(text)) not in relevant:
            parent = node.getparent()
            if parent is not None:
                parent.remove(node)
    return tree


def _xml_identity(node: etree._Element) -> tuple[str, str, str]:
    year = (node.get("year") or "").strip()
    number = _as_int(year)
    return (_local(node.tag), (node.get("name") or "").strip(),
            str(number) if number is not None else year)


def _identity_path(nodes: list[etree._Element]) -> _XmlPath:
    return tuple(map(_xml_identity, nodes))


def _path_nodes(node: etree._Element) -> list[etree._Element]:
    return [*reversed(list(node.iterancestors())), node]


def _matching_prefixes(identity: _XmlPath, paths):
    for depth in range(1, len(identity) + 1):
        prefix = identity[:depth]
        if prefix in paths:
            yield prefix


def _before(left: list[etree._Element], right: list[etree._Element]) -> bool:
    # Matching identities can have several definitions on the very same
    # source line. Compare the first diverging XML siblings, not line numbers.
    for a, b in zip(left, right):
        if a != b:
            return any(a == sibling for sibling in b.itersiblings(preceding=True))
    return len(left) < len(right)


# The XML parser strips decoded names using str.strip(). The byte gate must
# include every valid UTF-8 whitespace character that operation can remove.
_NAME_PADDING = rb"(?:[ \t\r\n]|" + b"|".join(
    chr(cp).encode("utf-8") for cp in (
        0x85, 0xA0, 0x1680, *range(0x2000, 0x200B), 0x2028, 0x2029,
        0x202F, 0x205F, 0x3000,
    )
) + rb")*"


@lru_cache(maxsize=64)
def _consumer_probe(tag: str, names: tuple[str, ...]) -> re.Pattern:
    # Literal XML attribute tabs and line endings are normalized to spaces.
    space = rb"(?:[ \t\r\n]|\r\n)"
    alternatives = b"|".join(space.join(re.escape(piece.encode("utf-8")) for piece in name.split(" "))
                             for name in names)
    literal = _NAME_PADDING + b"(?:" + alternatives + b")" + _NAME_PADDING
    # Character references may encode any part of the name. An attribute
    # containing them remains a candidate for the XML parser.
    double = b'"(?:' + literal + b'"|[^"<]*&)'
    single = b"'(?:" + literal + b"'|[^'<]*&)"
    values = b"(?:" + double + b"|" + single + b")"
    # If name is the first attribute in the common spelling, match it
    # directly. XML cannot contain a second unqualified name attribute.
    first = b" name=" + values
    other = rb"""(?! name=(?:"[^"<]*"|'[^'<]*'))[^<]*?[ \t\r\n]name[ \t\r\n]*=[ \t\r\n]*""" + values
    return re.compile(b"<" + tag.encode("ascii") + rb"(?=[ \t\r\n/>])(?:" + first + b"|" + other + b")")


def _possible_consumers(data: mmap.mmap, markets: tuple[str, ...]) -> tuple[str, ...]:
    tags = []
    for tag in _DIRECT_TAGS:
        names = markets if tag != _BUILTIN_CO2 else (_BUILTIN_CO2,)
        token = tag.encode("ascii")
        start = data.find(b"<" + token)
        if start >= 0 and (
            _consumer_probe(tag, names).search(data, start) or data.find(b"<!DOCTYPE") >= 0
        ):
            tags.append(tag)
        elif data.find(b":" + token) >= 0:
            tags.append(tag)
    return tuple(tags)


def _direct_blocks(node: etree._Element):
    """Partition ordinary scenario/world containers in document order."""
    pending = [iter((node,))]
    while pending:
        block = next(pending[-1], None)
        if block is None:
            pending.pop()
        elif _local(block.tag) in {"scenario", "world"}:
            pending.append(iter(block))
        else:
            yield block


class _MarketXml(NamedTuple):
    root: etree._Element | None
    has_edits: bool
    has_standards: bool
    tags: tuple[str, ...]


def _read_market_xml(path: Path, markets: tuple[str, ...]) -> _MarketXml:
    try:
        try:
            with path.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                plain = _plain_xml_bytes(data)
                has_edits = not plain or (data.find(b"delete") >= 0 and (
                    _DELETE_ATTRIBUTE.search(data) is not None or data.find(b"<!DOCTYPE") >= 0
                ))
                has_standards = not plain or data.find(b"-standard") >= 0
                tags = _possible_consumers(data, markets) if plain else _DIRECT_TAGS
        except (OSError, ValueError):
            has_edits, has_standards, tags = True, True, _DIRECT_TAGS
        if not (has_edits or has_standards or tags):
            return _MarketXml(None, False, False, ())
        # Passing the source by path keeps libxml2 file I/O in native code.
        root = etree.parse(str(path), etree.XMLParser(
            resolve_entities=False, no_network=True, huge_tree=True,
            remove_blank_text=True, remove_comments=True, remove_pis=True,
        )).getroot()
    except (OSError, etree.XMLSyntaxError, ValueError):
        return _MarketXml(None, False, False, ())

    return _MarketXml(root, has_edits, has_standards, tags)


def _scan_market_facts(path: Path, markets: tuple[str, ...], later_deletes: set[_XmlPath], *,
                       prepared: _MarketXml | None = None) -> dict[str, Any]:
    """Collect edits and the first surviving witness per market/region/tag."""
    facts: dict[str, Any] = {"deletes": [], "standards": [], "markets": list(markets),
                            "blocked": [], "witnesses": {}}
    root, has_edits, has_standards, tags = prepared if prepared is not None else _read_market_xml(path, markets)
    if root is None:
        return facts

    deletes: dict[_XmlPath, list[etree._Element]] = {}
    if has_edits:
        for node in root.xpath("descendant-or-self::*[@delete]"):
            if _is_delete(node) and not any(_is_delete(p) for p in node.iterancestors()):
                nodes = _path_nodes(node)
                deletes[_identity_path(nodes)] = nodes
    facts["deletes"] = [list(map(list, identity)) for identity in deletes]

    def deleted_later_in_file(identity, nodes):
        return any(_before(nodes, deletes[prefix]) for prefix in _matching_prefixes(identity, deletes))

    if has_standards:
        for node in root.iter(*("{*}" + tag for tag in _STANDARD_TAGS)):
            nodes = _path_nodes(node)
            if any(_is_delete(p) for p in nodes):
                continue
            identity = _identity_path(nodes)
            if identity[-1][1] and not deleted_later_in_file(identity, nodes):
                facts["standards"].append(list(map(list, identity)))

    seen: set[tuple[str, str, str]] = set()
    blocked: set[_XmlPath] = set()
    # lxml filters element types natively. Reuse the region and declaration
    # context on shared parent chains instead of walking them for every leaf.
    scopes: OrderedDict[etree._Element, tuple[str, bool]] = OrderedDict()

    def scope(node):
        fresh = []
        value = "", False
        while node is not None:
            cached = scopes.get(node)
            if cached is not None:
                value = cached
                break
            fresh.append(node)
            node = node.getparent()
        for ancestor in reversed(fresh):
            tag = _local(ancestor.tag)
            region, excluded = value
            if tag == "region":
                region = (ancestor.get("name") or "").strip() or region
            excluded = excluded or tag in _POLICY_CONTAINERS or (has_edits and _is_delete(ancestor))
            value = region, excluded
            scopes[ancestor] = value
            if len(scopes) > 512:
                scopes.popitem(last=False)
        return value

    wanted = set(markets)
    native_tags = tuple("{*}" + tag for tag in tags)
    blocks = _direct_blocks(root) if tags == (_BUILTIN_CO2,) else (root,)
    for block in blocks if tags else ():
        # When the XML parser verifies a named region with no nested region,
        # every CO2 leaf here belongs to the same group. Later duplicates
        # cannot change its order once the first surviving witness is found.
        single_group = (
            tags == (_BUILTIN_CO2,)
            and _local(block.tag) == "region"
            and bool((block.get("name") or "").strip())
            and next(block.iterdescendants("{*}region"), None) is None
        )
        if single_group and later_deletes:
            blocker = next(_matching_prefixes(_identity_path(_path_nodes(block)), later_deletes), None)
            if blocker is not None:
                blocked.add(blocker)
                continue
        for node in block.iter(*native_tags):
            name = (node.get("name") or "").strip()
            if name not in wanted:
                continue
            tag = _local(node.tag)
            if tag == _BUILTIN_CO2 and name != _BUILTIN_CO2:
                continue
            region, excluded = scope(node.getparent())
            region = region or "global"
            group = name, region, tag
            if group in seen and single_group:
                break
            if excluded or group in seen or (has_edits and _is_delete(node)):
                continue
            nodes = _path_nodes(node)
            identity = _identity_path(nodes)
            if deleted_later_in_file(identity, nodes):
                continue
            blocker = next(_matching_prefixes(identity, later_deletes), None)
            if blocker is not None:
                blocked.add(blocker)
                continue
            seen.add(group)
            facts["witnesses"].setdefault(name, []).append([region, tag, list(map(list, identity))])
            if single_group:
                break
    facts["blocked"] = [list(map(list, identity)) for identity in sorted(blocked)]
    return facts


def _unpack_identity(items) -> _XmlPath:
    return tuple(map(tuple, items))


def _market_facts(path: Path, key: pm_index.FileKey, markets: tuple[str, ...],
                  later_deletes: set[_XmlPath], load) -> dict[str, Any]:
    def usable(facts):
        if not set(markets).issubset(facts["markets"]):
            return False
        # Old blockers keep earlier candidates excluded. If each saved first
        # witness survives, both membership and first-occurrence order agree.
        return all(_unpack_identity(key) in later_deletes for key in facts["blocked"]) and not any(
            next(_matching_prefixes(_unpack_identity(identity), later_deletes), None)
            for market in markets for _, _, identity in facts["witnesses"].get(market, ())
        )

    return pm_index.get_section(
        path, "market_facts", lambda source: _scan_market_facts(source, markets, later_deletes, prepared=load(key)),
        accept=usable, key=key, copy_result=False,
    )


@contextmanager
def _market_xml_inputs(sources, markets):
    """Overlap independent XML reads inside the request, with bounded memory.

    Only missing records need advance parsing. The caller still applies them
    in order, once the later tombstones are known. While a model job is active,
    stop scheduling ahead and let the ordinary single-file scan run instead.
    """
    # Schedule the next few large inputs. Small files and cache hits do not
    # need a worker. This cutoff affects scheduling only.
    large = ((path, key) for path, key in sources if key[1] >= 16 * 1024**2)
    queued: dict[pm_index.FileKey, Future[_MarketXml]] = {}
    scheduled: set[pm_index.FileKey] = set()
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="b5-market-xml") as pool:
        def fill():
            if pm_index.model_running():
                return
            while len(queued) < 3 and (source := next(large, None)) is not None:
                path, key = source
                if key not in scheduled and not pm_index.has_section(path, "market_facts", key):
                    scheduled.add(key)
                    queued[key] = pool.submit(_read_market_xml, path, markets)

        def load(key):
            future = queued.pop(key, None)
            if future is None:
                return None
            prepared = future.result()
            fill()
            return prepared

        fill()
        yield load


def _market_components(context: dict[str, Any], markets: tuple[str, ...], label):
    """Fold components in reverse so each scan sees the exact later tombstones."""
    sources = [(path, key) for path, key in reversed(context["input_files"]) if path.suffix.casefold() == ".xml"]
    indexed = []
    standards = []
    seen: set[_XmlPath] = set()
    later_deletes: set[_XmlPath] = set()
    with _market_xml_inputs(sources, markets) as load:
        for path, key in sources:
            facts = _market_facts(path, key, markets, later_deletes, load)
            indexed.append((path, facts))
            for packed in reversed(facts["standards"]):
                identity = _unpack_identity(packed)
                if identity not in seen and next(_matching_prefixes(identity, later_deletes), None) is None:
                    standards.append((identity[-1][1], label(path)))
                    seen.add(identity)
            later_deletes.update(map(_unpack_identity, facts["deletes"]))
    return indexed[::-1], standards[::-1]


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
    target_path = context.get("target_path")
    target_key = pm_index.file_key(target_path) if target_path else None
    manifest = {}
    files = []
    for _, path in _component_entries(context):
        if path not in manifest:
            manifest[path] = pm_index.file_key(path)
        files.append((path, manifest[path]))
    context["input_files"] = [
        (path, key) for path, key in files
        if key is not None and (target_key is None or key[0] != target_key[0])
    ]
    payload = {
        "profile": context["profile_id"],
        "data": str(PATHS.data),
        "root": str(PATHS.root),
        "revision": scenario_config.revision(context["raw"]),
        "tree": hashlib.sha256(etree.tostring(context["resolved"])).hexdigest(),
        "files": [(str(path), key) for path, key in files],
        "target": (str(target_path), target_key),
        "intent": provincial_integration.intent_from_meta(context["meta"]),
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _build_markets(context: dict[str, Any]) -> dict[str, Any]:
    pid = context["profile_id"]

    @lru_cache(maxsize=None)
    def label(path: Path) -> str:
        return _logical_policy_display(path, pid)

    scans: list[dict[str, Any]] = []
    possible_standards: set[str] = set()
    for path, key in context["input_files"]:
        discovery = _policy_discovery(path, key)
        possible_standards.update(discovery["standards"])
        if not (_is_policy_path(path) or discovery["present"]):
            continue
        try:
            scan = _province_scan_cached(path, label(path), key)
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
    standard_position = len(market_names)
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

    markets_tuple = tuple(sorted(seen_markets | possible_standards))
    component_sources, standard_declarations = _market_components(context, markets_tuple, label)
    standard_only = []
    for name, source in standard_declarations:
        if source not in declared_map[name]:
            declared_map[name].append(source)
        if name not in markets_tuple:
            standard_only.append(name)
    # Standards precede link/target/builtin discoveries in the public order,
    # even if a link also names the same market.
    market_names = _dedupe([
        *market_names[:standard_position], *(name for name, _ in standard_declarations),
        *market_names[standard_position:],
    ])
    if standard_only:
        markets_tuple = tuple(sorted(set(markets_tuple).union(standard_only)))
        component_sources, _ = _market_components(context, markets_tuple, label)

    direct_evidence: dict[str, list[dict[str, str]]] = defaultdict(list)
    for path, facts in component_sources:
        if not facts["witnesses"]:
            continue
        source = label(path)
        for market in markets_tuple:
            for region, tag, _identity in facts["witnesses"].get(market, ()):
                direct_evidence[market].append({"region": region, "via": tag, "file": source})

    intent = provincial_integration.intent_from_meta(context["meta"])
    provincial_report: dict[str, Any] = {}
    # Province classification is only consumed for a CO2_LTG find-path
    # scenario.  For every other profile the unchanged assess_config() gate
    # rejects the full tree without scanning, so no component facts are needed.
    assess_tree = (
        _assess_tree(context)
        if find_path["enabled"] and find_path["market"] == _CO2_LTG
        else context["resolved"]
    )
    try:
        provincial_report = provincial_integration.assess_config(
            assess_tree,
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
    # Coordinate cold requests before they start overlapping XML reads.
    with _MARKET_BUILD_LOCK:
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
