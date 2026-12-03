"""Unified, cache-backed checks for the inputs a GCAM run will actually use.

The checks deliberately separate *definite* input errors from uncertainty.  A
preview built from a stale XML build, or from a scenario that still needs an R
build, can point out a problem but must not be treated as final evidence; the
final run configuration is checked again after every build and overlay has been
materialised.
"""
from __future__ import annotations

import copy
import hashlib
import json
import mmap
import re
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from lxml import etree

from .. import config as app_config
from ..config import PATHS
from . import ccs_policy_gate, ccs_storage, parameter_editor, profiles, provincial_integration, r_build, scenario_config

# The shipped GCAM-China v8.2 binary recognises exactly these XML inputs as
# price/gas consumers: ``CO2`` is the built-in CO2 input, ``Non-CO2`` is the
# generic named emissions input, and ``ctax-input`` is the direct carbon-tax
# price input.  ``ghg-input``/``policy-input`` are not supported aliases in
# this build; treating them as proof would confirm a connection GCAM cannot
# actually use, so they stay uncertain instead.
BUILTIN_CO2 = "CO2"
DIRECT_GAS_CONSUMER_TAGS = {"Non-CO2"}
DIRECT_PRICE_CONSUMER_TAGS = {"ctax-input"}
UNSUPPORTED_CONSUMER_TAGS = {"ghg-input", "policy-input"}
DECLARATION_TAGS = {"ghgpolicy", "policy-portfolio-standard"}
# Elements whose descendants are declarations, never direct consumers.
_POLICY_CONTAINER_TAGS = DECLARATION_TAGS | {
    "linked-ghg-policy", "renewable-portfolio-standard", "renewable-standard",
}
# Target-runner metadata and structural container names are not consumers of
# the market and must not create uncertainty on their own.
IGNORED_MENTION_TAGS = {"tax-name", "scenario", "region", "world", "linked-ghg-policy"}
INPUT_FILE_NAMES = ("xmlInputFileName", "policy-target-file", "GHGInputFileName")
# A single enormous CO2 component can contain millions of direct emission
# inputs.  Only a small diagnostic sample is retained; status is decided by
# the first real consumer, never by collecting every matching element.
MAX_SCAN_SAMPLES = 12
# Small policy/extension files are still inspected for unknown custom syntax;
# multi-megabyte sector data is not parsed once the fast built-in scan finds
# no supported direct consumer.
BUILTIN_CO2_GENERAL_SCAN_LIMIT = 8 * 1024 * 1024
_BUILTIN_CO2_TAG_RE = re.compile(rb"<CO2\b")
_BUILTIN_NAMED_CO2_RE = re.compile(
    rb"<(?:Non-CO2|ctax-input)\b[^>]*\bname\s*=\s*['\"]\s*CO2\s*['\"]"
)

_REPORT_CACHE: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_REPORT_CACHE_LOCK = threading.Lock()
_REPORT_CACHE_SIZE = 128


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_path(value: str) -> Path:
    path = Path((value or "").strip())
    if not path.is_absolute():
        path = (PATHS.exe_dir / path).resolve()
    return path


def _issue(severity: str, code: str, message: str, *, detail: str = "",
           file: str = "", certainty: str = "definite", **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "severity": severity,
        "code": code,
        "message": message,
        "detail": detail,
        "file": file,
        "certainty": certainty,
        "fixes": [],
    }
    item.update(extra)
    if not isinstance(item.get("fixes"), list):
        item["fixes"] = []
    return item


def _fix(label: str, view: str, **params: Any) -> dict[str, Any]:
    """One navigation target shown next to a preflight issue."""
    return {
        "label": label,
        "view": view,
        "params": {
            key: str(value)
            for key, value in params.items()
            if value not in (None, "")
        },
    }


def _policy_scenario_fixes(market: str) -> list[dict[str, Any]]:
    fixes: list[dict[str, Any]] = []
    market = (market or "").strip()
    if market:
        fixes.append(_fix("去连接碳市场", "policy", market=market))
    fixes.append(_fix("关闭目标搜索", "scenario", focus="find-path"))
    return fixes


