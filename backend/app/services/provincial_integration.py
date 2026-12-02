"""Profile-level intent and safe application for provincial CO2 coverage.

This module is the integration layer around :mod:`provincial_carbon`.  It keeps
two concerns out of the XML scanner itself:

* the per-Profile policy intent (custom/pilot reminder vs. the explicit
  nationwide-uniform provincial carbon-price assumption), stored in
  ``profile.json`` rather than in model XML; and
* an atomic "preview -> add to current scenario" path that only writes into the
  Profile overlay, never into the GCAM installation.

The generated policy is always an experimental candidate.  Static links are
not evidence that GCAM prices or abatement work, and this module never claims
that they do.
"""
from __future__ import annotations

import copy
import os
import re
from collections import defaultdict, deque
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from lxml import etree

from ..config import PATHS
from . import profiles, provincial_carbon, scenario_config

MODE_CUSTOM = "custom"
MODE_NATIONAL = "national_uniform"
DEFAULT_START_YEAR = 2025
INTENT_KEY = "provincial_coverage"
SCHEMA_VERSION = 1

MODE_LABELS = {
    MODE_CUSTOM: "自定义 / 试点（仅提醒，不强制 31 省）",
    MODE_NATIONAL: "全国统一省级能源CO2碳价（缺失阻止运行）",
}
_MODE_ALIASES = {
    "custom": MODE_CUSTOM,
    "pilot": MODE_CUSTOM,
    "自定义": MODE_CUSTOM,
    "试点": MODE_CUSTOM,
    "自定义 / 试点": MODE_CUSTOM,
    "national": MODE_NATIONAL,
    "national_uniform": MODE_NATIONAL,
    "uniform": MODE_NATIONAL,
    "全国统一": MODE_NATIONAL,
    "全国统一省级能源co2碳价": MODE_NATIONAL,
}
_TARGET_MARKET = provincial_carbon.CO2_LTG


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalise_mode(value: Any) -> str:
    text = str(value or "").strip()
    return _MODE_ALIASES.get(text.casefold(), _MODE_ALIASES.get(text, MODE_CUSTOM))


def valid_mode(value: Any) -> bool:
    text = str(value or "").strip()
    return bool(text) and (text.casefold() in _MODE_ALIASES or text in _MODE_ALIASES)


def _year(value: Any, default: int = DEFAULT_START_YEAR) -> int:
    try:
        year = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return year if 1975 <= year <= 2100 else default


def intent_from_meta(meta: Mapping[str, Any] | None) -> dict[str, Any]:
    raw = (meta or {}).get(INTENT_KEY)
    if not isinstance(raw, Mapping):
        raw = {}
    return {
        "mode": normalise_mode(raw.get("mode")),
        "start_year": _year(raw.get("start_year")),
        "schema": SCHEMA_VERSION,
        "updated_at": str(raw.get("updated_at") or ""),
    }


def get_intent(profile_id: str) -> dict[str, Any]:
    return intent_from_meta(profiles.load_profile(profile_id))


def save_intent(profile_id: str, *, mode: Any, start_year: Any = None) -> dict[str, Any]:
    meta = profiles.load_profile(profile_id)
    previous = intent_from_meta(meta)
    intent = {
        "mode": normalise_mode(mode),
        "start_year": _year(start_year, previous["start_year"]),
        "schema": SCHEMA_VERSION,
        "updated_at": _now(),
    }
    meta[INTENT_KEY] = intent
    profiles.save_profile(meta)
    return intent


# ---------------------------------------------------------------------------
# Reading an effective configuration
# ---------------------------------------------------------------------------


def _target_path(tree) -> Path | None:
    text = tree.findtext("./Files/Value[@name='policy-target-file']", "").strip()
    if not text:
        return None
    path = Path(os.path.expanduser(text))
    if not path.is_absolute():
        path = (PATHS.exe_dir / path).resolve()
    return path


