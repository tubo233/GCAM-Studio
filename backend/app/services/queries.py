from __future__ import annotations

import copy
import json
import math
import re
from collections import defaultdict
from dataclasses import asdict
import subprocess
import uuid
from pathlib import Path
from typing import Any, Iterable

from lxml import etree

from ..config import PATHS, SETTINGS, alias_path, env_for_tools, require_file
from .catalog import build_catalog
from .agent_assets import (
    AGGREGATE_LABELS,
    MetricAggregationError,
    _REGION_KEYS,
    _norm_metric,
    _norm_unit,
    apply_corrections_long,
)
from .processes import JobCancelled, run_streaming


def _load_query_root() -> etree._Element:
    return etree.parse(str(PATHS.main_queries)).getroot()


def _find_leaf_nodes(root: etree._Element) -> list[etree._Element]:
    leaves: list[etree._Element] = []

    def walk(node: etree._Element) -> None:
        for child in node:
            if not isinstance(child.tag, str):
                continue
            if child.tag == "queryGroup":
                walk(child)
            else:
                leaves.append(child)

    walk(root)
    return leaves


def get_db_regions(db_path: Path, process_cb=None, log_path: Path | None = None) -> list[str]:
    """Read the region names from a GCAM BaseX database."""
    try:
        basex = PATHS.root / "libs" / "jars" / "BaseX-9.5.2.jar"
        parent = alias_path(db_path.parent)
        cmd = [
            SETTINGS.java,
            f"-Dorg.basex.DBPATH={parent}",
            "-cp",
            str(alias_path(basex)),
            "org.basex.BaseX",
            "-c",
            f"OPEN {db_path.name}",
            "-q",
            "concat('GCAM_REGIONS:',string-join(collection()/scenario/world/*[@type='region']/@name/string(), '|'))",
        ]
        output = log_path or (db_path.parent / "regions.log")
        code = run_streaming(cmd, cwd=alias_path(PATHS.root), env=env_for_tools(SETTINGS),
                             log_path=output, process_cb=process_cb, timeout=300)
        text = output.read_text(encoding="utf-8").strip()
        if code == 0 and "GCAM_REGIONS:" in text:
            return [r for r in text.rsplit("GCAM_REGIONS:", 1)[1].strip().split("|") if r]
    except JobCancelled:
        raise
    except Exception:
        pass
    # Fallback: a safe union of all known regions/provinces/grids.
    regions: list[str] = []
    for rel in ("common/GCAM_region_names.csv", "gcam-china/province_names_mappings.csv"):
        p = PATHS.extdata / rel
        if not p.is_file():
            continue
        try:
            h = __import__("backend.app.services.csv_engine", fromlist=["read_dataframe"]).read_header(p)
            df = __import__("backend.app.services.csv_engine", fromlist=["read_dataframe"]).read_dataframe(p, h)
            col = "region" if "region" in df.columns else ("province" if "province" in df.columns else "")
            if col:
                regions.extend([str(v) for v in df[col].tolist() if str(v)])
        except Exception:
            pass
    for extra in ("Central China Grid", "China Southern Power Grid", "East China Grid", "North China Grid", "Northeast China Grid", "Northwest China Grid"):
        if extra not in regions:
            regions.append(extra)
    return list(dict.fromkeys(regions))


def build_filtered_query_file(query_ids: list[str], out_path: Path, regions: list[str] | None = None) -> int:
    """Write a batch-compatible query file (``<aQuery>`` wrappers).

    ModelInterface's batch mode does not accept the GUI's nested ``<queryGroup>``
    structure, so each selected query is wrapped in an ``<aQuery>`` with the
    database's region list.
    """
    root = _load_query_root()
    leaves = _find_leaf_nodes(root)
    selected = set(query_ids)
    new_root = etree.Element("queries")
    count = 0
    for i, leaf in enumerate(leaves, start=1):
        qid = f"q{i:04d}"
        title = leaf.get("title") or leaf.get("name") or ""
        if qid not in selected and title not in selected:
            continue
        a = etree.SubElement(new_root, "aQuery")
        for r in regions or []:
            etree.SubElement(a, "region", name=str(r))
        a.append(copy.deepcopy(leaf))
        count += 1
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(etree.tostring(new_root, pretty_print=True, xml_declaration=True, encoding="UTF-8"))
    return count


