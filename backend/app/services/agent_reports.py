"""Build and persist the evidence snapshot behind a local agent report."""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
import unicodedata
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import agent_assets

APPENDIX_TITLE = "数据来源与计算明细"
RESULTS_TITLE = "查证结果"
_ID = re.compile(r"[0-9a-f]{32}")
_EVIDENCE_ID = re.compile(r"E[0-9]{2,}")
_SOURCE_ID = re.compile(r"[A-Za-z0-9_-]+")
_TOKEN = re.compile(r"\{\{\s*(E[0-9]{2,})\.([a-z_]+)\s*\}\}")
_TOKEN_FIELDS = {
    "value",
    "year",
    "label",
    "unit",
    "original",
    "corrected",
    "original_value",
    "corrected_value",
    "scenario",
    "region",
    "sector",
    "formula",
    "basis",
    "run_id",
    "result_id",
    "source_file",
}
_BARE_NUMBER = re.compile(
    r"[\d%％‰]|[一二两三四五六七八九十百千万亿零〇壹贰叁肆伍陆柒捌玖拾佰仟]+\s*(?:倍|成|年|点|个|吨|元|度|个百分点)"
    r"|[一二两三四五六七八九十百千万亿零〇]+分之|[零一二两三四五六七八九十]+点[零一二三四五六七八九]+"
    r"|(?:约|超过|达到|增至|降至|增加|增长|上升|下降|减少|降低)[一二两三四五六七八九十百千万亿]+"
    r"|百分之|千分之|万分之|翻番|翻倍|减半|一半|过半|半数|双倍"
    r"|\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|dozen|hundred|thousand|million|billion|half|halved|double|doubled|triple|tripled|quarter|percent)\b",
    re.I,
)
_NO_DATA = re.compile(
    r"无数据|暂无|没有(?:任何)?(?:可用|相关)?(?:数据|结果|证据)|数据不足|缺乏数据|无法(?:确定|判断|计算)"
    r"|\b(?:no data|insufficient evidence|not available|cannot determine)\b",
    re.I,
)
_TARGET_CLAIM = re.compile(
    r"未?达标|不达标|已确认|目标确认|(?:达到|达成|实现|满足|完成|符合).{0,12}目标|目标.{0,12}(?:达到|达成|实现|满足|完成|确认|未达|失败)"
    r"|\b(?:target|goal)\b.{0,24}\b(?:met|achieved|satisfied|reached|failed|unmet|confirmed|compliant)\b"
    r"|\b(?:met|achieved|satisfied|reached|failed|unmet|confirmed)\b.{0,24}\b(?:target|goal)\b",
    re.I,
)
_DIRECTIONS = {
    1: re.compile(
        r"上升|升高|上涨|增加|增长|高[于出]|提升|扩大|增幅|升幅|涨幅|上行|正(?:增长|值|向)|(?:更高|超(?:过|出))"
        r"|\b(?:increas\w*|ris\w*|rose|grow\w*|grew|higher|above|greater|positive|exceed\w*|upward|gain\w*|surged?)\b",
        re.I,
    ),
    -1: re.compile(
        r"下降|降低|下跌|减少|下滑|低[于出]|减小|缩小|降幅|跌幅|回落|削减|缩减|下行|负(?:增长|值|向)|(?:更低|不足)"
        r"|\b(?:decreas\w*|fall\w*|fell|declin\w*|drop\w*|lower|below|less|negative|downward|reduc\w*|shrink\w*|shrunk)\b",
        re.I,
    ),
    0: re.compile(
        r"持平|不变|相等|相同|稳定|零变化|\b(?:unchanged|equal|stable|flat|no change)\b",
        re.I,
    ),
}
_NEGATION = re.compile(
    r"并非|不是|没有|并未|尚未|还未|不再|(?:未|不|无|非)(?=上升|升高|上涨|增加|增长|高|提升|扩大|下降|降低|下跌|减少|下滑|低|减小|缩小|回落|削减|缩减|持平|相等|相同|稳定)"
    r"|\b(?:not|never|no|nor|neither|cannot|didn't|doesn't|isn't|wasn't|aren't|weren't)\b",
    re.I,
)
_SIGNED_OPERATIONS = {
    "delta",
    "difference",
    "diff",
    "change",
    "absolute_change",
    "pct_change",
    "percent_change",
    "relative_change",
    "percentage_change",
    "gap",
    "compare",
}
_PERCENT_CHANGE_OPS = {"pct_change", "percent_change", "relative_change", "percentage_change"}
_DIFFERENCE_OPS = {"delta", "difference", "diff", "change", "absolute_change", "gap", "compare"}
_FAILURE_STATUSES = {"failure", "failed", "error", "no_data", "unavailable", "unsupported", "blocked"}
_INACTIVE_RUN_STATUSES = {"running", "queued", "cancelled", "interrupted", "dry-run", "failed"}
_ACHIEVED_STATUSES = {"achieved", "1", "confirmed", "target_confirmed"}
_ACHIEVED_SCOPES = {"target_met", "target_satisfied", "target_validated", "target_achieved", "confirmed", "target_confirmed"}
_NON_ACHIEVED_STATUSES = {"not_achieved", "unconfirmed", "not_applicable", "failed", "unmet", "0", "unknown", "none"}
_DIAGNOSTIC_STATUSES = {"not_achieved", "unconfirmed", "failed", "unmet", "0"}
_DIAGNOSTIC_SCOPES = {"diagnostic", "not_achieved", "unconfirmed"}
_NON_ACHIEVED_SCOPES = {"diagnostic", "validation_only", "not_achieved", "unconfirmed", "not_applicable", "baseline", "input", "unknown"}
_ACHIEVED_USES = {"target_achieved_claim", "require_target", "target_met", "target_conclusion"}
_YEAR_STR = re.compile(r"(19|20|21)\d{2}")
_REGION_DIM_KEYS = ("region", "province", "country", "geography")
_SECTOR_DIM_KEYS = ("sector", "subsector", "fuel", "industry", "category")
_SCENARIO_DIM_KEYS = ("scenario", "scenario_name")
_META_FILTER_KEYS = frozenset({"scope", "result_scope", "result_status", "target_status", "unit", "units", "year", "years"})

_CORRECTED_BASIS_RE = re.compile(
    r"校正后?|校准后?|实测校准|实测值?|修正后?|\b(?:corrected|calibrated|measured|adjusted)\b",
    re.I,
)
_RAW_BASIS_RE = re.compile(
    r"原始值?|未校正|未校准|模型原值|\b(?:raw|original|uncorrected)\b",
    re.I,
)
_DIAGNOSTIC_PROSE_RE = re.compile(
    r"仅供诊断参考|仅供诊断|诊断参考|诊断结果|诊断试算|诊断|\bdiagnostic\b",
    re.I,
)
_OFFICIAL_POSITIVE_RE = re.compile(
    r"正式|官方|核准|已核准|有效|可行|成功|正常|常规|完成全部|政策有效"
    r"|\b(?:official|approved|confirmed|feasible|normal|compliant|succeeded|passed)\b",
    re.I,
)
_INPUT_PROSE_RE = re.compile(r"输入参数|输入文件|输入数据|输入|\binput(?:\s+parameters?|\s+data|\s+files?)?\b", re.I)
_SCENARIO_PROSE_RE = re.compile(r"情景|\bscenarios?\b", re.I)
_PCT_CHANGE_RE = re.compile(r"变化率|变化幅度|百分比变化|相对变化|增长率|降幅|增幅|\bpercent(?:age)?\s*change\b", re.I)
_DIFF_RE = re.compile(r"情景差值|差值|差距|差异|变化量|净变化|\bdifference\b|\bdelta\b", re.I)
_CHANGE_GENERIC_RE = re.compile(r"变化情况|变化", re.I)
_SUM_RE = re.compile(r"总计|合计|总量|总和|总额|\bsum\b|\btotal\b", re.I)
_BASE_YEAR_RE = re.compile(r"基准年|基年|\bbase\s*year\b", re.I)
_COMP_YEAR_RE = re.compile(r"对比年|比较年|\bcomparison\s*year\b", re.I)
_CROSS_RUN_RE = re.compile(r"情景差值|跨运行|跨情景|情景对比|结果对比", re.I)
_CLAUSE_SPLIT_RE = re.compile(r"[。！？!?；;\n，,]|\.(?!\w)")
_SUBCLAUSE_SPLIT_RE = re.compile(r"(?:而|并且|同时|另外|此外)|\b(?:while|whereas|but)\b", re.I)
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[-_/][A-Za-z0-9]+)*")
_PUNCT_STRIP_RE = re.compile(r"[\s，。！？；：、,.!?;:·—\-()（）/\\*#•~\"'“”‘’]+")

_NEUTRAL_CN_PHRASES = (
    "数据来源与计算明细",
    "以下为",
    "如下表",
    "如下所示",
    "如下所述",
    "仅作参考",
    "仅供参考",
    "核对说明",
    "数据说明",
    "方法说明",
    "口径说明",
    "分析说明",
    "分析摘要",
    "结果摘要",
    "查证结果",
    "核查结果",
    "对比结果",
    "趋势分析",
    "结论与说明",
    "计算明细",
    "数据来源",
    "分别为",
    "请参见",
    "请核对",
    "服务端",
    "观测值",
    "以下",
    "以上",
    "如下",
    "其中",
    "分别",
    "对应",
    "详见",
    "参见",
    "请见",
    "核对",
    "核查",
    "查证",
    "校验",
    "来源",
    "附录",
    "明细",
    "结果",
    "数值",
    "数据",
    "指标",
    "水平",
    "表现",
    "情况",
    "趋势",
    "口径",
    "范围",
    "条件",
    "说明",
    "备注",
    "摘要",
    "结论",
    "概览",
    "汇总",
    "整理",
    "分析",
    "报告",
    "模版",
    "模板",
    "章节",
    "记录",
    "证据",
    "工具",
    "基于",
    "根据",
    "按照",
    "顺序",
    "结合",
    "整体",
    "总体",
    "显示",
    "表明",
    "所示",
    "展示",
    "列出",
    "对比",
    "为",
    "是",
    "的",
    "在",
    "中",
    "内",
    "与",
    "和",
    "及",
    "或",
    "并",
    "对",
    "于",
    "由",
    "从",
    "到",
    "至",
    "见",
    "按",
    "注",
)
_TEMPLATE_HEADING_CN_EXTRAS = ("验收", "评估", "汇报", "专题", "统计", "监测", "快报", "简报", "省级", "汇总表", "结果表", "表")
_NEUTRAL_EN_WORDS = frozenset({
    "the", "a", "an", "of", "in", "on", "at", "to", "for", "by", "from", "with", "and", "or", "as",
    "under", "during", "between", "is", "are", "was", "were", "be", "been", "being",
    "result", "results", "value", "values", "metric", "metrics", "indicator", "indicators",
    "data", "figure", "figures", "number", "numbers", "summary", "overview", "analysis",
    "report", "note", "notes", "details", "appendix", "source", "sources", "see", "please",
    "below", "above", "following", "overall", "respectively", "where", "here", "this", "that",
    "these", "those", "per", "vs", "versus", "rate", "level", "trend", "basis", "scope",
})
_OPERATION_LABELS_ZH = {
    "percent_change": "变化率",
    "pct_change": "变化率",
    "relative_change": "变化率",
    "percentage_change": "变化率",
    "difference": "差值",
    "diff": "差值",
    "delta": "差值",
    "change": "变化",
    "absolute_change": "差值",
    "gap": "差距",
    "sum": "合计",
    "value": "单点值",
}