def read_target_info(target_file: str | Path | None) -> dict[str, Any]:
    if not target_file:
        return {"path": "", "market": "", "first_tax_year": None, "exists": False}
    path = Path(os.path.expanduser(str(target_file)))
    result: dict[str, Any] = {
        "path": str(path),
        "market": "",
        "first_tax_year": None,
        "exists": path.is_file(),
    }
    if not path.is_file():
        return result
    try:
        root = etree.parse(
            str(path),
            etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True),
        ).getroot()
    except (OSError, etree.XMLSyntaxError):
        return result
    if root.tag != "policy-target-runner":
        return result
    result["market"] = (root.findtext("tax-name") or root.get("tax-name") or "CO2").strip() or "CO2"
    text = (root.findtext("first-tax-year") or "").strip()
    if text.isdigit():
        result["first_tax_year"] = int(text)
    return result


def quick_applicability(
    tree,
    info: Mapping[str, Any] | None = None,
    *,
    target_market: str | None = None,
) -> tuple[bool, str | None]:
    """Cheap gate used before the expensive provincial scan.

    The gate only looks at the already-required find-path settings and the
    effective component names.  The scanner remains the authority for the
    province list; a false negative here just means the coverage panel stays
    hidden for an unconventional file name.
    """
    info = info or scenario_config.summary(tree)
    if not info.get("find_path"):
        return False, "not_a_co2_ltg_find_path"
    if target_market is None:
        target = _target_path(tree)
        target_market = read_target_info(target).get("market", "") if target else ""
    if str(target_market or "").strip() != _TARGET_MARKET:
        return False, "not_a_co2_ltg_find_path"
    if not any("china" in str(name).casefold() and "socio" in str(name).casefold()
               for name in (info.get("socioeconomics") or [])):
        return False, "no_china_province_scope"
    if not _has_china_province_input(tree, info):
        return False, "no_china_province_scope"
    return True, None


def _components(tree) -> list[dict[str, Any]]:
    return [
        {"name": node.get("name", ""), "path": (node.text or "").strip()}
        for node in tree.findall("./ScenarioComponents/Value")
        if (node.text or "").strip()
    ]


@lru_cache(maxsize=64)
def _socio_has_provinces(path_text: str, size: int, mtime_ns: int) -> bool:
    """Cheap region-name scan: does this China socio file contain provinces?"""
    path = Path(path_text)
    count = 0
    try:
        for _event, elem in etree.iterparse(
            str(path), events=("start",), resolve_entities=False,
            no_network=True, huge_tree=True,
        ):
            if elem.tag != "region":
                continue
            name = (elem.get("name") or "").strip()
            if name and name.casefold() != provincial_carbon.CHINA.casefold() and re.fullmatch(r"[A-Za-z]{2}", name):
                return True
            count += 1
            if count > 500:
                break
    except (OSError, etree.XMLSyntaxError):
        return False
    return False


def _has_china_province_input(tree, info: Mapping[str, Any]) -> bool:
    names = {str(name).casefold() for name in (info.get("socioeconomics") or [])}
    for node in tree.findall("./ScenarioComponents/Value"):
        text = (node.text or "").strip()
        if not text:
            continue
        raw = Path(os.path.expanduser(text))
        candidates = [raw]
        if not raw.is_absolute():
            candidates = [
                (PATHS.exe_dir / raw).resolve(),
                (PATHS.baseline_xml / raw.name).resolve(),
            ]
        path = next((candidate for candidate in candidates if candidate.is_file()), candidates[0])
        label = path.name.casefold()
        if label not in names and not ("socio" in label and "china" in label):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if _socio_has_provinces(str(path), stat.st_size, stat.st_mtime_ns):
            return True
    return False


def _policy_start_years(report: Mapping[str, Any]) -> list[int]:
    years: set[int] = set()
    links = (report.get("policy_state") or {}).get("links") or {}
    for region_links in links.values():
        if not isinstance(region_links, Mapping):
            continue
        for link in region_links.values():
            if not isinstance(link, Mapping):
                continue
            if str(link.get("linked_policy") or "").strip() != _TARGET_MARKET:
                continue
            year = link.get("start_year")
            if isinstance(year, int) and 1975 <= year <= 2100:
                years.add(year)
    return sorted(years)