def run_queries(
    run_id: str,
    db_path: Path,
    query_ids: list[str],
    out_dir: Path,
    log_fn=None,
    process_cb=None,
    stop_year: int | None = None,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    query_file = out_dir / "selected_queries.xml"
    regions = get_db_regions(db_path, process_cb=process_cb, log_path=out_dir / "regions.log")
    if log_fn:
        log_fn(f"从数据库读取区域：{len(regions)} 个")
    n = build_filtered_query_file(query_ids, query_file, regions=regions)
    if n == 0:
        raise ValueError("没有选择任何查询")
    out_csv = out_dir / "results.csv"
    from xml.sax.saxutils import escape
    batch = f"""<ModelInterfaceBatch>
  <class name="ModelInterface.ModelGUI2.DbViewer">
    <command name="XMLDB Batch File">
      <queryFile>{escape(alias_path(query_file).as_posix())}</queryFile>
      <outFile>{escape(alias_path(out_csv).as_posix())}</outFile>
      <xmldbLocation>{escape(alias_path(db_path).as_posix())}</xmldbLocation>
      <batchQueryResultsInDifferentSheets>false</batchQueryResultsInDifferentSheets>
      <batchQueryIncludeCharts>false</batchQueryIncludeCharts>
      <batchQuerySplitRunsInDifferentSheets>false</batchQuerySplitRunsInDifferentSheets>
      <batchQueryReplaceResults>true</batchQueryReplaceResults>
    </command>
  </class>
</ModelInterfaceBatch>
"""
    batch_file = out_dir / "batch.xml"
    batch_file.write_text(batch, encoding="utf-8")
    log_file = out_dir / "model_interface.log"
    require_file(SETTINGS.java, "java.exe")
    require_file(PATHS.model_interface_jar, "ModelInterface.jar")
    classpath = str(alias_path(PATHS.root / "libs" / "jars" / "*")) + ";" + str(alias_path(PATHS.model_interface_jar))
    cmd = [
        SETTINGS.java,
        "-Xmx8g",
        "-cp",
        classpath,
        "ModelInterface.InterfaceMain",
        "-b",
        str(alias_path(batch_file)),
        "-l",
        str(alias_path(log_file)),
    ]
    if log_fn:
        log_fn("运行 ModelInterface：" + " ".join(cmd))
    out_csv.unlink(missing_ok=True)
    returncode = run_streaming(cmd, cwd=alias_path(PATHS.root), env=env_for_tools(SETTINGS),
                               log_path=out_dir / "java.log", log_fn=log_fn, process_cb=process_cb, timeout=7200)
    if returncode != 0:
        raise RuntimeError(f"ModelInterface 查询失败，退出码 {returncode}；日志：{log_file}")
    if not out_csv.exists():
        raise RuntimeError(f"ModelInterface 没有生成结果文件。日志：{log_file}")
    if stop_year is not None:
        trim_result_years(out_csv, stop_year)
    rows = parse_result_csv(out_csv)
    if not rows:
        raise RuntimeError(f"查询没有返回数据；请核对查询与区域。日志：{log_file}")
    return {
        "csv": str(out_csv),
        "rows": len(rows),
        "queries": n,
        "log": str(log_file),
        "data": rows[:5000],
        "calculated_through": stop_year,
    }


def trim_result_years(path: Path, last_year: int) -> None:
    """GCAM may export initialized future values even when those years were not run."""
    import csv

    temporary = path.with_suffix(".trim.tmp")
    keep = None
    with path.open("r", encoding="utf-8-sig", newline="") as source, temporary.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output, lineterminator="\n")
        for row in csv.reader(source):
            if row and row[0].strip().lower() == "scenario":
                keep = [i for i, column in enumerate(row) if not re.fullmatch(r"(19|20|21)\d{2}", column.strip()) or int(column) <= last_year]
            elif len([value for value in row if value.strip()]) == 1:
                keep = None
            writer.writerow([row[i] if i < len(row) else "" for i in keep] if keep is not None and len(row) > 1 else row)
    temporary.replace(path)