def _json_value(value: Any) -> Any:
    """Copy structured service data and encode absent/non-finite numbers as null."""
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (str, bool, int)) or value is None:
        return value
    raise TypeError(f"Unsupported report datum: {type(value).__name__}")


def _pick(record: dict, *fields: str) -> Any:
    return next((record[key] for key in fields if key in record and record[key] is not None and record[key] != ""), None)


def _rows(value: Any, id_field: str) -> list[dict]:
    if isinstance(value, dict):
        return [{id_field: key, **item} for key, item in value.items() if isinstance(item, dict)]
    return [item for item in value if isinstance(item, dict)] if isinstance(value, (list, tuple)) else []


def _nested_dicts(record: dict) -> list[dict]:
    sources = [record]
    for field in ("source", "sources", "operands", "scopes", "correction_hits", "run", "result"):
        part = record.get(field)
        if isinstance(part, dict):
            sources.append(part)
            sources.extend(item for item in part.values() if isinstance(item, dict))
        elif isinstance(part, list):
            sources.extend(item for item in part if isinstance(item, dict))
    return sources


def _source_links(details: dict[str, Any]) -> list[dict]:
    links = []
    result_ids = details["result_ids"]
    requested_ids = details["requested_result_ids"]
    for identifier in dict.fromkeys([*result_ids, *requested_ids]):
        if not _SOURCE_ID.fullmatch(identifier):
            continue
        actual = identifier in result_ids
        requested = identifier in requested_ids
        label = "实际来源" if actual else "请求档"
        if actual and requested:
            label += "（亦为请求档）"
        links.append({
            "id": identifier,
            "label": f"{label} {identifier}",
            "url": f"/api/results/{quote(identifier, safe='')}/preview",
            "role": "actual_source" if actual else "requested_result",
            "also_requested": actual and requested,
        })
    for identifier in details["run_ids"]:
        if _SOURCE_ID.fullmatch(identifier):
            links.append({"id": identifier, "label": identifier, "url": f"/api/runs/{quote(identifier, safe='')}"})
    return links


def _unique_strings(items: list[dict], *fields: str) -> list[str]:
    seen: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, (list, tuple)):
            for entry in value:
                add(entry)
            return
        if isinstance(value, str):
            text = value.strip()
            if text and text not in seen:
                seen.append(text)

    for item in items:
        for field in fields:
            add(item.get(field))
    return seen


def _norm_text(value: Any) -> str:
    return " ".join(unicodedata.normalize("NFKC", _display(value)).casefold().split())


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    out: list[str] = []
    for item in items:
        if item is None:
            continue
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def _append_unique(target: list[str], values: list[str]) -> None:
    for val in values:
        if val and val not in target:
            target.append(val)