def start_year_options(report: Mapping[str, Any], first_tax_year: int | None) -> list[int]:
    """The years this target/policy can actually start in.

    ``first-tax-year`` is the research assumption; when it is present the
    generated links must use exactly that year.  A 2025-only model/link file
    therefore exposes only 2025 and the UI disables all other choices.
    """
    if first_tax_year:
        return [first_tax_year]
    years = _policy_start_years(report)
    return years or [2025, 2030, 2040]


def not_applicable(reason: str, mode: str, intent_year: int) -> dict[str, Any]:
    return {
        "applicable": False,
        "assessed": True,
        "reason": reason,
        "mode": normalise_mode(mode),
        "strict": normalise_mode(mode) == MODE_NATIONAL,
        "blocking": False,
        "target_year": intent_year,
        "start_year_options": [intent_year],
        "start_year_locked": True,
        "province_count": 0,
        "counts": {"expected": 0, "direct": 0, "indirect": 0, "covered": 0, "missing": 0, "uncertain": 0},
        "confirmed": [],
        "expected": [],
        "missing": [],
        "unknown": [],
        "direct": [],
        "indirect": [],
        "uncertain": [],
        "province_codes": [],
        "years": [intent_year],
        "source": None,
        "scope": {},
        "warnings": [],
        "notes": [],
        "experimental": True,
        "economic_validation": False,
        "static_analysis": True,
    }


def assess_config(
    tree,
    *,
    mode: Any = MODE_CUSTOM,
    start_year: Any = None,
    target_market: str | None = None,
    target_file: str | Path | None = None,
) -> dict[str, Any]:
    """Assess one already-resolved effective configuration tree."""
    intent_mode = normalise_mode(mode)
    requested = _year(start_year)
    info = scenario_config.summary(tree)
    target_path = target_file or _target_path(tree)
    target_info = read_target_info(target_path)
    if target_market is None:
        target_market = target_info.get("market", "")
    applicable, reason = quick_applicability(tree, info, target_market=target_market)
    if not applicable:
        # A caller that already knows the target file exists should still get a
        # precise reason when province scope is genuinely empty.
        if reason == "no_china_province_scope":
            report = provincial_carbon.assess(
                _components(tree), target_year=requested, find_path=True,
                target_file=target_path,
            )
            if report.get("applicable"):
                shaped = _shape(report, intent_mode, start_year_options(report, target_info.get("first_tax_year")))
                shaped["first_tax_year"] = target_info.get("first_tax_year")
                shaped["target_file"] = target_info.get("path") or ""
                return shaped
        return not_applicable(reason or "not_applicable", intent_mode, requested)

    report = provincial_carbon.assess(
        _components(tree),
        target_year=requested,
        find_path=True,
        target_file=target_path,
    )
    options = start_year_options(report, target_info.get("first_tax_year"))
    chosen = requested if requested in options else options[0]
    if chosen != requested:
        report = provincial_carbon.assess(
            _components(tree),
            target_year=chosen,
            find_path=True,
            target_file=target_path,
        )
    shaped = _shape(report, intent_mode, options)
    shaped["first_tax_year"] = target_info.get("first_tax_year")
    shaped["target_file"] = target_info.get("path") or ""
    return shaped


def _shape(report: Mapping[str, Any], mode: str, options: list[int]) -> dict[str, Any]:
    strict = normalise_mode(mode) == MODE_NATIONAL
    missing = list(report.get("missing") or [])
    counts = dict(report.get("counts") or {})
    target_year = int(report.get("target_year") or options[0])
    return {
        "applicable": bool(report.get("applicable")),
        "assessed": True,
        "reason": report.get("reason"),
        "mode": normalise_mode(mode),
        "mode_label": MODE_LABELS[normalise_mode(mode)],
        "strict": strict,
        "blocking": bool(strict and missing and report.get("applicable")),
        "target_year": target_year,
        "start_year_options": list(options),
        "start_year_locked": len(options) == 1,
        "province_count": len(report.get("province_codes") or []),
        "counts": counts,
        "confirmed": list(report.get("direct") or []),
        "expected": list(report.get("indirect") or []),
        "missing": missing,
        "unknown": list(report.get("uncertain") or []),
        "direct": list(report.get("direct") or []),
        "indirect": list(report.get("indirect") or []),
        "uncertain": list(report.get("uncertain") or []),
        "province_codes": list(report.get("province_codes") or []),
        "find_path": bool(report.get("find_path")),
        "target_tax_names": list(report.get("target_tax_names") or []),
        "years": [target_year],
        "source": report.get("province_source"),
        "scope": {
            "market": _TARGET_MARKET,
            "provinces": list(report.get("province_codes") or []),
            "target_year": target_year,
        },
        "warnings": list(report.get("warnings") or []),
        "notes": list(report.get("notes") or []),
        "missing_reasons": report.get("missing_reasons") or {},
        "uncertain_details": report.get("uncertain_details") or {},
        "direct_links": report.get("direct_links") or {},
        "indirect_paths": report.get("indirect_paths") or {},
        "policy_state": report.get("policy_state") or {},
        "input_files": report.get("input_files") or [],
        "experimental": True,
        "economic_validation": False,
        "static_analysis": True,
    }