def parse_result_csv(path: Path, *, include_block: bool = False) -> list[dict[str, Any]]:
    """Parse ModelInterface batch CSV which may contain multiple titled sections."""
    import csv

    rows: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        header: list[str] | None = None
        section = ""
        block = 0
        for raw in reader:
            if not raw:
                continue
            first = raw[0].strip()
            if first.startswith('"') and first.endswith('"'):
                first = first[1:-1]
            # A title line is a single non-empty cell followed by a header line starting with scenario
            if first and len([c for c in raw if c.strip()]) == 1 and not first.lower().startswith("scenario"):
                section = first
                header = None
                continue
            if first.lower() == "scenario":
                header = [c.strip() for c in raw]
                labels = [c.casefold() for c in header if c]
                if len(labels) != len(set(labels)):
                    raise ValueError("Duplicate columns in the result CSV.")
                block += 1
                continue
            if header and len(raw) >= 2:
                if len(raw) > len(header) and any(str(c).strip() for c in raw[len(header):]):
                    raise ValueError("Malformed row in the result CSV.")
                rec = {header[i]: raw[i] for i in range(min(len(header), len(raw))) if header[i]}
                rec["__section"] = section
                if include_block:
                    rec["__section_block"] = block
                rows.append(rec)
    return rows


_YEAR_COLUMN = re.compile(r"(?:19|20|21)\d{2}")
_NON_ADDITIVE_TITLE = re.compile(
    r"\b(?:prices?|rates?|shares?|ratios?|intensit(?:y|ies)|efficienc(?:y|ies)|"
    r"concentration|temperature|forcing|yield|productivity|cost\s+per|capacity\s+factor|"
    r"load\s+factor|utilization|average|index|elasticity|multiplier|coefficients?|"
    r"per\s+capita|per\s+unit|unit\s+cost|leveli[sz]ed\s+cost|lcoe|abatement\s+cost|"
    r"shadow\s+price|carbon\s+tax|tax\s+rate|discount\s+rate|markup|margin)\b"
    r"|价格|碳价|电价|油价|气价|煤价|单价|增速|增长率|占比|份额|比例|强度|浓度|效率|温度|人均|比率|税率|负荷率|利用率|折现率|指数|平均|系数|乘数|单位成本|平准化成本|边际减排成本",
    re.IGNORECASE,
)
_NON_ADDITIVE_UNIT = re.compile(
    r"%|°|/\s*cap|\b(?:percent|percentage|fraction|ratio|ppm|ppb|pje|index|dimensionless|unitless|"
    r"deg\s*[cf]|celsius|kelvin|fahrenheit|ph)\b|^(?:val|na|n/a|none|1|k|-)$",
    re.IGNORECASE,
)
_AGGREGATES = AGGREGATE_LABELS | {
    "all regions", "all sectors", "all fuels", "all technologies", "all markets",
    "all commodities", "all industries", "all crops", "subtotal", "sub-total",
    "grand total", "national total", "regional total", "rest of china",
}
_AGGREGATE_PATTERN = re.compile(
    r"^(?:(?:grand|national|regional)\s+|sub[-\s]*)?total$|^all\s+(?:regions|sectors|fuels|technologies|markets|commodities|industries|crops|categories)$"
)
_CHINA_NATIONAL = {"china", "中国"}
_CHINA_GRIDS = {
    "central china grid",
    "china southern power grid",
    "east china grid",
    "north china grid",
    "northeast china grid",
    "northwest china grid",
    "华中电网", "南方电网", "华东电网", "华北电网", "东北电网", "西北电网",
}
_CHINA_PROVINCES_BASE = {
    "ah", "bj", "cq", "fj", "gd", "gs", "gx", "gz", "ha", "hb", "he", "hi", "hk",
    "hl", "hn", "jl", "js", "jx", "ln", "mc", "nm", "nx", "qh", "sc", "sd", "sh",
    "sn", "sx", "tj", "xj", "xz", "yn", "zj",
    "anhui", "beijing", "chongqing", "fujian", "guangdong", "gansu", "guangxi",
    "guizhou", "henan", "hubei", "hebei", "hainan", "hong kong", "heilongjiang",
    "hunan", "jilin", "jiangsu", "jiangxi", "liaoning", "macau", "inner mongolia",
    "neimenggu", "ningxia", "qinghai", "sichuan", "shandong", "shanghai", "shaanxi",
    "shanxi", "tianjin", "xinjiang", "tibet", "xizang", "yunnan", "zhejiang",
    "安徽", "北京", "重庆", "福建", "广东", "甘肃", "广西", "贵州", "河南", "湖北",
    "河北", "海南", "香港", "黑龙江", "湖南", "吉林", "江苏", "江西", "辽宁", "澳门",
    "内蒙古", "宁夏", "青海", "四川", "山东", "上海", "陕西", "山西", "天津", "新疆",
    "西藏", "云南", "浙江",
}