def _extract_filter_dict(container: dict[str, Any]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for source_key in ("requested_filters", "filters", "dimensions"):
        raw = container.get(source_key)
        if not isinstance(raw, dict):
            continue
        for key, val in raw.items():
            k = str(key).strip()
            vals = _as_str_list(val)
            if k and vals:
                _append_unique(out.setdefault(k, []), vals)
    for key in (*_SCENARIO_DIM_KEYS, *_REGION_DIM_KEYS, *_SECTOR_DIM_KEYS, "unit", "year", "years"):
        vals = _as_str_list(container.get(key))
        if vals:
            _append_unique(out.setdefault(key, []), vals)
    return out


def _extract_filters(record: dict) -> Any:
    if "requested_filters" in record and record["requested_filters"] is not None:
        return record["requested_filters"]
    if "filters" in record and record["filters"] is not None:
        return record["filters"]
    synthesized: dict[str, Any] = {}
    if isinstance(record.get("dimensions"), dict) and record["dimensions"]:
        synthesized.update(record["dimensions"])
    for key in ("scenario", "region", "sector", "unit", "year", "years"):
        val = record.get(key)
        if val not in (None, "", [], {}):
            synthesized[key] = val
    if not synthesized:
        for item in _nested_dicts(record)[1:]:
            for key, vals in _extract_filter_dict(item).items():
                if key not in {"unit", "year", "years"}:
                    _append_unique(synthesized.setdefault(key, []), vals)
    return synthesized


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _scope_items(record: dict) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = [record]
    for field in ("scopes", "operands", "source", "sources", "run", "result"):
        part = record.get(field)
        if isinstance(part, dict):
            items.append(part)
        elif isinstance(part, list):
            items.extend(entry for entry in part if isinstance(entry, dict))
    for flt_key in ("requested_filters", "filters"):
        flt = record.get(flt_key)
        if isinstance(flt, dict) and any(k in flt for k in ("scope", "result_scope", "result_status", "target_status", "run_status")):
            items.append(flt)
    return items


def _record_scope_details(record: dict, fallback_id: str = "") -> dict[str, Any]:
    identifier = str(_pick(record, "id", "evidence_id") or fallback_id or "")
    nested = _nested_dicts(record)
    operands = [op for op in (record.get("operands") or []) if isinstance(op, dict)]
    scopes = [sc for sc in (record.get("scopes") or []) if isinstance(sc, dict)]

    # Dimensions & filters (top-level + nested operands/scopes/source/result)
    top_filters: dict[str, list[str]] = _extract_filter_dict(record)
    all_filters: dict[str, list[str]] = {k: list(v) for k, v in top_filters.items()}
    has_scope_conflict = False
    for item in nested[1:]:
        sub_filters = _extract_filter_dict(item)
        for key, vals in sub_filters.items():
            if key in top_filters and top_filters[key]:
                if not set(vals).issubset(set(top_filters[key])):
                    # Ignore expected differences on unit/year/years across operands
                    if key not in {"unit", "units", "year", "years"}:
                        has_scope_conflict = True
            _append_unique(all_filters.setdefault(key, []), vals)

    regions: list[str] = []
    sectors: list[str] = []
    scenarios: list[str] = []
    other_filters: dict[str, list[str]] = {}
    for key, vals in all_filters.items():
        low = key.casefold().strip()
        if low in _REGION_DIM_KEYS:
            _append_unique(regions, vals)
        elif low in _SECTOR_DIM_KEYS:
            _append_unique(sectors, vals)
        elif low in _SCENARIO_DIM_KEYS:
            _append_unique(scenarios, vals)
        elif low not in _META_FILTER_KEYS:
            _append_unique(other_filters.setdefault(key, []), vals)

    # Years & period roles
    raw_years: list[str] = []
    if isinstance(record.get("years"), (list, tuple)):
        _append_unique(raw_years, _as_str_list(record["years"]))
    base_year = _pick(record, "base_year")
    comp_year = _pick(record, "comparison_year")
    if base_year is not None:
        _append_unique(raw_years, [str(base_year).strip()])
    if comp_year is not None:
        _append_unique(raw_years, [str(comp_year).strip()])
    for op in operands:
        if op.get("year") is not None:
            _append_unique(raw_years, [str(op["year"]).strip()])
    if not raw_years:
        single_y = _pick(record, "year", "target_year", "end_year")
        if single_y is not None:
            _append_unique(raw_years, [str(single_y).strip()])
        else:
            for flt_key in ("year", "years"):
                if flt_key in all_filters:
                    _append_unique(raw_years, all_filters[flt_key])

    year_val = _pick(record, "year", "target_year")
    if year_val is None and base_year is not None and comp_year is not None:
        year_val = f"{base_year}-{comp_year}" if str(base_year) != str(comp_year) else base_year
    if year_val is None and raw_years:
        year_val = raw_years[0] if len(raw_years) == 1 else (
            f"{raw_years[0]}-{raw_years[-1]}" if raw_years[0] != raw_years[-1] else raw_years[0]
        )
    if year_val is None:
        year_val = _pick(record, "end_year")
    year_display = str(year_val) if year_val is not None else ""

    operation = str(_pick(record, "operation", "op", "calculation") or "").strip().lower()
    if operation in _SIGNED_OPERATIONS and (base_year is None or comp_year is None):
        if len(raw_years) == 2 and raw_years[0] != raw_years[1]:
            base_year = base_year or raw_years[0]
            comp_year = comp_year or raw_years[1]
        elif len(operands) == 2:
            op_base = next((op.get("year") for op in operands if op.get("role") == "base"), operands[0].get("year"))
            op_comp = next((op.get("year") for op in operands if op.get("role") == "comparison"), operands[1].get("year"))
            if op_base is not None and op_comp is not None:
                base_year = base_year or op_base
                comp_year = comp_year or op_comp

    # Metric & deduplicated display label
    section = str(_pick(record, "section", "metric") or _pick(nested[1] if len(nested) > 1 else {}, "section", "metric") or "").strip()
    raw_label = str(_pick(record, "label", "metric_label", "title", "metric", "section", "name") or "记录值").strip()
    filter_norm_set = {_norm_text(v) for v in (*scenarios, *regions, *sectors, *(v for vals in other_filters.values() for v in vals))}
    if section and raw_label:
        if _norm_text(raw_label) == _norm_text(section):
            metric_display = section
        elif raw_label.startswith(f"{section} · "):
            extra_parts = [p.strip() for p in raw_label.split(" · ")[1:] if p.strip() and _norm_text(p) not in filter_norm_set]
            metric_display = " · ".join([section, *extra_parts]) if extra_parts else section
        elif _norm_text(section) in _norm_text(raw_label):
            metric_display = raw_label
        elif _norm_text(raw_label) in _norm_text(section):
            metric_display = section
        else:
            metric_display = raw_label
    else:
        metric_display = section or raw_label or "记录值"

    # Archive plurality is independent of run plurality. An explicit run ID
    # takes precedence over the legacy result/scope heuristic.
    run_ids = _unique_strings(nested, "run_id", "run_ids")
    archive_hits = [item for item in nested if item.get("archive_result_id")]
    source_nested = [item for item in nested if not item.get("archive_result_id")]
    result_ids = _unique_strings(
        source_nested, "result_id", "source_result_id", "source_result_ids", "result_ids",
    )
    _append_unique(result_ids, _unique_strings(archive_hits, "archive_result_id"))
    source_files = _unique_strings(
        source_nested, "source_file", "result_file", "source_path", "path", "source_files",
    )
    _append_unique(source_files, _unique_strings(archive_hits, "archive_file"))
    requested_result_ids = _unique_strings(nested, "requested_result_id", "requested_result_ids")
    _append_unique(requested_result_ids, _unique_strings(archive_hits, "result_id"))
    paths = _unique_strings(nested, "path", "source_path")
    is_cross_run = len(run_ids) > 1 or (not run_ids and (len(result_ids) > 1 or len(scopes) > 1))
    cross_run_parts: list[str] = []
    comparison_operands = [op for op in operands if op.get("run_id" if run_ids else "result_id")]
    if is_cross_run:
        operand_ids = _unique_strings(comparison_operands, "run_id" if run_ids else "result_id")
        if len(operand_ids) > 1 and (not run_ids or set(operand_ids) == set(run_ids)):
            op_years = {str(op["year"]) for op in comparison_operands if op.get("year") is not None}
            for op in comparison_operands:
                tag = str(op["run_id" if run_ids else "result_id"]).strip()
                if len(op_years) > 1 and op.get("year") is not None:
                    tag = f"{tag}({op['year']})"
                if tag not in cross_run_parts:
                    cross_run_parts.append(tag)
        else:
            cross_run_parts = run_ids or result_ids

    # Basis
    basis_val = str(record.get("basis") or "").strip().lower()
    op_bases = {str(op.get("basis") or "").strip().lower() for op in operands if op.get("basis")}
    if not basis_val and len(op_bases) == 1:
        basis_val = next(iter(op_bases))
    basis_conflict = bool(basis_val and op_bases and op_bases != {basis_val})

    # Scope & target status reconciliation across top-level, scopes, operands, and filters
    scope_entries = _scope_items(record)
    has_failure = False
    has_validation_only = False
    has_diagnostic = False
    has_inactive_run = False
    has_non_achieved = False
    has_achieved = False
    saw_not_achieved_status = False
    saw_unconfirmed_status = False
    saw_baseline = False
    saw_input = False
    saw_unknown = False
    run_statuses: list[str] = []
    explicit_uses: list[set[str]] = []

    for item in scope_entries:
        st_vals = {s.lower() for s in _as_str_list(item.get("status"))}
        sc_vals = {s.lower() for s in _as_str_list(_pick(item, "scope", "result_scope"))}
        rs_vals = {s.lower() for s in _as_str_list(item.get("result_status"))}
        ts_vals = {s.lower() for s in _as_str_list(_pick(item, "target_status"))}
        run_st_vals = {s.lower() for s in _as_str_list(item.get("run_status"))}
        tm = item.get("target_met")
        uses = {str(u).strip().lower() for u in (item.get("allowed_uses") or item.get("allowed_usages") or []) if str(u).strip()}
        if uses:
            explicit_uses.append(uses)
        run_statuses.extend(sorted(run_st_vals))
        if (
            item.get("ok") is False
            or item.get("success") is False
            or item.get("error")
            or item.get("error_code")
            or (st_vals & _FAILURE_STATUSES)
            or (sc_vals & {"unavailable", "none"})
        ):
            has_failure = True
        if "validation_only" in sc_vals or uses == {"validation"}:
            has_validation_only = True
        if run_st_vals & _INACTIVE_RUN_STATUSES:
            has_inactive_run = True
        if (
            (sc_vals & _DIAGNOSTIC_SCOPES)
            or "diagnostic" in rs_vals
            or (ts_vals & _DIAGNOSTIC_STATUSES)
            or "failed" in run_st_vals
            or item.get("target_error")
            or uses == {"diagnosis"}
        ):
            has_diagnostic = True
        if (ts_vals & {"not_achieved", "failed", "unmet", "0"}) or "not_achieved" in sc_vals:
            saw_not_achieved_status = True
        if "unconfirmed" in ts_vals or "unconfirmed" in sc_vals:
            saw_unconfirmed_status = True
        if "baseline" in sc_vals:
            saw_baseline = True
        if "input" in sc_vals:
            saw_input = True
        if "unknown" in sc_vals or "unknown" in ts_vals:
            saw_unknown = True
        if (
            (ts_vals & _NON_ACHIEVED_STATUSES)
            or tm is False
            or (sc_vals & _NON_ACHIEVED_SCOPES)
            or (uses and not (uses & _ACHIEVED_USES))
        ):
            has_non_achieved = True
        elif (ts_vals & _ACHIEVED_STATUSES) or tm is True or (sc_vals & _ACHIEVED_SCOPES) or bool(uses & _ACHIEVED_USES):
            has_achieved = True

    if has_failure:
        effective_scope = "unavailable"
    elif has_validation_only:
        effective_scope = "validation_only"
    elif has_diagnostic:
        effective_scope = "diagnostic"
    elif saw_input or (paths and not run_ids and not result_ids):
        effective_scope = "input"
    elif saw_baseline:
        effective_scope = "baseline"
    elif saw_unknown and not has_achieved:
        effective_scope = "unknown"
    elif has_achieved and not has_non_achieved and not has_inactive_run:
        effective_scope = "target_achieved"
    else:
        top_sc = [s.lower() for s in _as_str_list(_pick(record, "scope", "result_scope"))]
        raw_top_scope = top_sc[0] if len(top_sc) == 1 else ""
        effective_scope = raw_top_scope if raw_top_scope and raw_top_scope not in _ACHIEVED_SCOPES else "scenario_analysis"

    if saw_not_achieved_status:
        effective_target_status = "not_achieved"
    elif saw_unconfirmed_status:
        effective_target_status = "unconfirmed"
    elif effective_scope == "target_achieved":
        effective_target_status = "achieved"
    else:
        top_ts = [s.lower() for s in _as_str_list(_pick(record, "target_status"))]
        effective_target_status = top_ts[0] if len(top_ts) == 1 else ""
        if effective_target_status in _ACHIEVED_STATUSES and effective_scope != "target_achieved":
            effective_target_status = "unconfirmed" if has_diagnostic else "not_applicable"

    is_input = effective_scope == "input" or (bool(paths) and not run_ids and not result_ids)
    effective_run_status = "failed" if "failed" in run_statuses else (run_statuses[0] if run_statuses else "")
    allowed_uses_intersect: list[str] = []
    if explicit_uses:
        common_uses = set.intersection(*explicit_uses)
        if effective_scope != "target_achieved":
            common_uses = {u for u in common_uses if u not in _ACHIEVED_USES}
        allowed_uses_intersect = sorted(common_uses)

    return {
        "id": identifier,
        "section": section,
        "metric": str(record.get("metric") or section or "").strip(),
        "label": raw_label,
        "metric_display": metric_display,
        "all_filters": all_filters,
        "regions": regions,
        "sectors": sectors,
        "scenarios": scenarios,
        "other_filters": other_filters,
        "years": raw_years,
        "year_display": year_display,
        "base_year": str(base_year).strip() if base_year is not None else "",
        "comparison_year": str(comp_year).strip() if comp_year is not None else "",
        "operation": operation,
        "basis": basis_val or "raw",
        "basis_conflict": basis_conflict,
        "run_ids": run_ids,
        "result_ids": result_ids,
        "requested_result_ids": requested_result_ids,
        "source_files": source_files,
        "paths": paths,
        "is_cross_run": is_cross_run,
        "cross_run_parts": cross_run_parts,
        "is_input": is_input,
        "scope": effective_scope,
        "target_status": effective_target_status,
        "run_status": effective_run_status,
        "allowed_uses": allowed_uses_intersect,
        "is_unavailable": effective_scope == "unavailable" or has_failure,
        "is_validation_only": effective_scope == "validation_only",
        "is_diagnostic": effective_scope == "diagnostic",
        "is_target_achieved": effective_scope == "target_achieved",
        "has_inactive_run": has_inactive_run,
        "has_scope_conflict": has_scope_conflict,
    }


def _canonical_records(evidence: Any, report_id: str, *, basis: str = "raw") -> dict[str, dict]:
    records = _json_value(_rows(evidence, "id"))
    result = {}
    for index, record in enumerate(records, 1):
        identifier = _pick(record, "id", "evidence_id") or f"E{index:02d}"
        if not isinstance(identifier, str) or not _EVIDENCE_ID.fullmatch(identifier) or identifier in result:
            raise ValueError("报告证据编号无效或重复。")
        owner = record.get("report_id")
        if owner and owner != report_id:
            raise ValueError("证据不属于当前报告。")
        record.update(id=identifier, evidence_id=identifier, report_id=report_id)
        record["label"] = _pick(record, "label", "metric_label", "title", "metric", "section", "name") or "记录值"
        record["unit"] = _pick(record, "unit", "units") or ""

        filters_val = _extract_filters(record)
        if "filters" not in record or record["filters"] is None:
            record["filters"] = filters_val
        if "requested_filters" not in record or record["requested_filters"] is None:
            record["requested_filters"] = filters_val

        if not record.get("basis"):
            record["basis"] = basis or "raw"

        operands = record.get("operands") if isinstance(record.get("operands"), list) else []
        if "operand_unit" not in record or not record.get("operand_unit"):
            op_units = [str(op.get("unit") or "").strip() for op in operands if isinstance(op, dict) and op.get("unit")]
            unique_op_units = list(dict.fromkeys(op_units))
            if len(unique_op_units) == 1:
                record["operand_unit"] = unique_op_units[0]

        if "original_value" not in record and "original" not in record and len(operands) == 1 and isinstance(operands[0], dict):
            if operands[0].get("original_value") is not None:
                record["original_value"] = operands[0]["original_value"]

        has_corrections = bool(record.get("corrections_applied")) or bool(record.get("correction_hits")) or any(
            isinstance(op, dict) and op.get("original_value") is not None and op.get("original_value") != op.get("value")
            for op in operands
        )
        if has_corrections and "corrected_value" not in record and "corrected" not in record and _is_finite_number(record.get("value")):
            record["corrected_value"] = record["value"]

        details = _record_scope_details(record, identifier)
        if record.get("year") is None:
            if details["year_display"]:
                record["year"] = int(details["year_display"]) if details["year_display"].isdigit() else details["year_display"]
            else:
                record["year"] = None
        if not record.get("run_id") and len(details["run_ids"]) == 1:
            record["run_id"] = details["run_ids"][0]
        if len(details["run_ids"]) > 1:
            record["run_ids"] = details["run_ids"]
        if not record.get("result_id") and len(details["result_ids"]) == 1:
            record["result_id"] = details["result_ids"][0]
        if len(details["result_ids"]) > 1:
            record["result_ids"] = details["result_ids"]
        if not record.get("source_file") and len(details["source_files"]) == 1:
            record["source_file"] = details["source_files"][0]
        if details["source_files"]:
            record["source_files"] = details["source_files"]
        if details["run_ids"] or details["is_cross_run"]:
            record["is_cross_run"] = details["is_cross_run"]
            record["cross_run_parts"] = details["cross_run_parts"]

        raw_status = str(record.get("status") or "").strip()
        if details["is_unavailable"]:
            if raw_status.lower() not in _FAILURE_STATUSES:
                record["status"] = "failed"
            else:
                record["status"] = raw_status
        elif not raw_status:
            record["status"] = "available" if _is_finite_number(record.get("value")) else "unavailable"

        # Propagate reconciled scope (including operand/filter-only scope) back to record.
        if details["is_unavailable"]:
            record["scope"] = "unavailable"
            record["target_met"] = False
        elif details["is_validation_only"]:
            record["scope"] = "validation_only"
            record["target_met"] = False
        elif details["is_diagnostic"]:
            record["scope"] = "diagnostic"
            record["result_status"] = "diagnostic"
            record["target_met"] = False
            if details["target_status"] and not record.get("target_status"):
                record["target_status"] = details["target_status"]
        elif not record.get("scope") and not record.get("result_scope"):
            record["scope"] = details["scope"]
            if details["is_target_achieved"]:
                record["target_met"] = True

        record["source_links"] = _source_links(details)
        record["evidence_url"] = f"/api/agent/reports/{report_id}/evidence/{identifier}"
        result[identifier] = record
    return result


def _canonical_trace(trace: Any) -> list[dict]:
    calls = _json_value(_rows(trace, "id"))
    normalized: list[dict] = []
    for index, call in enumerate(calls, 1):
        call_id = str(_pick(call, "id") or f"T{index:02d}")
        args = call.get("args") if isinstance(call.get("args"), dict) else {}
        requested_filters = call.get("requested_filters")
        if requested_filters is None:
            if "filters" in args and args["filters"] is not None:
                requested_filters = args["filters"]
            else:
                requested_filters = {
                    k: args[k]
                    for k in (
                        "dimensions",
                        "region",
                        "sector",
                        "scenario",
                        "unit",
                        "year",
                        "years",
                        "section",
                        "metric",
                        "operation",
                        "result_id",
                        "result_ids",
                        "run_id",
                        "path",
                    )
                    if k in args and args[k] not in (None, "", [], {})
                }
        has_error = bool(
            call.get("ok") is False
            or call.get("success") is False
            or call.get("error")
            or call.get("error_code")
        )
        status = _pick(call, "status", "tool_status")
        if has_error and (not status or str(status).strip().lower() not in _FAILURE_STATUSES):
            status = "failed"
        elif not status:
            status = "success"
        entry = {
            **call,
            "id": call_id,
            "name": str(call.get("name") or ""),
            "label": str(call.get("label") or call.get("name") or call_id),
            "status": str(status),
            "args": args,
            "requested_filters": requested_filters if requested_filters is not None else {},
        }
        for key in ("run_id", "result_id", "source_file"):
            if not entry.get(key) and args.get(key):
                entry[key] = args[key]
        if not entry.get("source_file") and entry.get("result_file"):
            entry["source_file"] = entry["result_file"]
        normalized.append(entry)
    return normalized


def _available(record: dict, require_target: bool, *, basis: str = "") -> bool:
    details = _record_scope_details(record)
    if (
        details["is_unavailable"]
        or details["is_validation_only"]
        or details["has_scope_conflict"]
        or details["basis_conflict"]
    ):
        return False
    if basis in {"raw", "corrected"} and details["basis"] != basis:
        return False
    if not _is_finite_number(record.get("value")):
        return False
    if require_target:
        if not details["is_target_achieved"]:
            return False
        if details["allowed_uses"] and not (set(details["allowed_uses"]) & _ACHIEVED_USES):
            return False
    return True


def _display(value: Any) -> str:
    if value is None:
        return ""
    return str(value) if isinstance(value, str) else json.dumps(value, ensure_ascii=False, allow_nan=False)


def _plain(value: Any) -> str:
    """Render source labels as literal inline text in Markdown output."""
    text = " ".join(_display(value).split())
    text = text.replace("{{", "｛｛").replace("}}", "｝｝")
    return re.sub(r"([\\`*_{}\[\]<>#!|~])", r"\\\1", text)


def _value_text(record: dict, field: str = "value") -> str:
    if field in ("original", "original_value"):
        return _plain(_pick(record, "original_value", "original"))
    if field in ("corrected", "corrected_value"):
        return _plain(_pick(record, "corrected_value", "corrected"))
    if field in ("region", "sector", "scenario"):
        details = _record_scope_details(record)
        vals = details[{"region": "regions", "sector": "sectors", "scenario": "scenarios"}[field]]
        if vals:
            return _plain("、".join(vals))
        val = _pick(record, field)
        return _plain(val)
    if field == "year":
        val = record.get("year")
        if val is None or val == "":
            val = _record_scope_details(record)["year_display"]
        return _plain(val)
    return _plain(record.get(field))


def _scope_badge(details: dict[str, Any]) -> str:
    if details["is_diagnostic"]:
        if details["target_status"] == "unconfirmed":
            return "仅供诊断（目标未确认）"
        if details["run_status"] == "failed" and details["target_status"] not in {"not_achieved", "unconfirmed"}:
            return "仅供诊断（运行失败）"
        return "仅供诊断（目标未满足）"
    if details["scope"] == "input":
        return "输入参数"
    if details["scope"] == "baseline":
        return "基准情景"
    if details["scope"] == "unknown":
        return "目标状态未知"
    if details["is_target_achieved"]:
        return "目标已满足"
    return ""


def _reference(record: dict, *, fallback_id: str = "") -> str:
    details = _record_scope_details(record, fallback_id=fallback_id)
    metric = _plain(details["metric_display"])
    parts: list[str] = []
    if details["scenarios"]:
        parts.append(f"情景：{_plain('、'.join(details['scenarios']))}")
    if details["regions"]:
        parts.append(f"地区：{_plain('、'.join(details['regions']))}")
    if details["sectors"]:
        parts.append(f"部门：{_plain('、'.join(details['sectors']))}")
    for key, vals in details["other_filters"].items():
        parts.append(f"{_plain(key)}：{_plain('、'.join(vals))}")
    if details["year_display"]:
        parts.append(_plain(details["year_display"]))
    op_label = _OPERATION_LABELS_ZH.get(details["operation"], "")
    if op_label and _norm_text(op_label) not in _norm_text(details["metric_display"]):
        parts.append(op_label)
    if details["is_cross_run"] and details["cross_run_parts"]:
        parts.append(f"对比：{' vs '.join(_plain(p) for p in details['cross_run_parts'])}")
    elif details["operation"] == "sum" and len(details["run_ids"]) == 1 and len(details["result_ids"]) > 1:
        parts.append(f"运行：{_plain(details['run_ids'][0])}")
    if details["is_input"] and details["paths"]:
        parts.append(f"输入：{_plain(details['paths'][0])}")
    parts.append("校正口径" if details["basis"] == "corrected" else "原始口径")
    badge = _scope_badge(details)
    if badge:
        parts.append(badge)

    dedup_parts: list[str] = []
    for p in parts:
        if p and p not in dedup_parts:
            dedup_parts.append(p)
    context = f"{metric}（{' · '.join(dedup_parts)}）" if dedup_parts else metric
    value = _value_text(record)
    unit = _plain(record.get("unit") or "")
    identifier = details["id"] or "E01"
    return f"{context}：{' '.join(part for part in (value, unit) if part)} [{identifier}]"


def _numeric_field_value(record: dict, field: str) -> float | None:
    if field in ("original", "original_value"):
        val = _pick(record, "original_value", "original")
    elif field in ("corrected", "corrected_value"):
        val = _pick(record, "corrected_value", "corrected")
    else:
        val = record.get("value")
    return float(val) if _is_finite_number(val) else None


def _supports_direction(text: str, records: list[Any]) -> bool:
    directions = {sign for sign, pattern in _DIRECTIONS.items() if pattern.search(text)}
    if not directions:
        return True
    # A directional statement must identify a single signed calculation in the
    # same clause. Ordering or subtracting arbitrary operands would change its meaning.
    if len(directions) != 1 or len(records) != 1:
        return False
    item = records[0]
    if isinstance(item, tuple):
        record, value = item
    else:
        record, value = item, item.get("value")
    if not _is_finite_number(value):
        return False
    operation = str(_pick(record, "operation", "op", "calculation") or "").lower()
    sign = (value > 0) - (value < 0)
    return operation in _SIGNED_OPERATIONS and directions == {sign} and not _NEGATION.search(text)


def _metric_gloss_terms(metric_texts: list[str]) -> tuple[set[str], set[str]]:
    cn_terms: set[str] = set()
    en_terms: set[str] = set()
    joined = " ".join(metric_texts)
    norm_joined = _norm_text(joined)
    en_tokens = {tok.lower() for tok in _ASCII_TOKEN_RE.findall(joined)}
    has_emissions = "emissions" in en_tokens or "emission" in en_tokens or bool(re.search(r"(?<!非)排放", joined))
    has_co2 = "co2" in en_tokens or bool(re.search(r"(?<!非)二氧化碳", joined))
    has_ch4 = "ch4" in en_tokens or bool(re.search(r"(?<!非)甲烷", joined))
    has_n2o = "n2o" in en_tokens or bool(re.search(r"(?<!非)氧化亚氮", joined))
    has_non_co2 = "non-co2" in en_tokens or "非二氧化碳" in joined
    has_price = bool({"price", "prices"} & en_tokens) or "价格" in joined or "单价" in joined or "碳价" in joined
    has_energy = "energy" in en_tokens or bool(re.search(r"(?<!非)能源", joined))
    has_power = bool({"electricity", "power"} & en_tokens) or "电力" in joined or "发电" in joined
    has_pop = bool({"population", "pop"} & en_tokens) or "人口" in joined
    has_gdp = "gdp" in en_tokens or "生产总值" in joined
    has_cons = "consumption" in en_tokens or "消费" in joined or "能耗" in joined
    has_gen = "generation" in en_tokens or "发电量" in joined
    has_cap = "capacity" in en_tokens or "装机" in joined

    if has_emissions:
        cn_terms.update({"排放", "排放量"})
        en_terms.update({"emission", "emissions"})
    if has_non_co2:
        cn_terms.add("非二氧化碳")
        en_terms.add("non-co2")
    if has_co2:
        cn_terms.add("二氧化碳")
        en_terms.add("co2")
        if has_emissions:
            cn_terms.update({"碳排放", "二氧化碳排放"})
        if has_price:
            cn_terms.add("碳价")
    if has_ch4:
        cn_terms.add("甲烷")
        en_terms.add("ch4")
        if has_emissions:
            cn_terms.add("甲烷排放")
    if has_n2o:
        cn_terms.add("氧化亚氮")
        en_terms.add("n2o")
    if has_price:
        cn_terms.update({"价格", "单价"})
        en_terms.update({"price", "prices"})
    if has_energy:
        cn_terms.add("能源")
        en_terms.add("energy")
    if has_power:
        cn_terms.update({"电力", "发电", "发电量"})
        en_terms.update({"electricity", "power"})
    if has_pop:
        cn_terms.add("人口")
        en_terms.update({"population", "pop"})
    if has_gdp:
        cn_terms.update({"生产总值", "国内生产总值"})
        en_terms.add("gdp")
    if has_cons:
        cn_terms.update({"消费", "消费量", "能耗"})
        en_terms.add("consumption")
    if has_gen:
        cn_terms.update({"发电量", "发电"})
        en_terms.add("generation")
    if has_cap:
        cn_terms.update({"装机", "装机容量"})
        en_terms.add("capacity")
    if norm_joined and not any(ch.isdigit() for ch in norm_joined):
        for tok in _ASCII_TOKEN_RE.findall(joined):
            if tok.lower() not in {"by", "in", "of", "for", "and", "or", "the", "a", "an", "per"}:
                en_terms.add(tok.lower())
    return cn_terms, en_terms


def _record_grounded_terms(details: dict[str, Any]) -> tuple[set[str], set[str]]:
    cn_terms: set[str] = set()
    en_terms: set[str] = set()

    def add_phrase(raw: str) -> None:
        text = unicodedata.normalize("NFKC", str(raw or "")).strip()
        if not text:
            return
        for tok in _ASCII_TOKEN_RE.findall(text):
            en_terms.add(tok.lower())
        stripped = _ASCII_TOKEN_RE.sub("", text)
        for seg in _PUNCT_STRIP_RE.split(stripped):
            if seg:
                cn_terms.add(seg)

    for reg in details["regions"]:
        add_phrase(reg)
        if re.fullmatch(r"[\u4e00-\u9fff]{2,}", reg) and reg not in {"中国", "全国", "全球", "世界"} and not reg.endswith(("省", "市", "区", "县")):
            cn_terms.add(reg + "省")
            cn_terms.add(reg + "市")
    for sec in details["sectors"]:
        add_phrase(sec)
    for scen in details["scenarios"]:
        add_phrase(scen)
    for vals in details["other_filters"].values():
        for val in vals:
            add_phrase(val)
    for ident in (*details["run_ids"], *details["result_ids"], *details["source_files"], *details["paths"]):
        add_phrase(ident)

    metric_sources = [details["section"], details["metric"], details["metric_display"]]
    for part in details["label"].split(" · "):
        if part.strip():
            metric_sources.append(part.strip())
    for src in metric_sources:
        add_phrase(src)
    g_cn, g_en = _metric_gloss_terms(metric_sources)
    cn_terms.update(g_cn)
    en_terms.update(g_en)
    return cn_terms, en_terms


def _cover_non_ascii(segment: str, allowed_cn: set[str]) -> bool:
    if not segment:
        return True
    phrases = sorted((p for p in allowed_cn if p), key=len, reverse=True)
    idx = 0
    length = len(segment)
    while idx < length:
        matched = False
        for phrase in phrases:
            if segment.startswith(phrase, idx):
                idx += len(phrase)
                matched = True
                break
        if not matched:
            return False
    return True


def _validate_prose_segment(
    text: str,
    *,
    bound_details: list[dict[str, Any]],
    all_details: list[dict[str, Any]],
    field_roles: list[tuple[dict[str, Any], str]] | None = None,
    is_heading: bool = False,
    template: dict[str, Any] | None = None,
    after_year_token: bool = False,
    require_all_records: bool = False,
) -> bool:
    normalized = unicodedata.normalize("NFKC", text or "").strip()
    if not normalized:
        return True
    if not bound_details:
        return False

    # 1. Global safety checks
    if (
        "{" in normalized
        or "}" in normalized
        or _BARE_NUMBER.search(normalized)
        or _NO_DATA.search(normalized)
        or _TARGET_CLAIM.search(normalized)
        or re.search(r"[<>`\[\]]|https?://", normalized, re.I)
    ):
        return False

    # 2. Basis validation
    if field_roles:
        for det, field in field_roles:
            if field in ("original", "original_value"):
                if _CORRECTED_BASIS_RE.search(normalized):
                    return False
            elif field in ("corrected", "corrected_value"):
                if det["basis"] != "corrected" or _RAW_BASIS_RE.search(normalized):
                    return False
            else:
                if det["basis"] == "raw" and _CORRECTED_BASIS_RE.search(normalized):
                    return False
                if det["basis"] == "corrected" and _RAW_BASIS_RE.search(normalized):
                    return False
    else:
        bases = {det["basis"] for det in bound_details}
        if _CORRECTED_BASIS_RE.search(normalized) and bases != {"corrected"}:
            return False
        if _RAW_BASIS_RE.search(normalized) and bases != {"raw"}:
            return False

    # 3. Diagnostic / formal / input / scenario scope validation
    any_diag = any(det["is_diagnostic"] or det["has_inactive_run"] for det in bound_details)
    all_achieved = all(det["is_target_achieved"] for det in bound_details)
    if any_diag and _OFFICIAL_POSITIVE_RE.search(normalized):
        return False
    if all_achieved and _DIAGNOSTIC_PROSE_RE.search(normalized):
        return False
    if _INPUT_PROSE_RE.search(normalized) and not all(det["is_input"] for det in bound_details):
        return False
    if _SCENARIO_PROSE_RE.search(normalized) and all(det["is_input"] for det in bound_details):
        return False

    # 4. Operation & period-role validation
    ops = {det["operation"] for det in bound_details}
    check_all = len(bound_details) == 1 or require_all_records
    if _PCT_CHANGE_RE.search(normalized):
        if check_all and not ops.issubset(_PERCENT_CHANGE_OPS):
            return False
        if not check_all and not (ops & _PERCENT_CHANGE_OPS):
            return False
    if _DIFF_RE.search(normalized):
        if check_all and not ops.issubset(_DIFFERENCE_OPS):
            return False
        if not check_all and not (ops & _DIFFERENCE_OPS):
            return False
    if _CHANGE_GENERIC_RE.search(normalized) and not _PCT_CHANGE_RE.search(normalized) and not _DIFF_RE.search(normalized):
        if check_all and not ops.issubset(_SIGNED_OPERATIONS):
            return False
        if not check_all and not (ops & _SIGNED_OPERATIONS):
            return False
    if _SUM_RE.search(normalized):
        if check_all and ops != {"sum"}:
            return False
        if not check_all and "sum" not in ops:
            return False
    if _CROSS_RUN_RE.search(normalized):
        if not any(det["is_cross_run"] or (det["operation"] in _DIFFERENCE_OPS and not det["is_input"]) for det in bound_details):
            return False

    base_years = {det["base_year"] for det in all_details if det["operation"] in _SIGNED_OPERATIONS and det["base_year"] and det["comparison_year"] and det["base_year"] != det["comparison_year"]}
    comp_years = {det["comparison_year"] for det in all_details if det["operation"] in _SIGNED_OPERATIONS and det["base_year"] and det["comparison_year"] and det["base_year"] != det["comparison_year"]}
    single_years = sorted({
        det["year_display"]
        for det in all_details
        if det["operation"] not in _SIGNED_OPERATIONS and det["year_display"].isdigit()
    })

    def _valid_year_role(det: dict[str, Any], role: str) -> bool:
        if det["operation"] in _SIGNED_OPERATIONS and det["base_year"] != det["comparison_year"]:
            return False
        yr = det["year_display"]
        if not yr:
            return False
        if role == "base":
            if yr in comp_years and yr not in base_years:
                return False
            if not base_years and len(single_years) >= 2 and yr != single_years[0]:
                return False
            return True
        if yr in base_years and yr not in comp_years:
            return False
        if not comp_years and len(single_years) >= 2 and yr != single_years[-1]:
            return False
        return True

    if _BASE_YEAR_RE.search(normalized):
        fn = all if check_all else any
        if not fn(_valid_year_role(det, "base") for det in bound_details):
            return False
    if _COMP_YEAR_RE.search(normalized):
        fn = all if check_all else any
        if not fn(_valid_year_role(det, "comp") for det in bound_details):
            return False

    # 5. Dimension completeness: naming one region of a multi-region sum/scope must name all
    if not (field_roles and any(f in ("region", "sector", "scenario") for _, f in field_roles)):
        all_regions: list[str] = []
        all_sectors: list[str] = []
        all_scenarios: list[str] = []
        for det in bound_details:
            _append_unique(all_regions, det["regions"])
            _append_unique(all_sectors, det["sectors"])
            _append_unique(all_scenarios, det["scenarios"])
        norm_lower = normalized.casefold()
        if len(all_regions) > 1 and any(r.casefold() in norm_lower for r in all_regions):
            if not all(r.casefold() in norm_lower for r in all_regions):
                return False
        if len(all_sectors) > 1 and any(s.casefold() in norm_lower for s in all_sectors):
            if not all(s.casefold() in norm_lower for s in all_sectors):
                return False
        if len(all_scenarios) > 1 and any(s.casefold() in norm_lower for s in all_scenarios):
            if not all(s.casefold() in norm_lower for s in all_scenarios):
                return False

    # 6. Build allowed CN & EN vocabularies for exact span covering
    allowed_cn: set[str] = set(_NEUTRAL_CN_PHRASES)
    allowed_en: set[str] = set(_NEUTRAL_EN_WORDS)

    if is_heading and template:
        tpl_sections = {_norm_text(s) for s in (template.get("sections") or [])}
        if _norm_text(normalized) in tpl_sections:
            allowed_cn.update(_TEMPLATE_HEADING_CN_EXTRAS)

    if after_year_token:
        allowed_cn.update({"年度", "年"})

    # Grounded entity/metric terms: intersection when require_all_records, else union across bound_details
    term_pairs = [_record_grounded_terms(det) for det in bound_details]
    if require_all_records and len(term_pairs) > 1:
        g_cn = set.intersection(*(cn for cn, _ in term_pairs))
        g_en = set.intersection(*(en for _, en in term_pairs))
    else:
        g_cn = set.union(*(cn for cn, _ in term_pairs))
        g_en = set.union(*(en for _, en in term_pairs))
    allowed_cn.update(g_cn)
    allowed_en.update(g_en)

    # Verified basis phrases
    if field_roles:
        allow_corr = all(
            (field in ("corrected", "corrected_value") or field not in ("original", "original_value")) and det["basis"] == "corrected"
            for det, field in field_roles
        )
        allow_raw = all(
            field in ("original", "original_value") or det["basis"] == "raw"
            for det, field in field_roles
        )
    else:
        bases = {det["basis"] for det in bound_details}
        allow_corr = bases == {"corrected"}
        allow_raw = bases == {"raw"}
    if allow_corr:
        allowed_cn.update({"实测校准", "校正后", "校准后", "修正后", "实测值", "校正值", "校准值", "校正", "校准", "实测", "修正"})
        allowed_en.update({"corrected", "calibrated", "measured", "adjusted"})
    if allow_raw:
        allowed_cn.update({"模型原值", "未校正", "未校准", "原始值", "原始"})
        allowed_en.update({"raw", "original", "uncorrected"})

    # Verified diagnostic / input / scenario phrases
    if not all_achieved and any(det["is_diagnostic"] or det["has_inactive_run"] for det in bound_details):
        allowed_cn.update({"仅供诊断参考", "仅供诊断", "诊断参考", "诊断结果", "诊断试算", "诊断"})
        allowed_en.add("diagnostic")
    if all(det["is_input"] for det in bound_details):
        allowed_cn.update({"输入参数", "输入文件", "输入数据", "输入"})
        allowed_en.update({"input", "inputs", "parameter", "parameters"})
    if any(not det["is_input"] for det in bound_details):
        allowed_cn.add("情景")
        allowed_en.update({"scenario", "scenarios"})

    # Verified operation & period-role phrases
    if (ops & _PERCENT_CHANGE_OPS) if not check_all else ops.issubset(_PERCENT_CHANGE_OPS):
        allowed_cn.update({"百分比变化", "变化幅度", "相对变化", "变化率", "变化"})
        allowed_en.update({"percent", "percentage", "change"})
    if (ops & _DIFFERENCE_OPS) if not check_all else ops.issubset(_DIFFERENCE_OPS):
        allowed_cn.update({"变化量", "净变化", "差值", "差距", "差异", "变化"})
        if any(not det["is_input"] for det in bound_details):
            allowed_cn.add("情景差值")
        allowed_en.update({"difference", "delta", "diff"})
    if (ops & _SIGNED_OPERATIONS) if not check_all else ops.issubset(_SIGNED_OPERATIONS):
        allowed_cn.update({"变化情况", "变化"})
    if ("sum" in ops) if not check_all else ops == {"sum"}:
        allowed_cn.update({"总计", "合计", "总量", "总和", "总额"})
        allowed_en.update({"sum", "total"})
    if any(det["is_cross_run"] or (det["operation"] in _DIFFERENCE_OPS and not det["is_input"]) for det in bound_details):
        allowed_cn.update({"情景差值", "跨运行", "跨情景", "情景对比", "结果对比"})
    if any(_valid_year_role(det, "base") for det in bound_details) and (not check_all or all(_valid_year_role(det, "base") for det in bound_details)):
        allowed_cn.update({"基准年", "基年"})
        allowed_en.update({"base", "year"})
    if any(_valid_year_role(det, "comp") for det in bound_details) and (not check_all or all(_valid_year_role(det, "comp") for det in bound_details)):
        allowed_cn.update({"对比年", "比较年"})
        allowed_en.update({"comparison", "year"})

    # Verified directional words (already guaranteed safe by _supports_direction in clause check,
    # and for heading/multi-record prose no direction words are allowed anyway!)
    if not is_heading and len(bound_details) == 1:
        for sign, pattern in _DIRECTIONS.items():
            for match in pattern.finditer(normalized):
                tok = match.group(0)
                if tok.isascii():
                    allowed_en.add(tok.lower())
                else:
                    allowed_cn.add(tok)

    # 7. Verify all ASCII tokens are covered
    for tok in _ASCII_TOKEN_RE.findall(normalized):
        if tok.lower() not in allowed_en:
            return False

    # 8. Remove ASCII tokens & punctuation, then cover every remaining character run
    remainder = _ASCII_TOKEN_RE.sub(" ", normalized)
    remainder = re.sub(r"^\s*[-*•·]+\s*", "", remainder)
    for seg in _PUNCT_STRIP_RE.split(remainder):
        if seg and not _cover_non_ascii(seg, allowed_cn):
            return False
    return True


def _validate_clause(
    clause: str,
    eligible: dict[str, dict],
    details_map: dict[str, dict[str, Any]],
    all_details: list[dict[str, Any]],
    section_details: list[dict[str, Any]],
    *,
    template: dict[str, Any] | None,
) -> bool:
    matches = list(_TOKEN.finditer(clause))
    # Direction check against actual placeholder numeric values
    num_targets = [
        (eligible[m[1]], _numeric_field_value(eligible[m[1]], m[2]))
        for m in matches
        if m[2] in ("value", "original", "original_value", "corrected", "corrected_value")
    ]
    if not _supports_direction(_TOKEN.sub("", clause), num_targets):
        return False

    if not matches:
        bound = section_details or all_details
        return _validate_prose_segment(
            clause,
            bound_details=bound,
            all_details=all_details,
            template=template,
            require_all_records=len(bound) > 1,
        )

    distinct_eids = list(dict.fromkeys(m[1] for m in matches))
    num_fields = {"value", "original", "original_value", "corrected", "corrected_value"}
    num_positions = [(idx, m) for idx, m in enumerate(matches) if m[2] in num_fields]
    if len(num_positions) == 1:
        num_eid = num_positions[0][1][1]
        if any(m[1] != num_eid for m in matches):
            return False
    elif len(num_positions) >= 2:
        for idx, m in enumerate(matches):
            if m[2] in num_fields:
                continue
            next_num = next((nm[1] for n_idx, nm in num_positions if n_idx > idx), None)
            prev_num = next((nm[1] for n_idx, nm in reversed(num_positions) if n_idx < idx), None)
            target_eid = next_num or prev_num
            if m[1] != target_eid:
                return False
            if next_num and re.search(r"与|和|及|对比|\b(?:and|vs|versus)\b", clause[m.end():next((nm.start() for n_idx, nm in num_positions if n_idx > idx), m.end())], re.I):
                return False

    if len(distinct_eids) == 1:
        det = details_map[distinct_eids[0]]
        if len(matches) == 1:
            m = matches[0]
            pre = clause[:m.start()]
            post = clause[m.end():]
            return _validate_prose_segment(
                pre, bound_details=[det], all_details=all_details, field_roles=[(det, m[2])], template=template,
            ) and _validate_prose_segment(
                post,
                bound_details=[det],
                all_details=all_details,
                field_roles=[(det, m[2])],
                template=template,
                after_year_token=(m[2] == "year"),
            )
        # Multiple fields of the SAME evidence item (e.g. E01.value and E01.original_value):
        # bind each pre-token segment to that token's field role.
        prev_end = 0
        prev_field = ""
        for idx, m in enumerate(matches):
            seg = clause[prev_end:m.start()]
            if not _validate_prose_segment(
                seg,
                bound_details=[det],
                all_details=all_details,
                field_roles=[(det, m[2])],
                template=template,
                after_year_token=(idx > 0 and prev_field == "year"),
            ):
                return False
            prev_end = m.end()
            prev_field = m[2]
        tail = clause[prev_end:]
        return _validate_prose_segment(
            tail,
            bound_details=[det],
            all_details=all_details,
            field_roles=[(det, prev_field)],
            template=template,
            after_year_token=(prev_field == "year"),
        )

    # Multiple distinct evidence IDs in the same clause: split on sub-clause conjunctions if possible,
    # otherwise bind pre-token segments strictly to their target token and trailing text to intersection.
    if _SUBCLAUSE_SPLIT_RE.search(clause):
        subclauses = _SUBCLAUSE_SPLIT_RE.split(clause)
        if len(subclauses) > 1 and all(_TOKEN.search(sub) for sub in subclauses if sub.strip()):
            return all(
                _validate_clause(
                    sub,
                    eligible,
                    details_map,
                    all_details,
                    section_details,
                    template=template,
                )
                for sub in subclauses
                if sub.strip()
            )

    prev_end = 0
    prev_field = ""
    bound_list = [details_map[eid] for eid in distinct_eids]
    for idx, m in enumerate(matches):
        det = details_map[m[1]]
        seg = clause[prev_end:m.start()]
        if not _validate_prose_segment(
            seg,
            bound_details=[det],
            all_details=all_details,
            field_roles=[(det, m[2])],
            template=template,
            after_year_token=(idx > 0 and prev_field == "year"),
        ):
            return False
        prev_end = m.end()
        prev_field = m[2]
    tail = clause[prev_end:]
    return _validate_prose_segment(
        tail,
        bound_details=bound_list,
        all_details=all_details,
        template=template,
        after_year_token=(prev_field == "year"),
        require_all_records=True,
    )


def _render_draft(
    draft: Any,
    eligible: dict[str, dict],
    *,
    template: dict[str, Any] | None = None,
    basis: str = "raw",
    require_target: bool = False,
) -> str | None:
    if not isinstance(draft, str) or not draft.strip() or not eligible:
        return None
    prose = _TOKEN.sub("", draft)
    normalized = unicodedata.normalize("NFKC", prose)
    if (
        "{" in normalized
        or "}" in normalized
        or _BARE_NUMBER.search(normalized)
        or _NO_DATA.search(normalized)
        or _TARGET_CLAIM.search(normalized)
        or re.search(r"[<>`\[\]]|https?://", normalized, re.I)
    ):
        return None
    matches = list(_TOKEN.finditer(draft))
    if not matches or not any(match[2] == "value" for match in matches):
        return None
    details_map: dict[str, dict[str, Any]] = {}
    for eid, rec in eligible.items():
        details_map[eid] = _record_scope_details(rec, fallback_id=eid)
    for match in matches:
        record, field = eligible.get(match[1]), match[2]
        if record is None or field not in _TOKEN_FIELDS or not _value_text(record, field):
            return None
        if field in ("corrected", "corrected_value") and details_map[match[1]]["basis"] == "raw":
            return None

    referenced_eids = list(dict.fromkeys(m[1] for m in matches))
    all_details = [details_map[eid] for eid in referenced_eids]

    # Parse lines into headings with hierarchical section scopes
    lines = draft.splitlines()
    heading_re = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*$")
    headings: list[tuple[int, int, str]] = []
    line_eids: list[list[str]] = []
    for idx, line in enumerate(lines):
        hm = heading_re.match(line)
        if hm:
            headings.append((idx, len(hm.group(1)), hm.group(2)))
        line_eids.append([m[1] for m in _TOKEN.finditer(line)])

    # Map each line index to its enclosing heading's records
    line_section_details: list[list[dict[str, Any]]] = [all_details for _ in lines]
    for pos, (h_idx, level, h_text) in enumerate(headings):
        end_idx = len(lines)
        for nh_idx, n_level, _ in headings[pos + 1 :]:
            if n_level <= level:
                end_idx = nh_idx
                break
        sec_eids: list[str] = []
        for j in range(h_idx, end_idx):
            _append_unique(sec_eids, line_eids[j])
        sec_dets = [details_map[eid] for eid in sec_eids] or all_details
        if not _validate_prose_segment(
            _TOKEN.sub("", h_text),
            bound_details=sec_dets,
            all_details=all_details,
            is_heading=True,
            template=template,
            require_all_records=False,
        ):
            return None
        # Also validate any placeholders directly inside the heading
        if line_eids[h_idx] and not _validate_clause(
            h_text, eligible, details_map, all_details, sec_dets, template=template,
        ):
            return None
        for j in range(h_idx + 1, end_idx):
            line_section_details[j] = sec_dets

    # Validate non-heading sentences & clauses
    for idx, line in enumerate(lines):
        if heading_re.match(line) or not line.strip():
            continue
        sec_dets = line_section_details[idx]
        # Sentences end on Chinese/ASCII sentence terminators; comma-separated clauses within
        # the same sentence share the sentence's records if any clause lacks placeholders.
        for sentence in re.split(r"[。！？!?；;]|\.(?!\w)", line):
            if not sentence.strip():
                continue
            sent_eids = list(dict.fromkeys(m[1] for m in _TOKEN.finditer(sentence)))
            sent_dets = [details_map[eid] for eid in sent_eids] or sec_dets
            for clause in re.split(r"[，,]", sentence):
                if not clause.strip():
                    continue
                if not _validate_clause(
                    clause, eligible, details_map, all_details, sent_dets, template=template,
                ):
                    return None

    return _TOKEN.sub(
        lambda match: _reference(eligible[match[1]], fallback_id=match[1])
        if match[2] == "value"
        else _value_text(eligible[match[1]], match[2]),
        draft,
    ).strip()


def _freeze_template(template: dict[str, Any] | None) -> dict[str, Any] | None:
    """Capture immutable structural properties without exemplar numbers."""
    if not template:
        return None
    table_schema = template.get("table_schema") if isinstance(template.get("table_schema"), dict) else {}
    return {
        "id": str(template.get("id") or ""),
        "name": str(template.get("name") or template.get("id") or ""),
        "source_file": str(template.get("source_file") or ""),
        "uploaded_at": str(template.get("uploaded_at") or ""),
        "modes": [str(m) for m in (template.get("modes") or ["reference"]) if str(m).strip()],
        "sections": [str(s).strip() for s in (template.get("sections") or []) if str(s).strip()],
        "style_notes": str(template.get("style_notes") or "").strip(),
        "columns": [str(c).strip() for c in (table_schema.get("columns") or []) if str(c).strip()],
    }


def _scope_summary_line(
    records: list[dict],
    *,
    basis: str,
    require_target: bool,
    include_basis_target: bool = True,
) -> str:
    details_list = [_record_scope_details(rec) for rec in records]
    scenarios: list[str] = []
    regions: list[str] = []
    sectors: list[str] = []
    years: list[str] = []
    any_diag = False
    for det in details_list:
        _append_unique(scenarios, det["scenarios"])
        _append_unique(regions, det["regions"])
        _append_unique(sectors, det["sectors"])
        if det["year_display"] and det["year_display"] not in years:
            years.append(det["year_display"])
        if det["is_diagnostic"]:
            any_diag = True

    parts: list[str] = []
    if include_basis_target:
        basis_label = "校正数据 (corrected)" if basis == "corrected" else "原始数据 (raw)"
        target_label = "目标约束：仅限目标满足运行" if require_target else "目标约束：允许诊断与情景分析"
        parts.extend([f"口径：{basis_label}", target_label])
    if scenarios:
        parts.append(f"情景：{_plain('、'.join(scenarios))}")
    if regions:
        parts.append(f"地区：{_plain('、'.join(regions))}")
    if sectors:
        parts.append(f"部门：{_plain('、'.join(sectors))}")
    if years:
        parts.append(f"年份：{_plain('、'.join(years))}")
    if any_diag:
        parts.append("注：包含仅供诊断（目标未满足）数据")
    return " · ".join(parts)


def _dedup_sections(sections: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for sec in sections:
        cleaned = str(sec or "").strip()
        norm = _norm_text(cleaned)
        if cleaned and norm not in seen:
            seen.add(norm)
            out.append(cleaned)
    return out


def _safe_template_heading(
    sec: str,
    eligible_details: list[dict[str, Any]],
    template: dict[str, Any],
) -> tuple[str, bool]:
    """Return (safe_heading_text, had_misleading_scope)."""
    plain_sec = _plain(sec)
    if _TARGET_CLAIM.search(unicodedata.normalize("NFKC", sec)) and (
        not eligible_details or any(not d["is_target_achieved"] for d in eligible_details)
    ):
        return "经查证的结果", True
    if eligible_details and not _validate_prose_segment(
        sec,
        bound_details=eligible_details,
        all_details=eligible_details,
        is_heading=True,
        template=template,
    ):
        return "经查证的结果", True
    return plain_sec, False


def _apply_template_presentation(
    body: str,
    eligible: dict[str, dict],
    require_target: bool,
    template: dict[str, Any] | None,
    basis: str,
) -> str:
    if not template:
        return body
    raw_sections = template.get("sections") or []
    sections = _dedup_sections(raw_sections)
    eligible_list = list(eligible.values())
    eligible_details = [_record_scope_details(rec, fallback_id=eid) for eid, rec in eligible.items()]
    primary_raw = sections[0] if sections else (template.get("name") or "")
    heading, heading_warn = _safe_template_heading(primary_raw, eligible_details, template) if primary_raw else ("", False)

    # Extract headings already rendered inside body and strip redundant leading heading matching primary
    heading_line_re = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*$")
    body_lines = body.splitlines()
    if heading and body_lines:
        first_hm = heading_line_re.match(body_lines[0])
        if first_hm and _norm_text(first_hm.group(2)) == _norm_text(heading):
            body_lines = body_lines[1:]
            while body_lines and not body_lines[0].strip():
                body_lines.pop(0)
    clean_body = "\n".join(body_lines)
    rendered_headings = {
        _norm_text(m.group(2))
        for line in body_lines
        for m in [heading_line_re.match(line)]
        if m
    }
    if heading:
        rendered_headings.add(_norm_text(heading))

    lines: list[str] = []
    if heading:
        lines.append(f"# {heading}")
    scope_line = _scope_summary_line(eligible_list, basis=basis, require_target=require_target)
    lines.append(f"报告模板：{_plain(template['name'])} · {scope_line}")
    if heading_warn:
        lines.append("注意：模板章节名称仅作结构参考，实际筛选条件、年份与目标状态以本行及下列查证记录为准。")
    if clean_body:
        lines.append(clean_body)
    if len(sections) > 1:
        for sec in sections[1:]:
            sec_heading, sec_warn = _safe_template_heading(sec, eligible_details, template)
            if _norm_text(sec_heading) in rendered_headings:
                continue
            rendered_headings.add(_norm_text(sec_heading))
            lines.append(f"## {sec_heading}")
            if sec_warn:
                lines.append("注意：模板章节名称仅作结构参考，实际数据范围与结论见上述查证数值及数据来源与计算明细。")
            elif eligible:
                lines.append("参见上述查证数值及数据来源与计算明细。")
            else:
                lines.append("暂无满足约束的可用证据，详情见数据来源与计算明细。")
    return "\n\n".join(part for part in lines if part)


def _fallback(eligible: dict[str, dict], require_target: bool, *, template: dict[str, Any] | None = None, basis: str = "raw") -> str:
    if not eligible:
        if require_target:
            core = "没有满足目标约束且可用于回答的数值证据。请查看数据来源与计算明细。"
        else:
            core = "没有可用于回答的数值证据。请查看数据来源与计算明细中的查询状态和缺失条件。"
        return _apply_template_presentation(core, eligible, require_target, template, basis) if template else core
    shown = list(eligible.items())[:20]
    bullets = [f"- {_reference(record, fallback_id=eid)}" for eid, record in shown]
    if len(eligible) > len(shown):
        bullets.append("其余记录见结果表与数据来源与计算明细。")
    if template:
        core = "\n".join(bullets)
        return _apply_template_presentation(core, eligible, require_target, template, basis)
    scope_line = _scope_summary_line([rec for _, rec in shown], basis=basis, require_target=require_target)
    lines = ["## 经查证的结果", "", scope_line, "", *bullets]
    return "\n".join(lines)


_RESULT_COLUMNS = ["证据编号", "指标", "年份", "数值", "单位", "数据口径", "原始值", "校正值", "证据链接"]
_APPENDIX_COLUMNS = ["编号", "类别", "字段", "内容"]


def _map_template_row(columns: list[str], record: dict[str, Any]) -> dict[str, Any]:
    alias_lookup: dict[str, str] = {}
    for canonical, aliases in agent_assets.COLUMN_ALIASES.items():
        for alias in aliases:
            alias_lookup[agent_assets._norm_key(alias)] = canonical

    operands = record.get("operands") if isinstance(record.get("operands"), list) else []
    op_by_year = {
        str(op["year"]): op["value"]
        for op in operands
        if isinstance(op, dict) and op.get("year") is not None and op.get("value") is not None
    }
    details = _record_scope_details(record)

    def dim_val(name: str) -> str:
        if name == "region" and details["regions"]:
            return "、".join(details["regions"])
        if name == "sector" and details["sectors"]:
            return "、".join(details["sectors"])
        val = record.get(name)
        if val not in (None, ""):
            return _display(val)
        return ""

    row: dict[str, Any] = {}
    for col in columns:
        stripped = col.strip()
        if _YEAR_STR.fullmatch(stripped):
            if str(record.get("year") or "") == stripped:
                row[col] = record.get("value")
            elif stripped in op_by_year:
                row[col] = op_by_year[stripped]
            else:
                row[col] = ""
            continue
        norm = agent_assets._norm_key(col)
        canonical = alias_lookup.get(norm, "")
        if norm in {"证据编号", "evidenceid", "id"}:
            row[col] = record["id"]
        elif norm in {"原始值", "original", "originalvalue"}:
            row[col] = _pick(record, "original_value", "original")
        elif norm in {"校正值", "corrected", "correctedvalue"}:
            row[col] = _pick(record, "corrected_value", "corrected")
        elif norm in {"数据口径", "口径", "basis"}:
            row[col] = record.get("basis", "")
        elif norm in {"运行id", "runid"}:
            row[col] = record.get("run_id", "")
        elif norm in {"结果id", "resultid"}:
            row[col] = record.get("result_id", "")
        elif norm in {"来源文件", "sourcefile", "resultfile"}:
            row[col] = record.get("source_file", "")
        elif norm in {"目标状态", "targetstatus"}:
            row[col] = record.get("target_status", "")
        elif norm in {"公式", "formula"}:
            row[col] = record.get("formula", "")
        elif canonical == "metric":
            row[col] = record["label"]
        elif canonical == "region":
            row[col] = dim_val("region")
        elif canonical == "sector":
            row[col] = dim_val("sector")
        elif canonical == "year":
            row[col] = record.get("year", "")
        elif canonical == "value":
            row[col] = record.get("value")
        elif canonical == "unit":
            row[col] = record.get("unit", "")
        elif canonical == "note":
            row[col] = f"[{record['id']}] {record.get('basis', '')} {record.get('target_status', '')}".strip()
        else:
            row[col] = ""
    return row


def _append_appendix_field(appendix_rows: list[dict], identifier: str, kind: str, field: str, value: Any) -> None:
    text = _display(value)
    chunks = [text[start : start + 16000] for start in range(0, len(text), 16000)] or [""]
    for idx, chunk in enumerate(chunks, 1):
        name = field if len(chunks) == 1 else f"{field} ({idx}/{len(chunks)})"
        appendix_rows.append(dict(zip(_APPENDIX_COLUMNS, (identifier, kind, name, chunk))))


def _artifacts(
    records: dict,
    eligible: dict,
    calls: list[dict],
    report_url: str,
    template: dict[str, Any] | None = None,
) -> list[dict]:
    result_rows = []
    for identifier, record in eligible.items():
        result_rows.append(
            dict(
                zip(
                    _RESULT_COLUMNS,
                    (
                        identifier,
                        record["label"],
                        record["year"],
                        record["value"],
                        record["unit"],
                        record.get("basis"),
                        _pick(record, "original_value", "original"),
                        _pick(record, "corrected_value", "corrected"),
                        record["evidence_url"],
                    ),
                )
            )
        )

    appendix_rows: list[dict] = []
    for identifier, record in records.items():
        for field, value in record.items():
            _append_appendix_field(appendix_rows, identifier, "证据", field, value)
        operands = record.get("operands")
        if isinstance(operands, list):
            for op_idx, operand in enumerate(operands, 1):
                if isinstance(operand, dict):
                    _append_appendix_field(appendix_rows, identifier, "证据", f"operand_{op_idx}", operand)

    for call in calls:
        identifier = str(call.get("id") or "")
        for field, value in call.items():
            _append_appendix_field(appendix_rows, identifier, "工具调用", field, value)

    if not appendix_rows:
        appendix_rows.append(dict(zip(_APPENDIX_COLUMNS, ("", "报告", "状态", "没有已记录的证据或工具调用。"))))

    citation = {"label": APPENDIX_TITLE, "url": report_url}
    artifacts = []
    if result_rows:
        artifacts.append(
            {
                "type": "table",
                "title": RESULTS_TITLE,
                "columns": _RESULT_COLUMNS,
                "rows": result_rows,
                "citation": citation,
            }
        )
        tpl_columns = (template or {}).get("columns") or []
        if tpl_columns:
            tpl_title = f"按模板填充 · {template['name']}"
            if tpl_title in {RESULTS_TITLE, APPENDIX_TITLE}:
                tpl_title = f"模板结果 · {template['id']}"
            artifacts.append(
                {
                    "type": "table",
                    "title": tpl_title,
                    "columns": list(tpl_columns),
                    "rows": [_map_template_row(list(tpl_columns), record) for record in eligible.values()],
                    "citation": citation,
                }
            )
    artifacts.append(
        {
            "type": "table",
            "title": APPENDIX_TITLE,
            "columns": _APPENDIX_COLUMNS,
            "rows": appendix_rows,
            "citation": citation,
        }
    )
    return artifacts


def _directory() -> Path:
    root = agent_assets.PATHS.data.resolve()
    directory = root / "agent" / "reports"
    if not directory.resolve().is_relative_to(root):
        raise ValueError("报告目录超出当前数据目录。")
    return directory


def _short_summary_text(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    text = re.sub(r"^#{1,6}\s*", "", text)
    if len(text) > limit:
        return text[: limit - 1].rstrip() + "…"
    return text


def _report_summary(payload: dict[str, Any]) -> dict[str, Any]:
    answer = str(payload.get("answer") or "")
    lines = [line.strip() for line in answer.splitlines() if line.strip()]
    title = ""
    heading_index = None
    for index, line in enumerate(lines):
        heading = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
        if heading:
            title = heading.group(1)
            heading_index = index
            break
    if not title and lines:
        title = re.sub(r"^[-*•]\s*", "", lines[0])
    template = payload.get("template") if isinstance(payload.get("template"), dict) else {}
    if not title:
        title = str(template.get("name") or "智能体报告")
    summary_lines = lines[heading_index + 1:] if heading_index is not None else lines
    summary_source = " ".join(re.sub(r"^#{1,6}\s*", "", line) for line in summary_lines)
    return {
        "report_id": str(payload.get("report_id") or ""),
        "created_at": str(payload.get("created_at") or ""),
        "title": _short_summary_text(title, 80),
        "summary": _short_summary_text(summary_source, 160),
        "template_id": str(payload.get("template_id") or ""),
        "template_name": str(template.get("name") or ""),
        "basis": str(payload.get("basis") or ""),
        "require_target": bool(payload.get("require_target")),
        "answer_source": str(payload.get("answer_source") or ""),
        "evidence_count": len(payload.get("evidence") or []),
        "artifact_count": len(payload.get("artifacts") or []),
        "report_url": str(payload.get("report_url") or f"/api/agent/reports/{payload.get('report_id') or ''}"),
    }


@lru_cache(maxsize=512)
def _summary_from_stat(path_text: str, mtime_ns: int, size: int) -> dict[str, Any] | None:
    """Parse one report file once per (path, mtime_ns, size) combination."""
    path = Path(path_text)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or not _ID.fullmatch(str(payload.get("report_id") or "")):
        return None
    if payload.get("report_id") != path.stem or payload.get("version") != 1:
        return None
    return _report_summary(payload)


def clear_report_summary_cache() -> None:
    _summary_from_stat.cache_clear()


def list_reports(limit: int = 200) -> list[dict[str, Any]]:
    """Return lightweight, newest-first summaries without report bodies or paths."""
    folder = _directory()
    if not folder.is_dir():
        return []
    folder_resolved = folder.resolve()
    items: list[dict[str, Any]] = []
    for path in folder.iterdir():
        if not path.is_file() or path.suffix.lower() != ".json" or not _ID.fullmatch(path.stem):
            continue
        try:
            resolved = path.resolve()
            if resolved.parent != folder_resolved or resolved.name != path.name:
                continue
            stat = resolved.stat()
        except OSError:
            continue
        summary = _summary_from_stat(str(resolved), int(stat.st_mtime_ns), int(stat.st_size))
        if summary is not None:
            items.append(dict(summary))
    items.sort(key=lambda item: (item.get("created_at", ""), item.get("report_id", "")), reverse=True)
    return items[: max(1, int(limit))]


def create_report(
    *,
    question: str,
    draft: str = "",
    evidence: Any = (),
    trace: Any = (),
    template_id: str = "",
    basis: str = "raw",
    require_target: bool = False,
) -> dict:
    """Freeze tool evidence, validate the draft, and publish one immutable report."""
    if basis == "":
        basis = "raw"
    if basis not in ("raw", "corrected"):
        raise ValueError("basis must be raw or corrected.")
    if not isinstance(require_target, bool):
        raise ValueError("require_target must be a boolean.")
    if not isinstance(template_id, str):
        raise ValueError("所选报告模板无效。")
    template_id = template_id.strip()
    loaded_template = agent_assets.load_template(template_id) if template_id else None
    if template_id and loaded_template is None:
        raise ValueError("所选报告模板不存在。")
    frozen_template = _freeze_template(loaded_template)

    report_id = uuid.uuid4().hex
    report_url = f"/api/agent/reports/{report_id}"
    records = _canonical_records(evidence, report_id, basis=basis)
    calls = _canonical_trace(trace)
    eligible = {key: record for key, record in records.items() if _available(record, require_target, basis=basis)}

    rendered = _render_draft(
        draft,
        eligible,
        template=frozen_template,
        basis=basis,
        require_target=require_target,
    )
    if rendered is not None:
        answer = _apply_template_presentation(rendered, eligible, require_target, frozen_template, basis)
        answer_source = "validated_draft"
    else:
        answer = _fallback(eligible, require_target, template=frozen_template, basis=basis)
        answer_source = "deterministic"

    report = {
        "version": 1,
        "report_id": report_id,
        "report_url": report_url,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "question": question,
        "answer": answer,
        "answer_source": answer_source,
        "template_id": template_id,
        "basis": basis,
        "require_target": require_target,
        "template": frozen_template,
        "artifacts": _artifacts(records, eligible, calls, report_url, template=frozen_template),
        "evidence": list(records.values()),
        "tools": calls,
    }
    folder = _directory()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{report_id}.json"
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as stream:
            temp = Path(stream.name)
            json.dump(report, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        # Atomic, exclusive publication. A collision cannot overwrite a report.
        os.link(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return report


def load_report(report_id: str) -> dict:
    if not isinstance(report_id, str) or not _ID.fullmatch(report_id):
        raise ValueError("报告 ID 无效。")
    folder = _directory()
    path = folder / f"{report_id}.json"
    if path.resolve() != folder.resolve() / path.name:
        raise FileNotFoundError("报告不存在。")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise FileNotFoundError("报告不存在。") from None
    if not isinstance(payload, dict) or payload.get("report_id") != report_id or payload.get("version") != 1:
        raise ValueError("报告记录无效。")
    return payload


def load_evidence(report_id: str, evidence_id: str) -> dict:
    if not isinstance(evidence_id, str) or not _EVIDENCE_ID.fullmatch(evidence_id):
        raise ValueError("报告证据编号无效。")
    report = load_report(report_id)
    for item in report.get("evidence") or []:
        if isinstance(item, dict) and (item.get("id") == evidence_id or item.get("evidence_id") == evidence_id):
            return item
    raise FileNotFoundError("报告证据不存在。")