def compact(result: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "applicable", "assessed", "reason", "mode", "mode_label", "strict",
        "blocking", "target_year", "start_year_options", "start_year_locked",
        "province_count", "counts", "confirmed", "expected", "missing",
        "unknown", "direct", "indirect", "uncertain", "province_codes",
        "find_path", "target_tax_names", "years", "source", "scope",
        "warnings", "notes", "experimental", "economic_validation",
        "static_analysis", "first_tax_year", "target_file",
    )
    return {key: copy.deepcopy(result.get(key)) for key in keys if key in result}


def coverage_issue(result: Mapping[str, Any]) -> dict[str, Any] | None:
    if not result.get("applicable"):
        return None
    counts = result.get("counts") or {}
    missing = list(result.get("missing") or [])
    unknown = list(result.get("unknown") or [])
    if missing:
        names = "、".join(missing[:12]) + ("…" if len(missing) > 12 else "")
        if result.get("strict"):
            return {
                "severity": "error",
                "code": "provincial_coverage_missing",
                "message": (
                    f"当前按“全国统一省级能源CO2碳价”研究假设运行，但 {len(result.get('province_codes') or [])} 个省级地区中"
                    f"有 {len(missing)} 个缺少可确认的 CO2 → CO2_LTG 政策连接：{names}。"
                    "请先在“政策覆盖范围”中预览并加入省级连接，或把模式改回“自定义 / 试点（仅提醒）”。"
                ),
                "detail": "静态诊断只确认 XML 连接，不验证价格传导或减排效果。",
                "certainty": "definite",
                "mode": result.get("mode"),
                "counts": counts,
                "missing": missing,
            }
        return {
            "severity": "warning",
            "code": "provincial_coverage_partial",
            "message": (
                f"政策覆盖为自定义 / 试点模式（仅提醒，不强制 31 省）："
                f"{len(result.get('province_codes') or [])} 个省级地区中有 {len(missing)} 个缺少 CO2 → CO2_LTG 连接：{names}。"
                "如目标是全国统一省级能源碳价，请在该面板中明确选择对应模式并生成连接；当前配置不会被阻止。"
            ),
            "detail": "仅静态 XML 检查，未验证模型响应。",
            "certainty": "uncertain",
            "mode": result.get("mode"),
            "counts": counts,
            "missing": missing,
        }
    if unknown:
        names = "、".join(unknown[:12]) + ("…" if len(unknown) > 12 else "")
        return {
            "severity": "warning",
            "code": "provincial_coverage_uncertain",
            "message": (
                f"省级覆盖诊断有 {len(unknown)} 个地区无法确认（{names}）。"
                "未知不等同于缺失，本次不阻止运行；请核对自定义政策语法。"
            ),
            "detail": "静态诊断无法确认这些地区的连接语义。",
            "certainty": "uncertain",
            "mode": result.get("mode"),
            "counts": counts,
            "unknown": unknown,
        }
    return None


class BlockingDetail(str):
    """A display-safe string that also exposes structured fields to callers.

    FastAPI serialises this as a normal string, so existing dialogs keep
    working; direct API callers can still use ``detail["code"]`` or
    ``detail["provincial_coverage"]`` for structured handling.
    """

    def __new__(cls, message: str, data: Mapping[str, Any]):
        value = str.__new__(cls, message)
        value._data = dict(data)
        return value

    def __getitem__(self, key):
        if isinstance(key, str) and key in self._data:
            return self._data[key]
        return str.__getitem__(self, key)

    def get(self, key: str, default: Any = None):
        return self._data.get(key, default)

    def __contains__(self, key):
        return key in self._data or str.__contains__(self, key)