def _china_provinces() -> set[str]:
    provinces = set(_CHINA_PROVINCES_BASE)
    mapping = PATHS.extdata / "gcam-china" / "province_names_mappings.csv"
    if mapping.is_file():
        try:
            from . import csv_engine

            header = csv_engine.read_header(mapping)
            frame = csv_engine.read_dataframe(mapping, header)
            for col in ("province", "province.name", "region", "name"):
                if col in frame.columns:
                    provinces.update(
                        _norm_metric(val)
                        for val in frame[col].tolist()
                        if str(val).strip()
                    )
        except Exception:
            pass
    return provinces


def metric_is_non_additive(section: str, unit: str) -> bool:
    unit = _norm_unit(unit).casefold()
    if _NON_ADDITIVE_TITLE.search(section) or _NON_ADDITIVE_UNIT.search(unit):
        return True
    # Physical flows per time remain additive over disjoint regions or sectors.
    # Other denominators, including energy, people and area, have no such rule.
    parts = re.split(r"\s*(?:/|\bper\b)\s*", unit)
    return len(parts) > 1 and not (
        len(parts) == 2 and parts[1] in {"yr", "year", "a", "years", "yrs", "day", "d", "hour", "hr", "h", "s"}
    ) or bool(re.search(r"[−-]1\b|⁻¹", unit))


def result_cells(
    records: list[dict[str, Any]],
    *,
    year_keys: tuple[str, ...] = (),
    default_unit: str = "",
    value_column: str = "",
) -> list[dict[str, Any]]:
    """Normalize wide and long result rows into numeric source cells with their full grain."""
    cells = []
    val_col = value_column.casefold().strip()
    fallback_unit = _norm_unit(default_unit)
    for rec in records:
        columns = {str(key).casefold().strip(): key for key in rec}
        wide = [key for key in columns if _YEAR_COLUMN.fullmatch(key)]
        if wide:
            values = [(key, columns[key]) for key in wide if not year_keys or key in year_keys]
            excluded_val = set()
        elif "year" in columns and (val_col or "value") in columns:
            target_val_key = val_col or "value"
            year = str(rec[columns["year"]]).strip()
            values = [(year, columns[target_val_key])] if _YEAR_COLUMN.fullmatch(year) else []
            excluded_val = {target_val_key}
        else:
            continue
        dimensions = {
            key: str(rec[column] or "").strip()
            for key, column in columns.items()
            if key not in {"__section", "__section_block", "unit", "units", "year", "value"} | excluded_val
            and key not in wide
        }
        units_val = _norm_unit(rec.get(columns.get("units"), "")) if "units" in columns else ""
        unit_val = _norm_unit(rec.get(columns.get("unit"), "")) if "unit" in columns else ""
        unit_conflict = bool(units_val and unit_val and units_val != unit_val)
        unit = units_val or unit_val or fallback_unit
        for year, column in values:
            raw_value = rec[column]
            if isinstance(raw_value, bool):
                value = math.nan
            else:
                try:
                    value = float(raw_value)
                except (ValueError, TypeError, OverflowError):
                    value = math.nan
            cell = {
                "section": rec.get("__section", ""),
                "block": rec.get("__section_block", 0),
                "dimensions": dimensions,
                "unit": unit,
                "year": int(year),
                "value_key": column,
                "value": value if math.isfinite(value) else None,
            }
            if unit_conflict:
                cell["__unit_conflict"] = True
            cells.append(cell)
    return cells


def cell_coordinates(cell: dict[str, Any], *, ignore_scenario: bool = False) -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted(
            (key, _norm_metric(value))
            for key, value in cell["dimensions"].items()
            if not (ignore_scenario and key == "scenario")
        )
    )