def _ccs_storage_issue(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """One warning for the historical-exhaustion rows that warrant it.

    ``zero_capacity`` rows keep their status in ``ccs_storage.provinces`` but
    are filtered out here as well, so they can never leak into the message,
    detail, or any region list derived from it.
    """
    rows = [row for row in rows if row.get("risk") == "historical_exhaustion"]
    parts = [
        f"{row['region']} 当前可用 {row['available']} MtC，"
        f"不高于历史容量参考 {row['reference_available']} MtC"
        for row in rows
    ]
    message = (
        "省级陆上 CO2 封存容量提示：" + "；".join(parts) + "。"
        "该提示只把当前可用容量与一次真实 SSP3 路径的历史容量参考作比较，"
        "不代表实际逐期封存需求；容量高于参考值也不表示永不耗尽。"
    )
    detail = "；".join(f"{row['region']}={row['risk']}" for row in rows)
    return _issue(
        "warning", "ccs_storage_capacity_risk", message,
        detail=detail, certainty="uncertain",
    )


def _relative_to(path: Path, base: Path) -> str:
    try:
        return path.relative_to(base.resolve()).as_posix()
    except (OSError, ValueError):
        return ""


def _xml_editor_path(path: Path, path_context: dict[str, Any] | None, *,
                     profile_id: str | None) -> str:
    """Return a navigation path only when the editor opens the checked file."""
    reference = str(path)
    # The context supplies a logical name for aliased or materialized paths.
    # Also try deriving the name from the checked file itself.
    candidates = dict.fromkeys((
        _model_root_relative_path(reference, path_context),
        _model_root_relative_path(reference),
    ))
    for candidate in candidates:
        location = profiles.xml_editor_location(candidate)
        if location is None:
            continue
        try:
            if profile_id is None:
                editor_file = profiles.source_path(*location)
            else:
                editor_file, _ = profiles.resolve_file(profile_id, *location)
            if editor_file.is_file() and path.samefile(editor_file):
                return candidate
        except (OSError, ValueError):
            continue
    return ""


def _model_root_relative_path(path_text: str, path_context: dict[str, Any] | None = None) -> str:
    """Return a model-root-relative reference for the configuration view.

    This is intentionally broader than :func:`_xml_editor_path`: a main
    configuration may reference any ``input/*`` file, even one the generic XML
    editor cannot open.
    """
    raw = (path_text or "").strip()
    if not raw:
        return ""
    entry = _context_for_path(raw, path_context)
    if entry and entry.get("file"):
        raw = str(entry["file"])
    norm = raw.replace("\\", "/").removeprefix("./")
    path = Path(raw)
    if path.is_absolute() or path.drive or ":" in norm:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
    else:
        if norm.startswith("input/") and ".." not in Path(norm).parts:
            return norm
        try:
            resolved = (PATHS.exe_dir / norm).resolve()
        except OSError:
            return ""

    for base, prefix in (
        (PATHS.baseline_xml, "input/gcamdata/xml"),
        (PATHS.policy_dir, "input/policy"),
        (PATHS.extra_dir, "input/extra"),
    ):
        rel = _relative_to(resolved, base)
        if rel:
            return f"{prefix}/{rel}"

    rel = _relative_to(resolved, PATHS.root)
    if rel and rel.startswith("input/"):
        return rel

    alias = app_config.MODEL_ALIAS
    try:
        if alias.drive and resolved.drive.casefold() == alias.drive.casefold():
            alias_rel = resolved.relative_to(alias).as_posix()
            if alias_rel.startswith("input/"):
                return alias_rel
    except (OSError, ValueError):
        pass

    data_rel = _relative_to(resolved, PATHS.data)
    if data_rel:
        parts = data_rel.split("/")
        if len(parts) >= 5 and parts[0] == "profiles" and parts[2] == "overlay":
            prefix = {
                "xml": "input/gcamdata/xml",
                "policy": "input/policy",
                "extra": "input/extra",
                "gcamdata": "input/gcamdata",
            }.get(parts[3])
            if prefix:
                return f"{prefix}/{'/'.join(parts[4:])}"
        if len(parts) >= 6 and parts[0] == "profiles" and parts[2] == "parameter-cache":
            prefix = {"xml": "input/gcamdata/xml", "policy": "input/policy"}.get(parts[4])
            if prefix:
                return f"{prefix}/{'/'.join(parts[5:])}"
    return ""


def _context_for_path(path_text: str, path_context: dict[str, Any] | None) -> dict[str, Any]:
    if not path_context:
        return {}
    candidates = [str(path_text or ""), str(Path(str(path_text or "")))]
    try:
        candidates.append(str(Path(str(path_text or "")).resolve()))
    except OSError:
        pass
    for candidate in candidates:
        entry = path_context.get(candidate.casefold())
        if entry:
            return entry
    return {}


def _config_file_value(value: str) -> str:
    """Keep the configuration's own reference, never a host absolute path."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    norm = raw.replace("\\", "/")
    path = Path(raw)
    if path.is_absolute() or path.drive or ":" in norm:
        rel = _model_root_relative_path(raw)
        return f"../{rel}" if rel else ""
    if norm.startswith("/") or any(part == ".." for part in Path(norm).parts):
        try:
            resolved = (PATHS.exe_dir / norm).resolve()
        except OSError:
            return ""
        if not resolved.is_relative_to(PATHS.root.resolve()):
            return ""
    return norm


def _config_reference_for_path(path_text: str, path_context: dict[str, Any] | None = None) -> str:
    entry = _context_for_path(path_text, path_context)
    if entry:
        value = _config_file_value(str(entry.get("config") or ""))
        if value:
            return value
    rel = _model_root_relative_path(path_text, path_context)
    return f"../{rel}" if rel else ""


def _contains_target(data: mmap.mmap, target: str) -> bool:
    try:
        if data.find(target.encode("utf-8")) >= 0:
            return True
    except UnicodeEncodeError:
        return False
    # GCAM inputs are UTF-8.  Only pay for UTF-16 scans when the file actually
    # starts like a UTF-16 XML document.
    prefix = bytes(data[:4])
    if not prefix.startswith((b"\xff\xfe", b"\xfe\xff", b"<\x00", b"\x00<")):
        return False
    for encoding in ("utf-16-le", "utf-16-be"):
        try:
            if data.find(target.encode(encoding)) >= 0:
                return True
        except (UnicodeEncodeError, ValueError):
            continue
    return False


def _empty_scan(path_text: str) -> dict[str, Any]:
    return {
        "path": path_text,
        "status": "none",
        "evidence": [],
        "uncertain": [],
        "invalid": [],
        "declarations": [],
        "error": "",
        "evidence_count": 0,
        "uncertain_count": 0,
        "invalid_count": 0,
        "declarations_count": 0,
    }


def _append_sample(result: dict[str, Any], key: str, item: dict[str, Any],
                   max_samples: int | None = MAX_SCAN_SAMPLES) -> None:
    """Keep API payloads bounded even for a many-million-element input."""
    result[f"{key}_count"] += 1
    if max_samples is None or len(result[key]) < max_samples:
        result[key].append(item)


def _direct_consumer_kind(tag: str, name: str, market: str) -> str:
    """Return the GCAM-supported consumption kind for one XML element.

    ``CO2`` is a distinct built-in gas input and only consumes the built-in
    ``CO2`` market.  It must never be accepted as a connection for a custom
    market such as ``CO2_LTG``.  Named ``Non-CO2`` emissions and
    ``ctax-input`` prices consume the market whose name they carry.
    """
    if tag == BUILTIN_CO2:
        if market == BUILTIN_CO2 and name == BUILTIN_CO2:
            return "direct-gas"
        return ""
    if tag in DIRECT_GAS_CONSUMER_TAGS and name and name == market:
        return "direct-gas"
    if tag in DIRECT_PRICE_CONSUMER_TAGS and name and name == market:
        return "direct-price"
    return ""


def _inside_declaration(node) -> bool:
    parent = node.getparent()
    while parent is not None:
        if parent.tag in DECLARATION_TAGS:
            return True
        parent = parent.getparent()
    return False


def _region_name(node) -> str:
    parent = node.getparent()
    while parent is not None:
        if parent.tag == "region":
            name = (parent.get("name") or "").strip()
            if name:
                return name
        parent = parent.getparent()
    return ""


def _scan_builtin_co2_file(path_text: str, size: int,
                           max_samples: int | None = MAX_SCAN_SAMPLES) -> dict[str, Any]:
    """Fast path for the built-in CO2 market.

    Standard GCAM data contains millions of ``<CO2 name="CO2"/>`` emission
    inputs.  Parsing every one and recording it as "unknown" both hides the
    real connection and can turn a preview into a multi-minute scan with a
    huge payload.  A byte-level prefilter skips files without a relevant tag,
    then the first actual direct consumer is enough evidence.
    """
    result = _empty_scan(path_text)
    result["_candidate_tags"] = False
    path = Path(path_text)
    try:
        with path.open("rb") as stream:
            if not size:
                return result
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                has_tags = bool(_BUILTIN_CO2_TAG_RE.search(data) or
                                _BUILTIN_NAMED_CO2_RE.search(data))
                result["_candidate_tags"] = has_tags
                if not has_tags:
                    return result
    except OSError as exc:
        result.update(status="unreadable", error=str(exc),
                      uncertain=[{"file": path.name, "detail": f"文件无法读取：{exc}"}])
        result["uncertain_count"] = 1
        return result

    try:
        for _event, node in etree.iterparse(
            str(path), events=("end",), resolve_entities=False,
            no_network=True, huge_tree=True,
        ):
            if isinstance(node.tag, str):
                name = (node.get("name") or "").strip()
                kind = _direct_consumer_kind(node.tag, name, BUILTIN_CO2)
                if kind and not _inside_declaration(node):
                    region = _region_name(node) or "global"
                    _append_sample(result, "evidence", {
                        "file": path.name, "tag": node.tag,
                        "region": region, "kind": kind,
                        "detail": f"{region} 的内建 CO2 直接消费者 <{node.tag} name=\"{name}\">",
                    }, max_samples)
                    break
            parent = node.getparent()
            node.clear()
            if parent is not None:
                while node.getprevious() is not None:
                    del parent[0]
    except etree.XMLSyntaxError as exc:
        result.update(status="unparseable", error=str(exc),
                      uncertain=[{"file": path.name, "detail": f"含内建 CO2 输入但无法解析：{exc}"}])
        result["uncertain_count"] = 1
    except OSError as exc:
        result.update(status="unreadable", error=str(exc),
                      uncertain=[{"file": path.name, "detail": f"文件无法读取：{exc}"}])
        result["uncertain_count"] = 1
    else:
        if result["evidence"]:
            result["status"] = "consumed"
    return result


def _scan_target_file_general(path_text: str, size: int, target: str,
                              max_samples: int | None = MAX_SCAN_SAMPLES,
                              collect_all: bool = False) -> dict[str, Any]:
    """Find real consumers of a custom market in one input file.

    Only a ``<linked-policy>`` below a ``<region>`` (inside a
    ``<linked-ghg-policy>``), a GCAM-supported direct gas/tax input, or an
    explicit custom element is considered.  A bare ``<ghgpolicy>``
    declaration, XML comment, unrelated name/text, or an unsupported
    ``ghg-input`` alias is intentionally *not* evidence.  Unrecognised custom
    syntax is reported as uncertain instead of being treated as a failure.
    """
    result = _empty_scan(path_text)
    path = Path(path_text)
    try:
        with path.open("rb") as stream:
            if not size:
                return result
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                if not _contains_target(data, target):
                    return result
    except OSError as exc:
        result.update(status="unreadable", error=str(exc),
                      uncertain=[{"file": path.name, "detail": f"文件无法读取：{exc}"}])
        result["uncertain_count"] = 1
        return result

    stack: list[dict[str, Any]] = []
    try:
        events = etree.iterparse(
            str(path), events=("start", "end"), resolve_entities=False,
            no_network=True, huge_tree=True,
        )
        for event, node in events:
            if not isinstance(node.tag, str):
                continue
            if event == "start":
                parent = stack[-1] if stack else {"region": None, "linked": False, "declaration": False}
                frame = {
                    "region": parent.get("region"),
                    "linked": bool(parent.get("linked")),
                    "declaration": bool(parent.get("declaration")),
                }
                if node.tag == "region" and (node.get("name") or "").strip():
                    frame["region"] = node.get("name").strip()
                if node.tag == "linked-ghg-policy":
                    frame["linked"] = True
                if node.tag in DECLARATION_TAGS:
                    frame["declaration"] = True
                stack.append(frame)

                name = (node.get("name") or "").strip()
                matched = False
                if node.tag in DECLARATION_TAGS:
                    if name == target:
                        _append_sample(result, "declarations", {
                            "file": path.name, "tag": node.tag,
                            "detail": f"<{node.tag} name=\"{target}\"> 只是市场声明，不消费价格",
                        }, max_samples)
                else:
                    kind = _direct_consumer_kind(node.tag, name, target)
                    if kind and not frame["declaration"]:
                        region = frame["region"] or "global"
                        _append_sample(result, "evidence", {
                            "file": path.name, "tag": node.tag,
                            "region": region, "kind": kind,
                            "detail": f"{region} 的 <{node.tag} name=\"{target}\">",
                        }, max_samples)
                        matched = True
                    elif node.tag in UNSUPPORTED_CONSUMER_TAGS and name == target:
                        _append_sample(result, "uncertain", {
                            "file": path.name, "tag": node.tag,
                            "detail": f"<{node.tag} name=\"{target}\"> 不是 GCAM-China v8.2 支持的输入，用途无法确认",
                        }, max_samples)
                    elif not frame["declaration"] and node.tag not in IGNORED_MENTION_TAGS:
                        # Unknown tag carrying the target as an exact attribute
                        # value.  It may be a custom extension, so report it as
                        # uncertain rather than blocking a legitimate setup.
                        for attr, value in node.attrib.items():
                            if (value or "").strip() == target:
                                _append_sample(result, "uncertain", {
                                    "file": path.name, "tag": node.tag,
                                    "detail": f"<{node.tag} {attr}=\"{target}\"> 的用途无法确认",
                                }, max_samples)
                                break
                if matched and not collect_all:
                    node.clear()
                    break
            else:
                frame = stack.pop() if stack else {"region": None, "linked": False, "declaration": False}
                text = (node.text or "").strip()
                matched = False
                if text and not frame.get("declaration") and node.tag not in IGNORED_MENTION_TAGS:
                    if node.tag == "linked-policy" and text == target:
                        if frame.get("linked") and frame.get("region"):
                            _append_sample(result, "evidence", {
                                "file": path.name, "tag": "linked-policy",
                                "region": frame["region"], "kind": "linked-policy",
                                "detail": f"{frame['region']} 的 linked-ghg-policy -> {target}",
                            }, max_samples)
                            matched = True
                        elif frame.get("linked"):
                            _append_sample(result, "invalid", {
                                "file": path.name, "tag": "linked-policy",
                                "detail": f"linked-ghg-policy -> {target} 不在任何 region 下",
                            }, max_samples)
                        else:
                            _append_sample(result, "uncertain", {
                                "file": path.name, "tag": "linked-policy",
                                "detail": f"<linked-policy>{target}</linked-policy> 的上下文无法确认",
                            }, max_samples)
                    else:
                        kind = _direct_consumer_kind(node.tag, text, target)
                        if kind:
                            region = frame.get("region") or "global"
                            _append_sample(result, "evidence", {
                                "file": path.name, "tag": node.tag,
                                "region": region, "kind": kind,
                                "detail": f"{region} 的 <{node.tag}>{target}</{node.tag}>",
                            }, max_samples)
                            matched = True
                        elif text == target:
                            _append_sample(result, "uncertain", {
                                "file": path.name, "tag": node.tag,
                                "detail": f"<{node.tag}>{target}</{node.tag}> 的用途无法确认",
                            }, max_samples)
                parent = node.getparent()
                node.clear()
                if parent is not None:
                    while node.getprevious() is not None:
                        del parent[0]
                if matched and not collect_all:
                    break
    except etree.XMLSyntaxError as exc:
        result.update(status="unparseable", error=str(exc),
                      uncertain=[{"file": path.name, "detail": f"含目标市场但无法解析：{exc}"}])
        result["uncertain_count"] = 1
    except OSError as exc:
        result.update(status="unreadable", error=str(exc),
                      uncertain=[{"file": path.name, "detail": f"文件无法读取：{exc}"}])
        result["uncertain_count"] = 1
    else:
        if result["evidence"]:
            result["status"] = "consumed"
        elif result["uncertain"]:
            result["status"] = "uncertain"
        elif result["invalid"] or result["declarations"]:
            result["status"] = "missing"
    return result


@lru_cache(maxsize=8192)
def _scan_target_file(path_text: str, size: int, mtime_ns: int, target: str,
                      max_samples: int | None = MAX_SCAN_SAMPLES,
                      collect_all: bool = False) -> dict[str, Any]:
    """Dispatch to the built-in CO2 fast path or the general custom scanner."""
    if target == BUILTIN_CO2:
        result = _scan_builtin_co2_file(path_text, size, max_samples)
        has_candidates = result.pop("_candidate_tags", True)
        if result["status"] in ("consumed", "unreadable", "unparseable"):
            return result
        if not has_candidates and size > BUILTIN_CO2_GENERAL_SCAN_LIMIT:
            return result
        # Small files are still inspected for declarations and unknown custom
        # syntax; no supported direct consumer means the general scanner can
        # report why this file alone is not proof.
        return _scan_target_file_general(path_text, size, target, max_samples, collect_all)
    return _scan_target_file_general(path_text, size, target, max_samples, collect_all)


def scan_market_consumers(path: str | Path, market: str, *,
                          max_samples: int = 256) -> dict[str, Any]:
    """Public read-only scan used by the B5 market view.

    Unlike the preflight check, the UI wants every consumer region in a policy
    link file rather than only the first proof.  The result is complete for
    every region; the underlying scan is cached by the real file path, size and
    mtime, so repeated requests do not re-parse unchanged files.
    """
    path_obj = Path(path)
    stat = path_obj.stat()
    if market == BUILTIN_CO2:
        # The built-in CO2 fast path in ``_scan_target_file`` deliberately stops
        # at the first proof for run pre-checks.  The B5 view needs every region
        # in the file, so use the complete multi-market index here instead.
        complete = collect_direct_consumers(path_obj, (market,))
        result = _empty_scan(str(path_obj))
        result["evidence"] = list(complete.get(market) or [])
        result["evidence_count"] = len(result["evidence"])
        if result["evidence"]:
            result["status"] = "consumed"
            return result
        # Preserve the diagnostic status for unreadable/unparseable files.
        fallback = _scan_target_file(
            str(path_obj), stat.st_size, stat.st_mtime_ns, market,
            max_samples=max_samples, collect_all=True,
        )
        if fallback.get("status") in ("unreadable", "unparseable"):
            return fallback
        return result
    return copy.deepcopy(_scan_target_file(
        str(path_obj), stat.st_size, stat.st_mtime_ns, market,
        max_samples=None, collect_all=True,
    ))


def collect_direct_consumers(path: str | Path, markets: list[str] | tuple[str, ...], *,
                             accept_node: Callable[[etree._Element, int], bool] | None = None,
                             ) -> dict[str, list[dict[str, Any]]]:
    """Collect every direct-consumer region for several markets in one pass.

    This is intentionally separate from the preflight scanners: a run check
    stops at the first proof, while the B5 market inventory needs the complete
    region set.  No sample cap is applied to the region set, so thousands of
    duplicate elements in one region cannot hide another region later in the
    file.  Duplicate ``(market, region, tag)`` evidence is collapsed; the
    caller adds the file label. B5 can filter individual nodes by XML event
    position before collapsing that evidence.
    """
    names = list(dict.fromkeys(
        str(value or "").strip() for value in markets
        if str(value or "").strip()
    ))
    result: dict[str, list[dict[str, Any]]] = {name: [] for name in names}
    if not names:
        return result
    path_obj = Path(path)
    try:
        size = path_obj.stat().st_size
    except OSError:
        return result
    if not size:
        return result

    present: set[str] = set()
    try:
        with path_obj.open("rb") as stream:
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                if BUILTIN_CO2 in names and any(
                    _contains_target(data, token)
                    for token in ("<CO2", "<Non-CO2", "<ctax-input")
                ):
                    present.add(BUILTIN_CO2)
                for name in names:
                    if name != BUILTIN_CO2 and _contains_target(data, name):
                        present.add(name)
    except (OSError, ValueError):
        return result
    if not present:
        return result

    stack: list[dict[str, Any]] = []
    seen: dict[str, set[tuple[str, str]]] = {name: set() for name in present}
    try:
        for position, (event, node) in enumerate(etree.iterparse(
            str(path_obj), events=("start", "end"), resolve_entities=False,
            no_network=True, huge_tree=True,
        )):
            if not isinstance(node.tag, str):
                continue
            tag = node.tag.rsplit("}", 1)[-1]
            if event == "start":
                parent = stack[-1] if stack else {"region": "", "declaration": False}
                frame = {
                    "region": parent.get("region") or "",
                    "declaration": bool(parent.get("declaration")),
                }
                if tag == "region" and (node.get("name") or "").strip():
                    frame["region"] = node.get("name").strip()
                if tag in _POLICY_CONTAINER_TAGS:
                    frame["declaration"] = True
                stack.append(frame)
                if frame["declaration"]:
                    continue
                name = (node.get("name") or "").strip()
                hits: list[tuple[str, str]] = []
                if tag == BUILTIN_CO2:
                    if name == BUILTIN_CO2 and BUILTIN_CO2 in present:
                        hits.append((BUILTIN_CO2, "direct-gas"))
                elif tag in DIRECT_GAS_CONSUMER_TAGS:
                    if name in present:
                        hits.append((name, "direct-gas"))
                elif tag in DIRECT_PRICE_CONSUMER_TAGS:
                    if name in present:
                        hits.append((name, "direct-price"))
                region = frame["region"] or "global"
                for market, kind in hits:
                    dedupe_key = (region, tag)
                    if dedupe_key in seen[market]:
                        continue
                    if accept_node is not None and not accept_node(node, position):
                        continue
                    seen[market].add(dedupe_key)
                    result[market].append({
                        "file": path_obj.name,
                        "tag": tag,
                        "region": region,
                        "kind": kind,
                        "detail": f"{region} 的 <{tag} name=\"{name}\">",
                    })
            else:
                if stack:
                    stack.pop()
                parent = node.getparent()
                node.clear()
                if parent is not None:
                    while node.getprevious() is not None:
                        del parent[0]
    except (etree.XMLSyntaxError, OSError):
        return {name: [] for name in names}
    return result


def _resolve_active_inputs(profile_id: str, root, xml_dir: Path) -> tuple[Any, list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Rewrite the preview tree to the same overlay/edit files a run will use."""
    from .gcam_run import _resolve_component

    tree = copy.deepcopy(root)
    overrides = parameter_editor.edits(profile_id)
    warnings: list[dict[str, Any]] = []
    path_context: dict[str, dict[str, Any]] = {}

    def remember(original: str, source: Path, effective: Path, component: str) -> None:
        key = parameter_editor.file_key(original)
        entry = {"file": key, "config": original, "component": component}
        for path in (effective, source):
            try:
                path_context[str(path).casefold()] = entry
                path_context[str(path.resolve()).casefold()] = entry
            except OSError:
                path_context[str(path).casefold()] = entry

    def resolve(node, component: str) -> None:
        text = (node.text or "").strip()
        if not text:
            return
        try:
            key = parameter_editor.file_key(text)
            source = Path(_resolve_component(text, xml_dir, profile_id))
            effective = parameter_editor.effective_file(
                profile_id, key, source, overrides, warning_context=warnings,
            )
            node.text = str(effective)
            remember(text, source, effective, component)
        except (OSError, ValueError):
            # Leave the original value; evaluate_tree will report it as a
            # missing/invalid input together with the other problems.  Keep
            # the original reference so its fix target remains navigable.
            try:
                fallback = Path(text) if Path(text).is_absolute() else (PATHS.exe_dir / text).resolve()
                path_context[str(fallback).casefold()] = {
                    "file": parameter_editor.file_key(text),
                    "config": text,
                    "component": component,
                }
            except (OSError, ValueError):
                pass
            return

    for node in tree.findall("./ScenarioComponents/Value"):
        resolve(node, node.get("name", ""))
    for node in tree.findall("./Files/Value"):
        if node.get("name") in INPUT_FILE_NAMES:
            resolve(node, "")
    return tree, warnings, path_context


def _preview_source_label(has_data_overlay: bool) -> str:
    return "baseline+overlay" if has_data_overlay else "baseline"


def _source_for(profile_id: str, build: dict[str, Any] | None) -> dict[str, Any]:
    selected = build if build is not None else r_build.latest_build(profile_id)
    has_data_overlay = r_build.has_data_overlay(profile_id)
    if selected:
        stale = r_build.build_is_stale(profile_id, selected)
        status = selected.get("status")
        valid_status = status in (None, "success")
        if not stale and valid_status:
            return {
                "kind": "build",
                "build_id": selected.get("build_id", ""),
                "stale": False,
                "provisional": False,
                "reused_baseline": bool(selected.get("reused_baseline")),
                "xml_dir": str(selected.get("xml_dir", "")),
                "preview_source": "build",
                "data_overlay": has_data_overlay,
                "pending_build": False,
                "actual_build": "selected-build",
                "message": "使用当前有效构建的 XML 检查。",
            }
        # An old build is never the final evidence.  The real run will rebuild
        # from the current data and re-check the generated configuration, so
        # the preview deliberately falls back to the baseline XML plus the
        # Profile overlays instead of trusting the stale generated tree.
        return {
            "kind": "stale-build",
            "build_id": selected.get("build_id", ""),
            "stale": stale,
            "build_status": status or "",
            "provisional": True,
            "reused_baseline": True,
            "xml_dir": str(PATHS.baseline_xml),
            "preview_source": _preview_source_label(has_data_overlay),
            "data_overlay": has_data_overlay,
            "pending_build": True,
            "actual_build": "from-data" if has_data_overlay else "baseline-or-data",
            "prior_xml_dir": str(selected.get("xml_dir", "")),
            "message": (
                "所选 XML 构建已过期或不可用；预检改用基线 XML 与 Profile 覆盖预览（仅作提示），"
                "正式运行会按当前输入重新生成 XML，并以实际运行配置再次检查。"
            ),
        }
    return {
        "kind": "baseline",
        "build_id": "",
        "stale": False,
        "provisional": has_data_overlay,
        "reused_baseline": True,
        "xml_dir": str(PATHS.baseline_xml),
        "preview_source": _preview_source_label(has_data_overlay),
        "data_overlay": has_data_overlay,
        "pending_build": has_data_overlay,
        "actual_build": "from-data" if has_data_overlay else "baseline",
        "message": (
            "情景存在 CSV 覆盖但尚未生成 XML，当前按基线 XML 与 Profile 覆盖预览，仅作提示；正式运行会先重建 XML。"
            if has_data_overlay else
            "没有 CSV 覆盖，正式运行会直接复用基线 XML。"
        ),
    }


def _rebuild_source(profile_id: str, source: dict[str, Any]) -> dict[str, Any]:
    return dict(
        source,
        kind="rebuild-preview",
        provisional=True,
        reused_baseline=True,
        xml_dir=str(PATHS.baseline_xml),
        preview_source=_preview_source_label(bool(source.get("data_overlay"))),
        pending_build=True,
        actual_build="from-data",
        prior_xml_dir=str(source.get("xml_dir", "")),
        message=(
            "已请求强制重建 XML；预检按基线 XML 与 Profile 覆盖预览（仅作提示），"
            "正式运行会从当前数据重建，并以实际运行配置再次检查。"
        ),
    )


def _cache_key(profile_id: str, tree, source: dict[str, Any], resolved_paths: list[Path],
               extra_warnings: list[Any], fast_mode: bool, intent: dict[str, Any] | None = None,
               include_provincial: bool = False,
               path_context: dict[str, dict[str, Any]] | None = None) -> str:
    stats: list[list[Any]] = []
    for path in resolved_paths:
        try:
            stat = path.stat()
            stats.append([str(path), stat.st_size, stat.st_mtime_ns, stat.st_ino])
        except OSError:
            stats.append([str(path), None, None, None])
    edits_path = parameter_editor.edit_file(profile_id)
    try:
        edits = edits_path.read_bytes()
    except OSError:
        edits = b""
    payload = json.dumps(
        {
            "profile": profile_id,
            "root": str(PATHS.root.resolve()),
            "tree": hashlib.sha256(etree.tostring(tree)).hexdigest(),
            "source": source,
            "files": stats,
            "edits": hashlib.sha256(edits).hexdigest(),
            "extra": extra_warnings,
            "paths": path_context or {},
            "fast": fast_mode,
            "provincial": intent or {},
            "include_provincial": include_provincial,
        },
        ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _cache_get(key: str) -> dict[str, Any] | None:
    with _REPORT_CACHE_LOCK:
        report = _REPORT_CACHE.get(key)
        if report is None:
            return None
        _REPORT_CACHE.move_to_end(key)
        return copy.deepcopy(report)


def _cache_put(key: str, report: dict[str, Any]) -> None:
    with _REPORT_CACHE_LOCK:
        _REPORT_CACHE[key] = copy.deepcopy(report)
        _REPORT_CACHE.move_to_end(key)
        while len(_REPORT_CACHE) > _REPORT_CACHE_SIZE:
            _REPORT_CACHE.popitem(last=False)


def clear_cache() -> None:
    with _REPORT_CACHE_LOCK:
        _REPORT_CACHE.clear()
    _scan_target_file.cache_clear()
    ccs_storage.clear_cache()
    ccs_policy_gate.clear_cache()


def _candidate_files(components: list[tuple[str, Path]], target: Path | None) -> list[Path]:
    """Return enabled scenario components only.

    The target runner file is a parameter file, not a scenario component:
    links or market declarations written inside it do not prove that GCAM has
    an enabled consumer.  The same applies to any file selected only through
    ``Files/Value``.
    """
    seen: set[str] = set()
    out: list[Path] = []
    target_key = str(target.resolve()).casefold() if target else ""
    for _label, path in components:
        key = str(path.resolve()).casefold()
        if key == target_key or key in seen:
            continue
        seen.add(key)
        out.append(path)
    return out


def _check_target_consumption(tree, info, components: list[tuple[str, Path]],
                              target: Path | None, report_issues: list[dict[str, Any]],
                              path_context: dict[str, Any] | None = None, *,
                              editor_profile_id: str | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "not_required",
        "target": "",
        "target_kind": "",
        "evidence": [],
        "uncertain": [],
        "invalid": [],
        "declarations": [],
        "evidence_count": 0,
        "uncertain_count": 0,
        "invalid_count": 0,
        "declarations_count": 0,
        "searched_files": 0,
        "scanned_files": 0,
    }
    if not info.get("find_path"):
        return result

    target_text = tree.findtext("./Files/Value[@name='policy-target-file']", "").strip()
    if not target_text:
        report_issues.append(_issue(
            "error", "target_file_missing",
            "已启用政策目标搜索（find-path），但没有指定政策目标文件。请在情景编辑中选择目标文件。",
            fixes=[_fix("去选择政策目标文件", "scenario", focus="target-file")],
        ))
        return result
    target = target or _as_path(target_text)
    if not target.is_file():
        report_issues.append(_issue(
            "error", "target_file_missing",
            f"找不到政策目标文件：{target}。请检查当前 Profile 的模型配置。",
            file=str(target),
            fixes=[_fix("去检查政策目标文件", "scenario", focus="target-file")],
        ))
        return result

    market = "CO2"
    runner = None
    try:
        runner = scenario_config.read_xml(target).getroot()
    except ValueError as exc:
        fixes = [_fix("去检查政策目标文件", "scenario", focus="target-file")]
        xml_file = _xml_editor_path(target, path_context, profile_id=editor_profile_id)
        if xml_file:
            fixes.append(_fix("去查看 XML 源码", "xml", file=xml_file))
        report_issues.append(_issue(
            "error", "target_file_invalid", f"政策目标文件无法解析：{exc}", file=str(target),
            fixes=fixes,
        ))
        return result
    if runner.tag != "policy-target-runner":
        fixes = [_fix("去检查政策目标文件", "scenario", focus="target-file")]
        xml_file = _xml_editor_path(target, path_context, profile_id=editor_profile_id)
        if xml_file:
            fixes.append(_fix("去查看 XML 源码", "xml", file=xml_file))
        report_issues.append(_issue(
            "warning", "target_root_unexpected",
            f"{target.name} 的根节点不是标准的 policy-target-runner，请核对目标文件。",
            file=str(target),
            fixes=fixes,
        ))
    market = (runner.findtext("tax-name") or runner.get("tax-name") or "CO2").strip() or "CO2"
    result["target"] = market
    result["target_kind"] = "builtin-co2" if market == BUILTIN_CO2 else "custom"

    candidates = _candidate_files(components, target)
    result["searched_files"] = len(candidates)
    if market == BUILTIN_CO2:
        # Built-in CO2 inputs are ubiquitous in the smallest component files;
        # checking those first avoids opening a multi-hundred-MB sector file
        # when a small component already proves the connection.
        def _size(path: Path) -> int:
            try:
                return path.stat().st_size
            except OSError:
                return 0
        candidates = sorted(candidates, key=_size)
    for path in candidates:
        try:
            stat = path.stat()
        except OSError:
            continue
        if not path.is_file():
            continue
        result["scanned_files"] += 1
        scan = _scan_target_file(str(path), stat.st_size, stat.st_mtime_ns, market)
        result["evidence"].extend(scan["evidence"])
        result["uncertain"].extend(scan["uncertain"])
        result["invalid"].extend(scan["invalid"])
        result["declarations"].extend(scan["declarations"])
        for key in ("evidence", "uncertain", "invalid", "declarations"):
            result[f"{key}_count"] += scan[f"{key}_count"]
        # One real consumer is enough.  Continuing through standard GCAM
        # components (many gigabytes of CO2 emission inputs) is pure cost and
        # used to turn a valid built-in CO2 target into an "uncertain" flood.
        if scan["evidence"]:
            break

    # Keep API payloads and run manifests bounded; counts preserve the full
    # picture while the lists remain useful for diagnosis.
    for key in ("evidence", "uncertain", "invalid", "declarations"):
        result[key] = result[key][:MAX_SCAN_SAMPLES]

    if result["evidence"]:
        result["status"] = "consumed"
        return result
    if result["uncertain"]:
        result["status"] = "uncertain"
        detail = "；".join(item["detail"] for item in result["uncertain"][:4])
        report_issues.append(_issue(
            "warning", "carbon_price_uncertain",
            f"已启用政策目标搜索（find-path），目标市场为 {market}，但在最终启用的输入中发现了无法确认用途的“{market}”写法。"
            "为避免误拦合法自定义配置，本次不阻止运行；请核对这些写法是否真的形成了区域排放/价格连接。"
            f"发现位置：{detail}",
            detail=detail, certainty="uncertain",
            fixes=_policy_scenario_fixes(market),
        ))
        return result

    detail = ""
    if result["invalid"]:
        detail = "；".join(item["detail"] for item in result["invalid"][:4])
    result["status"] = "missing"
    if market == BUILTIN_CO2:
        expected = (
            "已启用组件中的真实内建 CO2 直接消费者（例如 <CO2 name=\"CO2\"/>、"
            "<Non-CO2 name=\"CO2\"/> 或 <ctax-input name=\"CO2\"/>）"
        )
    else:
        expected = (
            "region 下的 linked-ghg-policy 引用（linked-policy 指向该市场），"
            "或 <Non-CO2 name=\"...\"/>、<ctax-input name=\"...\"/> 等 GCAM 直接消费者"
        )
    report_issues.append(_issue(
        "error", "carbon_price_missing",
        f"已启用政策目标搜索（find-path），目标市场为 {market}，但最终启用的 scenario components 中没有真正消费该碳价的连接。"
        f"需要{expected}；仅有 ghgpolicy 声明、fixedTax、目标参数文件内容、注释或无关 name/text 不算连接。"
        "缺少连接时目标搜索无法改变排放，可能反复得到同一数值后失败。"
        "请在情景中启用包含区域碳市场连接的政策组件，或关闭 find-path。"
        + (f" 发现无效连接：{detail}" if detail else ""),
        detail=detail or "未发现任何该市场的引用",
        certainty="definite",
        target=market,
        fixes=_policy_scenario_fixes(market),
    ))
    return result


def _provincial_coverage(tree, info: dict[str, Any], target_market: str, *,
                         profile_id: str | None, intent: dict[str, Any] | None,
                         include_provincial: bool) -> dict[str, Any]:
    """Return a cheap hint, or a full assessment when it is needed.

    The full scan costs several seconds on a cold cache for a large China
    scenario.  It therefore runs automatically only in the explicit strict
    nationwide mode (where it decides whether /run and saves are blocked), or
    when a caller explicitly asks for the coverage preview.  Custom/pilot mode
    gets a cheap, non-blocking reminder on ordinary UI refreshes.
    """
    intent = intent or provincial_integration.intent_from_meta({})
    mode = provincial_integration.normalise_mode(intent.get("mode"))
    try:
        year = int(intent.get("start_year") or provincial_integration.DEFAULT_START_YEAR)
    except (TypeError, ValueError):
        year = provincial_integration.DEFAULT_START_YEAR
    applicable, reason = provincial_integration.quick_applicability(
        tree, info, target_market=target_market,
    )
    target_text = tree.findtext("./Files/Value[@name='policy-target-file']", "").strip()
    target_path = _as_path(target_text) if target_text else None
    target_info = provincial_integration.read_target_info(target_path)
    if not applicable:
        return provincial_integration.not_applicable(reason or "not_applicable", mode, year)
    if not include_provincial and mode != provincial_integration.MODE_NATIONAL:
        first_year = target_info.get("first_tax_year")
        coverage = provincial_integration.not_applicable(
            "pending_review", mode, first_year or year,
        )
        coverage.update(
            applicable=True,
            assessed=False,
            reason=None,
            review_required=True,
            first_tax_year=first_year,
            target_file=target_info.get("path") or "",
        )
        if not first_year:
            coverage.update(start_year_options=[2025, 2030, 2040], start_year_locked=False)
        return coverage
    try:
        result = provincial_integration.assess_config(
            tree, mode=mode, start_year=year, target_market=target_market,
        )
    except (OSError, ValueError, etree.XMLSyntaxError) as exc:
        coverage = provincial_integration.not_applicable("assessment_error", mode, year)
        coverage.update(applicable=True, assessed=True, reason="assessment_error",
                        warnings=[f"省级覆盖诊断无法完成：{exc}"])
        return coverage
    return provincial_integration.compact(result)


def evaluate_tree(tree, info: dict[str, Any] | None = None, *, source: dict[str, Any] | None = None,
                  provisional: bool = False, fast_mode: bool = False,
                  extra_warnings: list[Any] | None = None,
                  profile_id: str | None = None,
                  provincial_intent: dict[str, Any] | None = None,
                  include_provincial: bool = False,
                  path_context: dict[str, dict[str, Any]] | None = None,
                  editor_profile_id: str | None = None) -> dict[str, Any]:
    """Return a structured report for an already-resolved configuration tree."""
    info = info or scenario_config.summary(tree)
    editor_profile_id = editor_profile_id or profile_id
    if provincial_intent is None and profile_id:
        try:
            provincial_intent = provincial_integration.get_intent(profile_id)
        except (FileNotFoundError, ValueError):
            provincial_intent = None
    source = source or {
        "kind": "config", "build_id": "", "stale": False, "provisional": provisional,
        "reused_baseline": False, "xml_dir": "", "message": "",
    }
    provisional = bool(provisional or source.get("provisional"))
    issues: list[dict[str, Any]] = []

    components: list[tuple[str, Path]] = []
    for node in tree.findall("./ScenarioComponents/Value"):
        text = (node.text or "").strip()
        if text:
            components.append((node.get("name", ""), _as_path(text)))

    # B11 is a hint about the effective run inputs.  It is only computed for a
    # resolved profile/run tree (overlays and build mapping already applied);
    # a raw configuration preview may still reference baseline-relative names.
    ccs_storage_report: dict[str, Any] = {"status": "unavailable", "provinces": []}
    if profile_id or str(source.get("kind") or "") == "run-config":
        try:
            ccs_storage_report = ccs_storage.assess(
                path for _label, path in components
            )
        except Exception:
            # A capacity hint must never turn into a run blocker.
            ccs_storage_report = {"status": "partial", "provinces": []}

    modeltime_text = tree.findtext("./Files/Value[@name='xmlInputFileName']", "").strip()
    modeltime = _as_path(modeltime_text) if modeltime_text else None
    file_inputs: list[tuple[str, Path]] = []
    for name in ("xmlInputFileName", "GHGInputFileName"):
        text = tree.findtext(f"./Files/Value[@name='{name}']", "").strip()
        if text:
            file_inputs.append((name, _as_path(text)))
    if info.get("find_path"):
        text = tree.findtext("./Files/Value[@name='policy-target-file']", "").strip()
        if text:
            file_inputs.append(("policy-target-file", _as_path(text)))

    checked: set[str] = set()
    for label, path in components + file_inputs:
        key = str(path).casefold()
        if key in checked:
            continue
        checked.add(key)
        if not path.is_file():
            # The target file gets a more specific message below.
            if label == "policy-target-file" and info.get("find_path"):
                continue
            shown = label or "模型输入"
            entry = _context_for_path(str(path), path_context)
            component = str(entry.get("component") or "")
            if not component and label not in INPUT_FILE_NAMES:
                component = label
            params: dict[str, str] = {}
            if component:
                params["component"] = component
            config_file = _config_reference_for_path(str(path), path_context)
            if config_file:
                params["file"] = config_file
            issues.append(_issue(
                "error", "input_file_missing",
                f"找不到启用的模型输入（{shown}）：{path}。请核对当前 Profile 的配置。",
                file=str(path),
                fixes=[_fix("去检查配置组件", "config", **params)] if params else [],
            ))
            continue
        if label != "policy-target-file" and "policy" in [part.casefold() for part in path.parts] and path.suffix.casefold() == ".xml":
            try:
                policy_root = scenario_config.read_xml(path).getroot()
            except ValueError as exc:
                fixes = []
                xml_file = _xml_editor_path(path, path_context, profile_id=editor_profile_id)
                if xml_file:
                    fixes.append(_fix("去查看 XML 源码", "xml", file=xml_file))
                config_file = _config_reference_for_path(str(path), path_context)
                if config_file:
                    fixes.append(_fix("去检查配置文件与关联", "config", file=config_file))
                issues.append(_issue(
                    "warning", "policy_xml_invalid", str(exc), file=str(path),
                    certainty="uncertain",
                    fixes=fixes,
                ))
            else:
                if policy_root.tag != "scenario":
                    fixes = []
                    xml_file = _xml_editor_path(path, path_context, profile_id=editor_profile_id)
                    if xml_file:
                        fixes.append(_fix("去查看 XML 源码", "xml", file=xml_file))
                    config_file = _config_reference_for_path(str(path), path_context)
                    if config_file:
                        fixes.append(_fix("去检查配置文件与关联", "config", file=config_file))
                    issues.append(_issue(
                        "warning", "policy_root_unexpected",
                        f"{path.name} 的根节点不是 scenario。请核对文件用途。",
                        file=str(path),
                        fixes=fixes,
                    ))

    target_path = None
    if info.get("find_path"):
        target_text = tree.findtext("./Files/Value[@name='policy-target-file']", "").strip()
        if target_text:
            target_path = _as_path(target_text)
        consumption = _check_target_consumption(
            tree, info, components, target_path, issues, path_context,
            editor_profile_id=editor_profile_id,
        )
    else:
        consumption = {
            "status": "not_required", "target": "", "target_kind": "",
            "evidence": [], "uncertain": [], "invalid": [], "declarations": [],
            "searched_files": 0, "scanned_files": 0,
        }

    if info.get("find_path"):
        stop = info.get("stop_year", "")
        period = tree.findtext("./Ints/Value[@name='stop-period']", "").strip()
        end_year = None
        if modeltime and modeltime.is_file():
            try:
                end_year = scenario_config.read_xml(modeltime).findtext(".//modeltime/end-year")
            except ValueError:
                end_year = None
        if fast_mode or period.isdecimal() or (stop.isdecimal() and stop != end_year):
            issues.append(_issue(
                "warning", "find_path_full_horizon",
                f"目标搜索按模型完整时段运行至 {end_year or '模型末年'}。短期试跑可关闭政策目标搜索。",
                fixes=[_fix("去调整停止年", "scenario", focus="stop-year")],
            ))

    target_market = str(consumption.get("target", "") or "").strip()
    coverage = _provincial_coverage(
        tree, info, target_market,
        profile_id=profile_id, intent=provincial_intent,
        include_provincial=include_provincial,
    )
    if provisional and coverage.get("blocking"):
        # Old XML or a pending build cannot be final coverage evidence.  Keep
        # the finding visible for review, but do not hard-block a preview or
        # save; the final launch checks the materialised configuration again.
        coverage = dict(coverage)
        coverage["preview_blocking"] = True
        coverage["blocking"] = False
    if coverage.get("applicable"):
        if not coverage.get("assessed"):
            issues.append(_issue(
                "warning", "provincial_coverage_review",
                "检测到中国省级社会经济输入和 CO2_LTG 目标搜索。当前为自定义 / 试点模式："
                "仅提醒，不强制 31 省全部连接；请在“政策覆盖范围”面板检查已确认、预期、缺失与未知地区。"
                "该检查默认不在每次刷新时运行，避免拖慢界面。",
                certainty="uncertain",
                fixes=(
                    [_fix("去检查碳市场覆盖", "policy", market=target_market)]
                    if target_market else []
                ),
            ))
        else:
            issue = provincial_integration.coverage_issue(coverage)
            if issue:
                issue_fixes = (
                    [_fix("去检查碳市场覆盖", "policy", market=target_market)]
                    if target_market else []
                )
                issues.append(_issue(**issue, fixes=issue_fixes))
            elif coverage.get("reason") == "assessment_error":
                issues.append(_issue(
                    "warning", "provincial_coverage_assessment_error",
                    "省级覆盖诊断无法完成，本次不阻止运行；请查看面板后重试。",
                    detail="；".join(coverage.get("warnings") or []),
                    certainty="uncertain",
                ))

    # B11: zero-capacity provinces keep their own evidence in
    # ``ccs_storage.provinces`` but are never part of this warning.  A
    # historical-exhaustion hint is only raised when the scenario as a whole
    # enables a carbon policy; the judgement is scenario-level, never limited
    # to the regions that policy happens to cover.
    risk_rows = [
        row for row in ccs_storage_report.get("provinces") or []
        if row.get("risk") == "historical_exhaustion"
    ]
    if risk_rows:
        try:
            gate = ccs_policy_gate.assess(
                components, find_path=bool(info.get("find_path")),
            )
        except Exception:
            # An unreliable policy judgement keeps the hint; it still never
            # becomes a run blocker.
            gate_status = "uncertain"
        else:
            gate_status = str(gate.get("status") or "uncertain")
        if gate_status != "absent":
            issues.append(_ccs_storage_issue(risk_rows))

    for warning in extra_warnings or []:
        if isinstance(warning, dict):
            message = str(warning.get("message") or "")
            parameter_source = str(warning.get("source") or "").strip()
            query = str(warning.get("query") or "").strip()
            navigable = (
                bool(parameter_source)
                and not Path(parameter_source).is_absolute()
                and ":" not in parameter_source
            )
            fixes = (
                [_fix("去修改参数", "parameter", source=parameter_source, query=query)]
                if navigable else []
            )
            issues.append(_issue("warning", "parameter_edit_unmatched", message, fixes=fixes))
        else:
            issues.append(_issue("warning", "parameter_edit_unmatched", str(warning)))

    if provisional:
        issues.append(_issue(
            "warning", "source_provisional",
            source.get("message") or "当前输入源不是最终运行输入，仅作提示；正式运行会在重建后再次检查。",
            certainty="uncertain",
        ))

    errors = [item for item in issues if item["severity"] == "error"]
    warnings = [item for item in issues if item["severity"] == "warning"]
    status = "error" if errors else ("warning" if warnings else "ok")
    # A provincial coverage result computed from baseline/overlay or a stale
    # build is not final evidence either.  The real configuration is checked
    # again after the build; only that check may hard-block on coverage.
    hard_coverage_block = bool(coverage.get("blocking")) and not provisional
    report = {
        "ok": not errors,
        "blocking": (bool(errors) and not provisional) or hard_coverage_block,
        "status": status,
        "provisional": provisional,
        "errors": errors,
        "warnings": warnings,
        "issues": issues,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "error_messages": [item["message"] for item in errors],
        "warning_messages": [item["message"] for item in warnings],
        "find_path": bool(info.get("find_path")),
        "target_file": info.get("target_file", ""),
        "target_market": consumption.get("target", ""),
        "policy_consumption": consumption,
        "provincial_coverage": coverage,
        "ccs_storage": ccs_storage_report,
        "source": source,
        "checked_at": _now(),
        "cached": False,
    }
    return report


def resolve_active_tree(profile_id: str, *, build: dict[str, Any] | None = None,
                        draft=None, rebuild: bool = False) -> tuple[Any, dict[str, Any], list[Any]]:
    """Resolve a config tree to the exact overlays/effective files a check uses.

    Kept as a small public helper for the provincial preview/apply endpoints so
    they inspect the same effective inputs as the pre-check instead of
    re-implementing component resolution.
    """
    profiles.load_profile(profile_id)
    raw = (profiles.profile_dir(profile_id) / "config.xml").read_bytes()
    root = copy.deepcopy(draft) if draft is not None else scenario_config.parse_config(raw)
    source = _source_for(profile_id, build)
    if rebuild:
        source = _rebuild_source(profile_id, source)
    if draft is not None:
        source = dict(source, kind="draft", preview_of=source["kind"])
    xml_dir = Path(source["xml_dir"]) if source["xml_dir"] else PATHS.baseline_xml
    resolved, extra_warnings, _path_context = _resolve_active_inputs(profile_id, root, xml_dir)
    return resolved, source, extra_warnings


def check_profile(profile_id: str, *, build: dict[str, Any] | None = None,
                  draft=None, fast_mode: bool = False, rebuild: bool = False,
                  include_provincial: bool = False) -> dict[str, Any]:
    """Check a profile from disk (or a draft config tree) without starting a run."""
    meta = profiles.load_profile(profile_id)
    intent = provincial_integration.intent_from_meta(meta)
    raw = (profiles.profile_dir(profile_id) / "config.xml").read_bytes()
    revision = scenario_config.revision(raw)
    root = copy.deepcopy(draft) if draft is not None else scenario_config.parse_config(raw)
    source = _source_for(profile_id, build)
    if rebuild:
        source = _rebuild_source(profile_id, source)
    if draft is not None:
        source = dict(source, kind="draft", preview_of=source["kind"])
    xml_dir = Path(source["xml_dir"]) if source["xml_dir"] else PATHS.baseline_xml
    resolved, extra_warnings, path_context = _resolve_active_inputs(profile_id, root, xml_dir)
    info = scenario_config.summary(resolved)

    resolved_paths: list[Path] = []
    for node in resolved.findall("./ScenarioComponents/Value"):
        if (node.text or "").strip():
            resolved_paths.append(Path(node.text.strip()))
    for node in resolved.findall("./Files/Value"):
        if node.get("name") in INPUT_FILE_NAMES and (node.text or "").strip():
            resolved_paths.append(Path(node.text.strip()))
    key = _cache_key(
        profile_id, resolved, source, resolved_paths, extra_warnings, fast_mode,
        intent=intent, include_provincial=include_provincial, path_context=path_context,
    )
    cached = _cache_get(key)
    if cached is not None:
        cached.update(cached=True, revision=revision)
        return cached

    report = evaluate_tree(
        resolved, info, source=source, provisional=bool(source.get("provisional")),
        fast_mode=fast_mode, extra_warnings=extra_warnings, profile_id=profile_id,
        provincial_intent=intent, include_provincial=include_provincial,
        path_context=path_context,
    )
    report["revision"] = revision
    _cache_put(key, report)
    return report


def block_message(report: dict[str, Any], prefix: str = "运行前检查未通过，已阻止启动 R/GCAM：") -> str:
    messages = [item["message"] for item in report.get("errors", [])]
    if not messages:
        messages = report.get("error_messages") or ["输入预检未通过。"]
    return prefix + "\n" + "\n".join(f"- {message}" for message in messages)


def evaluate_config_file(path: str | Path, *, profile_id: str | None = None,
                         fast_mode: bool = False, extra_warnings: list[Any] | None = None,
                         source: dict[str, Any] | None = None,
                         path_context: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Check the exact generated configuration used to launch GCAM."""
    tree = etree.parse(str(path), etree.XMLParser(resolve_entities=False, no_network=True))
    tree_source = source or {
        "kind": "run-config", "build_id": "", "stale": False, "provisional": False,
        "reused_baseline": False, "xml_dir": "", "message": "使用本次真实运行的最终配置检查。",
    }
    intent = None
    if profile_id:
        try:
            intent = provincial_integration.get_intent(profile_id)
        except (FileNotFoundError, ValueError):
            intent = None
    return evaluate_tree(tree, None, source=tree_source, fast_mode=fast_mode,
                         extra_warnings=extra_warnings, profile_id=profile_id,
                         provincial_intent=intent, include_provincial=True,
                         path_context=path_context)