def blocking_detail(result: Mapping[str, Any], action: str = "运行") -> BlockingDetail:
    counts = result.get("counts") or {}
    missing = list(result.get("missing") or [])
    message = (
        f"{action}被阻止：按“全国统一省级能源CO2碳价”假设，仍有 {len(missing)} 个省级地区"
        "缺少可确认的 CO2 → CO2_LTG 连接。请先预览并加入省级连接，或切换为自定义 / 试点提醒模式。"
    )
    return BlockingDetail(message, {
        "code": "provincial_coverage_missing",
        "message": message,
        "provincial_coverage": compact(result),
        "missing": missing,
        "counts": counts,
    })


# ---------------------------------------------------------------------------
# Safe generation and atomic application
# ---------------------------------------------------------------------------


def generate_plan(
    result: Mapping[str, Any],
    *,
    scenario_name: str | None = None,
) -> dict[str, Any]:
    """Build the additive XML fragment for the assessed missing provinces."""
    missing = [str(code) for code in (result.get("missing") or [])]
    if not result.get("applicable"):
        return {"xml": b"", "notes": ["当前配置不适用省级覆盖。"], "filename": "", "provinces": []}
    if not missing:
        return {"xml": b"", "notes": ["当前省级覆盖已完整，没有需要生成的地区。"], "filename": "", "provinces": []}
    year = int(result.get("target_year") or DEFAULT_START_YEAR)
    xml, notes = provincial_carbon.generate_link_xml(
        missing,
        year,
        report=result,
        include_near_term=True,
        include_long_term=True,
        long_term_start_year=year,
        scenario_name=scenario_name,
        return_notes=True,
    )
    root = etree.fromstring(xml, etree.XMLParser(resolve_entities=False, no_network=True))
    generated = [
        (region.get("name") or "").strip()
        for region in root.findall("./world/region")
        if (region.get("name") or "").strip()
    ]
    if not generated:
        notes = list(notes) + ["没有可安全生成的省级地区；未写入省级连接。"]
        return {
            "xml": b"",
            "notes": notes,
            "filename": "",
            "provinces": [],
            "skipped": missing,
            "validation": {"regions": 0, "fresh_links": 0, "notes": notes},
        }
    validation = validate_generated(xml, result)
    notes = list(notes) + list(validation.get("notes") or [])
    skipped = [code for code in missing if code not in generated]
    if skipped:
        notes.append(
            "以下地区未生成省级连接（已有用户自建声明/连接或现有结构限制）："
            + "、".join(skipped)
            + "；请人工核对后另行处理。"
        )
    return {
        "xml": xml,
        "notes": notes,
        "filename": f"provincial_co2_links_{year}.xml",
        "provinces": generated,
        "skipped": skipped,
        "validation": validation,
    }


def _direct_text(node, name: str) -> str:
    return (node.findtext(name) or "").strip()


def _flag_true(value: Any) -> bool:
    return str(value or "").strip().casefold() in {"1", "true", "yes", "y", "on"}


def _generated_link_error(code: str, link_name: str, message: str) -> ValueError:
    return ValueError(f"{code} 的 {link_name} {message}，拒绝应用结构不一致的省级连接。")