def aggregate_metric(
    cells: list[dict[str, Any]],
    *,
    allow_unknown_single: bool = False,
    spatial_sum: bool = False,
    ignore_scenario: bool = False,
) -> tuple[float, str]:
    """Sum compatible source cells at one year and grain, or read a singleton directly."""
    if not cells:
        raise MetricAggregationError("missing_data", "No rows match the selected year and filters.")
    if len({cell["block"] for cell in cells}) != 1:
        raise MetricAggregationError("ambiguous_section", "The section title identifies more than one table.")
    if any(
        cell["value"] is None or isinstance(cell["value"], bool) or not math.isfinite(cell["value"])
        for cell in cells
    ):
        raise MetricAggregationError("missing_data", "The selection contains missing or invalid numbers.")
    if any(cell.get("__unit_conflict") for cell in cells):
        raise MetricAggregationError("incompatible_units", "The selection has conflicting unit columns.")
    units = {_norm_unit(cell["unit"]) for cell in cells}
    if len(units) != 1 or ("" in units and (len(cells) > 1 or not allow_unknown_single)):
        raise MetricAggregationError("incompatible_units", "The selection needs one explicit, consistent unit.")
    unit = next(iter(units))
    coordinates = [cell_coordinates(cell, ignore_scenario=ignore_scenario) for cell in cells]
    if len(set(coordinates)) != len(cells):
        raise MetricAggregationError("ambiguous_grain", "The selection contains duplicate rows at the same grain.")
    dimensions = defaultdict(set)
    for coordinate in coordinates:
        for key, value in coordinate:
            dimensions[key].add(value)
    if len({tuple(key for key, _ in coordinate) for coordinate in coordinates}) > 1 or (
        not ignore_scenario and len(dimensions["scenario"]) > 1
    ):
        raise MetricAggregationError("ambiguous_grain", "Filter to one scenario and a consistent set of dimensions.")
    provinces = _china_provinces()
    for key, members in dimensions.items():
        if len(members) > 1:
            if "" in members or members & _AGGREGATES or any(_AGGREGATE_PATTERN.fullmatch(m) for m in members):
                raise MetricAggregationError(
                    "double_counting",
                    "The selection mixes totals or missing scope with detail, or overlaps aggregates.",
                )
            if key in _REGION_KEYS:
                has_china = bool(members & _CHINA_NATIONAL)
                has_grid = bool(members & _CHINA_GRIDS)
                has_province = bool(members & provinces)
                if (has_china and (has_province or has_grid)) or (has_grid and has_province):
                    raise MetricAggregationError(
                        "double_counting",
                        "The selection mixes China national, regional grid, and provincial rows.",
                    )
    if (spatial_sum or len(cells) > 1) and metric_is_non_additive(cells[0]["section"], unit):
        raise MetricAggregationError("non_additive", "This metric cannot be summed. Select a single observation per year.")
    try:
        total = math.fsum(cell["value"] for cell in cells)
    except OverflowError:
        raise MetricAggregationError("invalid_value", "The sum exceeds the numeric range.") from None
    if not math.isfinite(total):
        raise MetricAggregationError("invalid_value", "The sum exceeds the numeric range.")
    return total, unit


def _match_hit_for_cell(cell: dict[str, Any], file_hits: list[Any]) -> Any | None:
    dims = {str(k).casefold().strip(): v for k, v in (cell.get("dimensions") or {}).items()}
    scenario = str(dims.get("scenario") or "").strip()
    section = str(cell.get("section") or "")
    year = cell.get("year")
    unit = _norm_unit(cell.get("unit") or "")
    for hit in file_hits:
        if (
            hit.result_id == cell.get("result_id", "")
            and hit.section == section
            and hit.year == year
            and hit.unit == unit
            and hit.scenario == scenario
            and (not hit.region_level or _norm_metric(dims.get(hit.region_level)) == _norm_metric(hit.region))
            and (not hit.sector_level or _norm_metric(dims.get(hit.sector_level)) == _norm_metric(hit.sector))
        ):
            return hit
    return None