def _validate_generated_link(
    link,
    *,
    code: str,
    linked_policy: str,
    start_year: int,
) -> None:
    """Check one generated link against the verified C2 XML shape."""
    name = (link.get("name") or "").strip()
    if not name:
        raise ValueError(f"{code} 生成了没有 name 的 linked-ghg-policy。")
    if _direct_text(link, "policy-name") != provincial_carbon.CO2:
        raise _generated_link_error(code, name, "的 policy-name 不是 CO2")
    if _direct_text(link, "market") != code:
        raise _generated_link_error(code, name, f"的 market 不是本省 {code}")
    if _direct_text(link, "linked-policy") != linked_policy:
        raise _generated_link_error(code, name, f"未连接 {linked_policy}")
    if _direct_text(link, "price-unit") != "1990$/tC":
        raise _generated_link_error(code, name, "的 price-unit 不是 1990$/tC")
    if _direct_text(link, "output-unit") != "MtC":
        raise _generated_link_error(code, name, "的 output-unit 不是 MtC")
    if _direct_text(link, "start-year") != str(start_year):
        raise _generated_link_error(code, name, f"的 start-year 不是 {start_year}")
    for tag in ("price-adjust", "demand-adjust"):
        points = link.findall(tag)
        if not points:
            raise _generated_link_error(code, name, f"缺少 {tag}")
        point = points[0]
        if (point.text or "").strip() != "1":
            raise _generated_link_error(code, name, f"的 {tag} 不是 1")
        if not _flag_true(point.get("fillout")):
            raise _generated_link_error(code, name, f"的 {tag} 缺少 fillout=1")
        if (point.get("year") or "").strip() != "1975":
            raise _generated_link_error(code, name, f"的 {tag} year 不是 1975")


def validate_generated(xml: bytes, result: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Validate the verified two-parent/two-link structure of a generated fragment.

    A clean fragment contains only the China near-term and global long-term
    parent declarations; the province-local CO2 policy is created by the two
    ``linked-ghg-policy`` elements with ``policy-name=CO2`` and the province as
    ``market``.  It must never contain a third ``ghgpolicy name="CO2"``.

    Existing declarations/links in the effective scenario are accepted as
    alternatives because the generator deliberately never overwrites them.  A
    user-created local CO2 declaration is a conflict, not something this
    function may paper over.
    """
    root = etree.fromstring(xml, etree.XMLParser(resolve_entities=False, no_network=True))
    regions = root.findall(".//region")
    if not regions:
        raise ValueError("生成的省级政策没有包含任何地区。")
    state = (result or {}).get("policy_state") or {}
    existing_policies = state.get("policies") or {}
    existing_links = state.get("links") or {}
    target_year = int((result or {}).get("target_year") or 2025)
    notes: list[str] = []
    fresh = 0
    for region in regions:
        code = (region.get("name") or "").strip()
        if not code:
            continue
        declarations = {
            (node.get("name") or "").strip(): (node.findtext("market") or "").strip()
            for node in region.findall("ghgpolicy")
        }
        links = {
            (node.get("name") or "").strip(): node
            for node in region.findall("linked-ghg-policy")
        }
        old_policies = existing_policies.get(code) or {}
        old_links = existing_links.get(code) or {}

        if provincial_carbon.CO2 in declarations:
            raise ValueError(
                f"{code} 生成了不应存在的 ghgpolicy CO2；"
                "CO2 本省政策应由两条 linked-ghg-policy 的 policy-name=CO2 创建。"
            )
        if region.find(".//fixedTax") is not None:
            raise ValueError(
                f"{code} 生成了实验用 fixedTax；标准产品片段不应包含固定碳价。"
            )
        if isinstance(old_policies, Mapping) and provincial_carbon.CO2 in old_policies:
            raise ValueError(
                f"{code} 已有用户自建的 CO2 政策声明，拒绝自动生成同名连接。"
            )

        for name, expected_market in (
            (provincial_carbon.CO2_NEAR_TERM, "China"),
            (provincial_carbon.CO2_LTG, "global"),
        ):
            market = declarations.get(name)
            if market is None:
                old = old_policies.get(name) if isinstance(old_policies, Mapping) else None
                if old is None and isinstance(old_links, Mapping):
                    old = next(
                        (
                            link
                            for link in old_links.values()
                            if isinstance(link, Mapping)
                            and (link.get("policy") or "").strip() == name
                        ),
                        None,
                    )
                if old is None:
                    raise ValueError(
                        f"{code} 缺少 {name} 父市场声明，拒绝应用不完整的省级连接。"
                    )
                old_market = (
                    str(old.get("market") or "").strip()
                    if isinstance(old, Mapping) else str(old or "").strip()
                )
                if old_market and old_market != expected_market:
                    notes.append(
                        f"{code} 沿用已有 {name} 市场 {old_market}（标准为 {expected_market}），未覆盖。"
                    )
                continue
            if market != expected_market:
                raise ValueError(f"{code} 的 {name} 父市场不是 {expected_market}。")

        for link_name, linked_policy, start_year in (
            ("CO2_NearTerm_Link", provincial_carbon.CO2_NEAR_TERM, 1975),
            ("CO2_LongTerm_Link", provincial_carbon.CO2_LTG, target_year),
        ):
            link = links.get(link_name)
            if link is not None:
                _validate_generated_link(
                    link, code=code, linked_policy=linked_policy, start_year=start_year
                )
                fresh += 1
                continue
            old = old_links.get(link_name) if isinstance(old_links, Mapping) else None
            if not isinstance(old, Mapping):
                raise ValueError(
                    f"{code} 缺少 {link_name} 连接，拒绝应用不完整的省级连接。"
                )
            old_linked = str(old.get("linked_policy") or "").strip()
            old_policy = str(old.get("policy") or "").strip()
            old_market = str(old.get("market") or "").strip()
            if old_linked != linked_policy:
                notes.append(
                    f"{code} 已存在同名 {link_name} 但 linked-policy 不是 {linked_policy}，"
                    "未覆盖；该地区仍需人工核对。"
                )
            elif old_policy != provincial_carbon.CO2:
                notes.append(
                    f"{code} 已存在同名 {link_name} 但 policy-name 不是 CO2，"
                    "未覆盖；该地区仍需人工核对。"
                )
            elif old_market and old_market != code:
                notes.append(
                    f"{code} 已存在同名 {link_name} 但 market 是 {old_market}，"
                    "未覆盖；该地区仍需人工核对。"
                )
            else:
                notes.append(f"{code} 已有同名 {link_name} 被保留，未覆盖。")
    return {"regions": len(regions), "fresh_links": fresh, "notes": notes}


def _policy_filename(pid: str, year: int, xml: bytes) -> tuple[str, Path, bool]:
    """Pick a non-conflicting overlay name. Never overwrite a user file."""
    base = f"provincial_co2_links_{year}.xml"
    for index in range(1, 100):
        name = base if index == 1 else f"provincial_co2_links_{year}_{index}.xml"
        path = profiles.overlay_path(pid, "policy", name)
        if path.exists():
            try:
                if path.read_bytes() == xml:
                    return name, path, True
            except OSError:
                pass
            continue
        # A same-named file in the installation policy directory is the user's
        # file too; do not shadow it with a different generated body.
        model_file = PATHS.policy_dir / name
        if model_file.is_file():
            try:
                if model_file.read_bytes() != xml:
                    continue
            except OSError:
                continue
        return name, path, False
    raise ValueError("无法为省级连接分配不冲突的覆盖文件名。")


def _component_value(filename: str) -> str:
    return f"../input/policy/{filename}"


def _component_matches(value: str, filename: str) -> bool:
    norm = (value or "").replace("\\", "/")
    return norm.rsplit("/", 1)[-1].casefold() == filename.casefold()


def _serialize(root) -> bytes:
    return etree.tostring(root.getroottree(), encoding="UTF-8", xml_declaration=True, pretty_print=True)


def _apply_draft_groups(root, draft: Mapping[str, Any] | None) -> None:
    """Apply the same editable groups the main config save endpoint accepts."""
    if not draft:
        return
    file_group = root.find("Files")
    for item in draft.get("files", []):
        if file_group is None:
            file_group = etree.SubElement(root, "Files")
        node = next((el for el in file_group.findall("Value") if el.get("name") == item.get("name")), None)
        if node is None:
            node = etree.SubElement(file_group, "Value", name=item.get("name", ""))
        node.text = item.get("value", "")
        for key, attr in (("write_output", "write-output"), ("append_scenario_name", "append-scenario-name")):
            if key in item:
                if item[key] != "":
                    node.set(attr, str(item[key]))
                else:
                    node.attrib.pop(attr, None)
    comps = root.find("./ScenarioComponents")
    if comps is None and draft.get("components"):
        comps = etree.SubElement(root, "ScenarioComponents")
    if comps is not None and "components" in draft:
        existing = comps.findall("Value")
        by_path = defaultdict(deque)
        for el in existing:
            by_path[el.text or ""].append(el)
        ordered = []
        for item in draft.get("components", []):
            value = item.get("value", "")
            el = copy.deepcopy(by_path[value].popleft()) if by_path[value] else etree.Element("Value")
            el.set("name", item.get("name", ""))
            el.text = value
            ordered.append(el)
        for old, new in zip(existing, ordered):
            comps.replace(old, new)
        for old in existing[len(ordered):]:
            comps.remove(old)
        comps.extend(ordered[len(existing):])
    for tag, key in (("Strings", "strings"), ("Bools", "bools"), ("Ints", "ints"), ("Doubles", "doubles")):
        parent = root.find(f"./{tag}")
        if parent is None:
            parent = etree.SubElement(root, tag)
        for item in draft.get(key, []):
            for value in parent.findall("Value"):
                if value.get("name") == item.get("name"):
                    value.text = str(item.get("value", ""))
                    break
            else:
                etree.SubElement(parent, "Value", name=item.get("name")).text = str(item.get("value", ""))


def draft_config_root(profile_id: str, draft: Mapping[str, Any] | None) -> tuple[Any, str]:
    raw = (profiles.profile_dir(profile_id) / "config.xml").read_bytes()
    root = scenario_config.parse_config(raw)
    _apply_draft_groups(root, draft)
    return root, scenario_config.revision(raw)


def apply_plan(
    profile_id: str,
    draft: Mapping[str, Any] | None,
    *,
    xml: bytes,
    filename: str,
    year: int,
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """Atomically add one generated policy file and its component reference.

    The installation directory is never touched: the policy is written under
    ``Profile/overlay/policy`` and only ``Profile/config.xml`` changes.  If the
    config write fails (for example a concurrent edit won), a newly-created
    overlay file is removed again.
    """
    current_path = profiles.profile_dir(profile_id) / "config.xml"
    current_raw = current_path.read_bytes()
    current_revision = scenario_config.revision(current_raw)
    current_root = scenario_config.parse_config(current_raw)
    for value in current_root.findall("./ScenarioComponents/Value"):
        if _component_matches(value.text or "", filename):
            return {
                "applied": False,
                "reason": "already_present",
                "filename": filename,
                "revision": current_revision,
                "component": {"name": value.get("name", ""), "value": value.text or ""},
            }
    root, revision = draft_config_root(profile_id, draft)
    if expected_revision and expected_revision != revision:
        raise scenario_config.ConfigChanged("此配置已更新，请重新加载后再应用省级连接。")
    chosen, path, existed = _policy_filename(profile_id, year, xml)
    # A different name may have been selected because the preferred name was a
    # user file; append to the exact chosen name, not the preferred one.
    if chosen != filename:
        filename = chosen
    for value in current_root.findall("./ScenarioComponents/Value"):
        if _component_matches(value.text or "", filename):
            return {
                "applied": False,
                "reason": "already_present",
                "filename": filename,
                "revision": current_revision,
                "component": {"name": value.get("name", ""), "value": value.text or ""},
            }
    for value in root.findall("./ScenarioComponents/Value"):
        if _component_matches(value.text or "", filename):
            return {
                "applied": False,
                "reason": "already_in_draft",
                "filename": filename,
                "revision": revision,
                "component": {"name": value.get("name", ""), "value": value.text or ""},
            }
    created = False
    if not existed:
        path.parent.mkdir(parents=True, exist_ok=True)
        scenario_config.write_config(path, xml)
        created = True
    comps = root.find("./ScenarioComponents")
    if comps is None:
        comps = etree.SubElement(root, "ScenarioComponents")
    component = {
        "name": f"provincial_coverage_{year}",
        "value": _component_value(filename),
    }
    etree.SubElement(comps, "Value", name=component["name"]).text = component["value"]
    try:
        saved = _serialize(root)
        scenario_config.write_config(current_path, saved, expected_revision=revision)
    except Exception:
        if created:
            path.unlink(missing_ok=True)
        raise
    return {
        "applied": True,
        "filename": filename,
        "path": str(path),
        "component": component,
        "revision": scenario_config.revision(saved),
        "created": created,
    }