def compare_result_files(
    items: list[dict[str, Any]],
    section: str = "",
    group_by: str = "total",
    *,
    basis: str = "raw",
) -> dict[str, Any]:
    """Build chart rows. Total uses one safe value per result, section and year."""
    if basis not in ("raw", "corrected"):
        raise ValueError("basis must be raw or corrected.")
    if group_by not in ("total", "region", "sector"):
        raise ValueError("group_by must be total, region or sector.")
    rows = []
    issues = []
    seen_issues: set[tuple[Any, ...]] = set()
    sections = set()
    groups = defaultdict(list)
    hits = []
    section_units = defaultdict(set)
    hits_by_cell: dict[tuple[str, str, int, tuple[tuple[str, str], ...]], Any] = {}
    ungrouped_candidates: list[tuple[dict[str, Any], Any | None]] = []

    def add_issue(result_id: str, metric: str, year: Any, code: str, message: str) -> None:
        key = (result_id, metric, year, code)
        if key not in seen_issues:
            seen_issues.add(key)
            issues.append({
                "result_id": result_id,
                "section": metric,
                "year": year,
                "error_code": code,
                "error": message,
            })

    for item in items:
        path = Path(item["path"])
        if not path.is_file():
            continue
        records = parse_result_csv(path, include_block=True)
        sections.update(rec["__section"] for rec in records if rec["__section"])
        cells = [
            {**cell, "result_id": item["id"], "run_id": item.get("run_id", ""),
             "name": item.get("name", item["id"])}
            for cell in result_cells(records)
            if cell["section"] and (not section or cell["section"] == section)
        ]
        file_hits = []
        if basis == "corrected":
            try:
                cells, file_hits = apply_corrections_long(cells)
            except MetricAggregationError as exc:
                add_issue(item["id"], section, None, exc.code, str(exc))
                continue
        for cell in cells:
            if cell["value"] is not None:
                section_units[cell["section"]].add(cell["unit"])
            if group_by == "total":
                if "original_value" in cell:
                    key_hit = _match_hit_for_cell(cell, file_hits)
                    if key_hit is not None:
                        hits_by_cell[(cell["result_id"], cell["section"], cell["year"], cell_coordinates(cell))] = key_hit
                groups[(cell["result_id"], cell["section"], cell["year"])].append(cell)
                continue
            if cell["value"] is None:
                add_issue(
                    cell["result_id"],
                    cell["section"],
                    cell["year"],
                    "missing_data",
                    "The cell contains missing or invalid numbers.",
                )
                continue
            dims = cell["dimensions"]
            keys = ("region", "province") if group_by == "region" else ("sector", "subsector", "fuel")
            group = next((dims[k] for k in keys if dims.get(k)), "National" if group_by == "region" else "Total")
            row = {k: v for k, v in cell.items() if k not in {"block", "value_key", "__unit_conflict"}} | {
                "group": group,
                "aggregation": "source_cell",
                "basis": basis,
            }
            if "original_value" in cell:
                row["corrected_value"] = cell["value"]
            matched_hit = _match_hit_for_cell(cell, file_hits) if "original_value" in cell else None
            ungrouped_candidates.append((row, matched_hit, bool(cell.get("__unit_conflict"))))

    if group_by != "total":
        for row, matched_hit, unit_conflict in ungrouped_candidates:
            if len(section_units[row["section"]]) > 1 or unit_conflict:
                add_issue(
                    row["result_id"],
                    row["section"],
                    row["year"],
                    "incompatible_units",
                    "Comparison requires the same unit throughout a section.",
                )
                continue
            rows.append(row)
            if matched_hit is not None:
                hits.append(matched_hit)

    for (result_id, metric, year), cells in groups.items():
        try:
            if len(section_units[metric]) > 1:
                raise MetricAggregationError("incompatible_units", "Comparison requires the same unit throughout a section.")
            value, unit = aggregate_metric(cells, allow_unknown_single=True)
        except MetricAggregationError as exc:
            add_issue(result_id, metric, year, exc.code, str(exc))
            continue
        sample = cells[0]
        row = {
            "result_id": result_id, "run_id": sample["run_id"], "name": sample["name"], "section": metric,
            "group": "Total", "year": year, "value": value, "unit": unit, "basis": basis,
            "aggregation": "sum" if len(cells) > 1 else "single_observation",
        }
        if any("original_value" in cell for cell in cells):
            originals = [{**cell, "value": cell.get("original_value", cell["value"])} for cell in cells]
            try:
                row["original_value"] = aggregate_metric(originals, allow_unknown_single=True)[0]
            except MetricAggregationError as exc:
                add_issue(result_id, metric, year, exc.code, str(exc))
                continue
            row["corrected_value"] = value
        rows.append(row)
        for cell in cells:
            if "original_value" in cell:
                hit = hits_by_cell.get((cell["result_id"], cell["section"], cell["year"], cell_coordinates(cell)))
                if hit is not None:
                    hits.append(hit)
    return {
        "sections": sorted(sections), "group_by": group_by, "rows": rows[:200000], "total": len(rows),
        "basis": basis, "issues": issues, "corrections_applied": len(hits),
        "correction_hits": [asdict(hit) for hit in hits],
    }


def result_preview(path: Path, offset: int = 0, limit: int = 200) -> dict[str, Any]:
    rows = parse_result_csv(path)
    return {
        "total": len(rows),
        "offset": offset,
        "limit": limit,
        "columns": list(rows[0].keys()) if rows else [],
        "rows": rows[offset : offset + limit],
    }
