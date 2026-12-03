"""Deterministic calculations over registered GCAM results and profile inputs."""
from __future__ import annotations

import csv
import math
import sqlite3
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ..db import db_path, get_row
from . import agent_assets, csv_engine, profiles, queries
from .queries import MetricAggregationError

_OPERATIONS = ("value", "sum", "difference", "percent_change")
_SINGLE_YEAR_OPS = ("value", "sum")
_TWO_OPERAND_OPS = ("difference", "percent_change")
_FORMULAS = {
    "value": "observation(year)",
    "sum": "sum(values for year)",
    "difference": "comparison_value - base_value",
    "percent_change": "(comparison_value - base_value) / base_value * 100",
}
_COMPARE_FORMULAS = {
    "difference": "comparison_result - base_result",
    "percent_change": "(comparison_result - base_result) / base_result * 100",
}


def _invalid(message: str) -> MetricAggregationError:
    return MetricAggregationError("invalid_arguments", message)


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 500 or any(ord(c) < 32 for c in value):
        raise _invalid(f"{field} must be a nonempty text value without control characters.")
    return value.strip()


def _parse_year(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise _invalid(f"{field} must be an explicit four-digit year.")
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str) or not queries._YEAR_COLUMN.fullmatch(value.strip()):
        raise _invalid(f"{field} must be an explicit four-digit year.")
    return int(value.strip())


def _parse_years_list(raw: Any, field: str = "years") -> list[int]:
    if not isinstance(raw, (list, tuple)) or not raw or len(raw) > 20:
        raise _invalid(f"{field} must be a nonempty list of four-digit years.")
    return [_parse_year(item, field) for item in raw]


def _selected_years(args: dict[str, Any], *, multi_result: bool = False) -> tuple[str, tuple[int, ...]]:
    operation = args.get("operation")
    if operation not in _OPERATIONS:
        raise _invalid("operation must be value, sum, difference or percent_change.")
    has_year = args.get("year") is not None
    has_years = args.get("years") is not None
    has_base = args.get("base_year") is not None
    has_comp = args.get("comparison_year") is not None

    if operation in _SINGLE_YEAR_OPS:
        if multi_result:
            raise _invalid("Use difference or percent_change when comparing multiple results.")
        if has_base or has_comp:
            raise _invalid(f"Use year for {operation}.")
        parsed_years = _parse_years_list(args["years"]) if has_years else None
        if has_year:
            y = _parse_year(args["year"], "year")
            if parsed_years is not None and parsed_years != [y]:
                raise _invalid("year and years must match when both are supplied.")
            return operation, (y,)
        if parsed_years is not None:
            if len(parsed_years) != 1:
                raise _invalid(f"Provide one year for {operation}.")
            return operation, (parsed_years[0],)
        raise _invalid(f"year is required for {operation}.")

    # Two-operand operations: difference / percent_change
    if multi_result:
        if has_year and (has_base or has_comp):
            raise _invalid("Do not combine year with base_year or comparison_year.")
        if has_year:
            y = _parse_year(args["year"], "year")
            if has_years and _parse_years_list(args["years"]) != [y]:
                raise _invalid("year and years must match when both are supplied.")
            return operation, (y, y)
        if has_base or has_comp:
            if not (has_base and has_comp):
                raise _invalid("Provide both base_year and comparison_year.")
            pair = (_parse_year(args["base_year"], "base_year"), _parse_year(args["comparison_year"], "comparison_year"))
            if has_years and _parse_years_list(args["years"]) != list(pair):
                raise _invalid("years must match base_year and comparison_year.")
            return operation, pair
        if has_years:
            parsed_years = _parse_years_list(args["years"])
            if len(parsed_years) == 1:
                return operation, (parsed_years[0], parsed_years[0])
            if len(parsed_years) == 2:
                return operation, (parsed_years[0], parsed_years[1])
            raise _invalid("Provide one or two years when comparing two results.")
        raise _invalid("Provide year or base_year/comparison_year.")

    if has_year:
        raise _invalid("Use base_year and comparison_year (or two years) for a change.")
    parsed_years = _parse_years_list(args["years"]) if has_years else None
    if has_base or has_comp:
        if not (has_base and has_comp):
            raise _invalid("Provide both base_year and comparison_year.")
        pair = (_parse_year(args["base_year"], "base_year"), _parse_year(args["comparison_year"], "comparison_year"))
        if parsed_years is not None and parsed_years != list(pair):
            raise _invalid("years must match base_year and comparison_year.")
    elif parsed_years is not None:
        if len(parsed_years) != 2:
            raise _invalid("Provide exactly two distinct years for difference or percent_change.")
        pair = (parsed_years[0], parsed_years[1])
    else:
        raise _invalid("Provide base_year and comparison_year (or two years) for a change.")
    if pair[0] == pair[1]:
        raise _invalid("base_year and comparison_year must be different.")
    return operation, pair


def _normalize_filter_map(raw: Any, label: str) -> dict[str, list[str]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > 30:
        raise _invalid(f"{label} must be an object mapping dimensions to a value or list of values.")
    out: dict[str, list[str]] = {}
    for raw_dimension, values in raw.items():
        dimension = _text(raw_dimension, "filter dimension").casefold()
        if dimension == "units":
            dimension = "unit"
        vals = values if isinstance(values, (list, tuple)) else [values]
        if not vals or len(vals) > 100 or dimension in out:
            raise _invalid("Provide between 1 and 100 values for each unique filter dimension.")
        out[dimension] = list(dict.fromkeys(_text(value, "filter value") for value in vals))
    return out


def _filters(args: dict[str, Any]) -> tuple[dict[str, list[str]], dict[str, str]]:
    filters = _normalize_filter_map(args.get("filters"), "filters")
    dimensions = _normalize_filter_map(args.get("dimensions"), "dimensions")
    for dim, vals in dimensions.items():
        if dim in filters and set(filters[dim]) != set(vals):
            raise _invalid(f"Conflicting values in filters and dimensions for {dim}.")
        filters[dim] = vals

    axis_selectors: dict[str, str] = {}
    for key in ("region", "sector", "unit", "scenario"):
        if args.get(key) is not None:
            val = _text(args[key], key)
            if key in ("unit", "scenario"):
                if key in filters and filters[key] != [val]:
                    raise _invalid(f"Conflicting {key} filter.")
                filters[key] = [val]
            else:
                if key in filters and filters[key] != [val]:
                    raise _invalid(f"Conflicting {key} filter.")
                axis_selectors[key] = val
    return filters, axis_selectors


def _resolve_axis_filters(
    base_filters: dict[str, list[str]],
    axis_selectors: dict[str, str],
    available_dimensions: dict[str, set[str]],
) -> dict[str, list[str]]:
    resolved = dict(base_filters)
    for axis, val in axis_selectors.items():
        if axis in available_dimensions:
            target_dim = axis
        else:
            candidates = agent_assets._REGION_KEYS if axis == "region" else agent_assets._SECTOR_KEYS
            present = [k for k in candidates if k in available_dimensions]
            if len(present) == 1:
                target_dim = present[0]
            else:
                raise MetricAggregationError(
                    "invalid_filter",
                    f"Filter dimension {axis} is absent or ambiguous in this dataset.",
                )
        if target_dim in resolved and resolved[target_dim] != [val]:
            raise _invalid(f"Conflicting values for {target_dim}.")
        resolved[target_dim] = [val]
    return resolved


def _find_run(run_id: str) -> dict[str, Any]:
    from .gcam_run import find_run

    return find_run(run_id)


def _selected_identifier(args: dict[str, Any], *, required: bool) -> str | None:
    present = []
    for key in ("section", "metric"):
        if key in args and args[key] is not None:
            present.append(_text(args[key], key))
        elif key in args and args[key] is None:
            # Explicit empty/null alone without the sibling is invalid when required.
            continue
    if not present:
        if any(key in args for key in ("section", "metric")) and required:
            raise _invalid("Provide one section identifier using section or metric.")
        if required:
            raise _invalid("Provide one section identifier using section or metric.")
        return None
    norms = {agent_assets._norm_metric(value) for value in present}
    if len(norms) != 1:
        raise _invalid("section and metric must agree when both are provided.")
    return present[0]


def _source_mode(args: dict[str, Any]) -> tuple[str, Any]:
    has_id = args.get("result_id") is not None
    has_ids = args.get("result_ids") is not None
    has_path = args.get("path") is not None
    if sum((has_id, has_ids, has_path)) != 1:
        raise _invalid("Provide exactly one of result_id, result_ids, or path.")
    if has_id:
        return "result_id", _text(args["result_id"], "result_id")
    if has_path:
        return "path", _text(args["path"], "path")
    raw_ids = args["result_ids"]
    if not isinstance(raw_ids, (list, tuple)) or not raw_ids or len(raw_ids) > 6:
        raise _invalid("result_ids must be a list of 1 to 6 distinct result IDs.")
    ids = [_text(rid, "result_ids") for rid in raw_ids]
    if len(set(ids)) != len(ids):
        raise _invalid("result_ids must contain distinct result IDs.")
    return "result_ids", ids


def _explicit_profile_filter(args: dict[str, Any], filters: dict[str, list[str]]) -> str | None:
    explicit = args.get("profile_id")
    if explicit is not None:
        explicit = _text(explicit, "profile_id")
    if "profile_id" in filters:
        vals = filters.pop("profile_id")
        if len(vals) != 1:
            raise MetricAggregationError("invalid_filter", "Filter to one profile_id.")
        if explicit is not None and explicit != vals[0]:
            raise _invalid("Conflicting profile_id values.")
        explicit = vals[0]
    return explicit


def _load_result_cells(
    result_id: str,
    identifier: str | None,
    args: dict[str, Any],
    base_filters: dict[str, list[str]],
    axis_selectors: dict[str, str],
    explicit_profile: str | None,
    *,
    allow_section_list: bool = False,
) -> dict[str, Any]:
    result = get_row("SELECT id, run_id, path, name FROM results WHERE id = ?", (result_id,)) if db_path().is_file() else None
    if result is None:
        raise MetricAggregationError("result_not_found", "No registered result has this result_id.")
    try:
        run = _find_run(result["run_id"])
        path = agent_assets.result_file(result, run)
    except (FileNotFoundError, ValueError):
        raise MetricAggregationError("result_unavailable", "The registered run or its result CSV is unavailable.") from None
    if explicit_profile is not None and run.get("profile_id") != explicit_profile:
        raise MetricAggregationError("result_unavailable", "The result does not belong to the selected profile.")
    scope = agent_assets.run_scope(run)
    rel_file = path.relative_to(Path(run["run_dir"]).resolve()).as_posix()
    meta: dict[str, Any] = {
        "result_id": result_id,
        "run_id": result["run_id"],
        "profile_id": run.get("profile_id") or "",
        "result_file": rel_file,
        "source_file": rel_file,
        "run_status": run.get("status") or "unknown",
        **scope,
    }
    if not scope["allowed_uses"]:
        raise MetricAggregationError("result_unavailable", "This run does not have complete, usable results.")
    try:
        agent_assets._require_target(args, scope)
    except ValueError as exc:
        raise MetricAggregationError("target_required", str(exc)) from None

    all_records = queries.parse_result_csv(path, include_block=True)
    if identifier is None:
        available_sections = list(dict.fromkeys(r["__section"] for r in all_records if r.get("__section")))
        if not available_sections:
            raise MetricAggregationError("missing_data", "This result CSV contains no titled sections.")
        if len(available_sections) > 1 and allow_section_list:
            return {"meta": meta, "sections": available_sections, "records": all_records}
        if len(available_sections) == 1:
            identifier = available_sections[0]
        else:
            raise MetricAggregationError("ambiguous_section", "Specify section or metric; this CSV contains multiple tables.")

    norm_id = agent_assets._norm_metric(identifier)
    records = [row for row in all_records if agent_assets._norm_metric(row["__section"]) == norm_id]
    if not records:
        raise MetricAggregationError("metric_not_found", "No section matches the supplied identifier.")
    if len({row["__section_block"] for row in records}) > 1:
        raise MetricAggregationError("ambiguous_section", "The identifier matches multiple tables in the result CSV.")
    section_name = records[0]["__section"]
    meta.update(section=section_name, metric=section_name)
    cells = queries.result_cells(records)
    if not cells:
        raise MetricAggregationError("missing_data", "This section has no supported year and value columns.")

    dimensions, resolved_filters, selected = _apply_cell_filters(
        cells, base_filters, axis_selectors, result_id=result_id, run_id=result["run_id"],
    )
    return {
        "meta": meta,
        "dimensions": dimensions,
        "filters": resolved_filters,
        "cells": selected,
    }


def _detect_input_value_column(header: csv_engine.CsvHeader, frame: Any) -> str:
    cols = {c.casefold().strip(): c for c in header.columns}
    if "value" in cols:
        return "value"
    code = (header.column_types or "").replace(" ", "").lower()
    numeric = []
    for index, col in enumerate(header.columns):
        col_norm = col.casefold().strip()
        if col_norm == "year" or queries._YEAR_COLUMN.fullmatch(col_norm):
            continue
        if index < len(code) and code[index] in {"n", "d"}:
            numeric.append(col_norm)
    if len(numeric) == 1:
        return numeric[0]
    if not code and len(frame) > 0:
        non_dim_reserved = {"year", "unit", "units", "region", "province", "country", "geography",
                            "sector", "subsector", "fuel", "industry", "category", "scenario", "note", "notes"}
        inferred = []
        for col in header.columns:
            col_norm = col.casefold().strip()
            if col_norm in non_dim_reserved or queries._YEAR_COLUMN.fullmatch(col_norm):
                continue
            vals = [str(v).strip() for v in frame[col].tolist() if str(v).strip()]
            if not vals:
                continue
            try:
                all_num = all(math.isfinite(float(v)) for v in vals)
            except (ValueError, TypeError, OverflowError):
                all_num = False
            if all_num:
                inferred.append(col_norm)
        if len(inferred) == 1:
            return inferred[0]
    raise MetricAggregationError("missing_data", "The long-form input file has no unambiguous numeric value column.")


def _load_input_cells(
    rel: str,
    identifier: str | None,
    args: dict[str, Any],
    base_filters: dict[str, list[str]],
    axis_selectors: dict[str, str],
) -> dict[str, Any]:
    profile_id = str(args.get("_profile_id") or args.get("profile_id") or "").strip()
    if profile_id:
        try:
            profiles.load_profile(profile_id)
        except (FileNotFoundError, ValueError):
            raise MetricAggregationError("result_unavailable", "The selected profile is unavailable.") from None
        try:
            resolved, overlay = profiles.resolve_file(profile_id, "data", rel)
        except ValueError:
            raise MetricAggregationError("result_not_found", "Invalid input file path.") from None
    else:
        try:
            resolved, overlay = profiles.source_path("data", rel), False
        except ValueError:
            raise MetricAggregationError("result_not_found", "Invalid input file path.") from None

    if not rel.casefold().endswith((".csv", ".csv.gz")) or not resolved.is_file():
        raise MetricAggregationError("result_not_found", "The requested input CSV file does not exist.")

    header = csv_engine.read_header(resolved)
    frame = csv_engine.read_dataframe(resolved, header)
    title = header.title or Path(rel).name
    if identifier is not None:
        norm_id = agent_assets._norm_metric(identifier)
        gz_stem = Path(rel).name[:-7] if rel.casefold().endswith(".csv.gz") else ""
        accepted = {
            agent_assets._norm_metric(candidate)
            for candidate in (header.title, rel, Path(rel).name, Path(rel).stem, gz_stem)
            if candidate
        }
        if norm_id not in accepted:
            raise MetricAggregationError("metric_not_found", "The identifier does not match this input CSV.")
        section_name = identifier if agent_assets._norm_metric(identifier) == agent_assets._norm_metric(header.title) else title
    else:
        section_name = title

    meta: dict[str, Any] = {
        "path": rel,
        "source_file": rel,
        "source_path": rel,
        "profile_id": profile_id,
        "source": "overlay" if overlay else "base",
        "section": section_name,
        "metric": section_name,
        "run_status": "not_applicable",
        "target_status": "not_applicable",
        "target_status_source": None,
        "scope": "input",
        "result_scope": "input",
        "result_status": "available",
        "target_met": False,
        "allowed_uses": ["input_analysis"],
        "allowed_usages": ["input_analysis"],
        "complete_db": True,
    }
    try:
        agent_assets._require_target(args, meta)
    except ValueError as exc:
        raise MetricAggregationError("target_required", str(exc)) from None

    records = [{**rec, "__section": section_name, "__section_block": 1} for rec in frame.to_dict("records")]
    val_col = ""
    if not header.year_columns and header.is_long:
        val_col = _detect_input_value_column(header, frame)
    cells = queries.result_cells(records, default_unit=header.units, value_column=val_col)
    if not cells:
        raise MetricAggregationError("missing_data", "This input CSV has no supported year and value columns.")

    dimensions, resolved_filters, selected = _apply_cell_filters(
        cells, base_filters, axis_selectors, result_id="", run_id="",
    )
    return {
        "meta": meta,
        "dimensions": dimensions,
        "filters": resolved_filters,
        "cells": selected,
    }


def _apply_cell_filters(
    cells: list[dict[str, Any]],
    base_filters: dict[str, list[str]],
    axis_selectors: dict[str, str],
    *,
    result_id: str,
    run_id: str,
) -> tuple[dict[str, set[str]], dict[str, list[str]], list[dict[str, Any]]]:
    dimensions: dict[str, set[str]] = defaultdict(set)
    for cell in cells:
        for name, value in cell["dimensions"].items():
            dimensions[name].add(value)
        if cell["unit"]:
            dimensions["unit"].add(cell["unit"])
    resolved_filters = _resolve_axis_filters(base_filters, axis_selectors, dimensions)
    for name, values in resolved_filters.items():
        if name not in dimensions or not set(values).issubset(dimensions[name]):
            raise MetricAggregationError("invalid_filter", "A filter dimension or value is absent from the section.")
    selected = [
        {**cell, "result_id": result_id, "run_id": run_id}
        for cell in cells
        if all(
            (cell["unit"] if name == "unit" else cell["dimensions"].get(name)) in values
            for name, values in resolved_filters.items()
        )
    ]
    if not selected:
        raise MetricAggregationError("missing_data", "No rows match this combination of filters.")
    return dimensions, resolved_filters, selected


def _assert_filter_completeness(group: list[dict[str, Any]], filters: dict[str, list[str]]) -> None:
    for name, expected in filters.items():
        if len(expected) <= 1:
            continue
        present = {
            cell["unit"] if name == "unit" else cell["dimensions"].get(name)
            for cell in group
        }
        if not set(expected).issubset(present):
            raise MetricAggregationError(
                "missing_data",
                f"Requested filter values for {name} are missing in the selected year.",
            )


def _describe_single_loaded(loaded: dict[str, Any], context: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    context.update(loaded["meta"])
    if "sections" in loaded:
        # Multiple sections found when section/metric was omitted in describe_metric.
        by_section: dict[str, dict[str, Any]] = {}
        for cell in queries.result_cells(loaded["records"]):
            sec = cell["section"]
            if not sec:
                continue
            entry = by_section.setdefault(sec, {"units": set(), "years": set()})
            if cell["unit"]:
                entry["units"].add(cell["unit"])
            entry["years"].add(cell["year"])
        return {
            **context,
            "ok": True,
            "status": "ok",
            "sections": [
                {
                    "section": sec,
                    "units": sorted(info["units"]),
                    "years": sorted(info["years"]),
                }
                for sec, info in by_section.items()
            ],
            "operations": [],
            "operation_years": {op: [] for op in _OPERATIONS},
        }

    dimensions = loaded["dimensions"]
    cells = loaded["cells"]
    context["filters"] = loaded["filters"]

    year_filter: set[int] | None = None
    if args.get("year") is not None:
        year_filter = {_parse_year(args["year"], "year")}
    if args.get("years") is not None:
        yr_list = _parse_years_list(args["years"])
        if year_filter is not None and set(yr_list) != year_filter:
            raise _invalid("year and years must match when both are supplied.")
        year_filter = set(yr_list)
    if year_filter is not None:
        cells = [cell for cell in cells if cell["year"] in year_filter]
        if not cells:
            raise MetricAggregationError("missing_data", "No rows match the requested years.")

    if context["basis"] == "corrected" and "path" not in context:
        cells, hits = agent_assets.apply_corrections_long(cells)
    else:
        hits = []

    by_year = defaultdict(list)
    for cell in cells:
        by_year[cell["year"]].append(cell)

    operable = {operation: [] for operation in _OPERATIONS}
    comparable = defaultdict(list)
    issues = []
    for year, group in sorted(by_year.items()):
        try:
            _assert_filter_completeness(group, loaded["filters"])
            value, unit = queries.aggregate_metric(group)
        except MetricAggregationError as exc:
            issues.append({"year": year, "error_code": exc.code, "error": str(exc)})
            continue
        if len(group) == 1:
            operable["value"].append(year)
        if not queries.metric_is_non_additive(context["section"], unit):
            operable["sum"].append(year)
        if len(group) == 1 or not queries.metric_is_non_additive(context["section"], unit):
            comparable[(unit, frozenset(map(queries.cell_coordinates, group)))].append((year, value))
    for group in comparable.values():
        if len(group) >= 2:
            operable["difference"].extend(year for year, _ in group)
            if any(value != 0 for _, value in group):
                operable["percent_change"].extend(year for year, _ in group)

    return {
        **context,
        "ok": True,
        "status": "ok",
        "dimensions": {key: sorted(values - {""})[:1000] for key, values in sorted(dimensions.items())},
        "truncated_dimensions": sorted(key for key, values in dimensions.items() if len(values - {""}) > 1000),
        "units": sorted({cell["unit"] for cell in cells} - {""}),
        "years": sorted(by_year),
        "operations": [operation for operation, years in operable.items() if years],
        "operation_years": {operation: sorted(set(years)) for operation, years in operable.items()},
        "issues": issues,
        "corrections_applied": len(hits),
        "correction_hits": [asdict(hit) for hit in hits],
    }


def _describe_multi(
    ids: list[str],
    identifier: str | None,
    args: dict[str, Any],
    base_filters: dict[str, list[str]],
    axis_selectors: dict[str, str],
    explicit_profile: str | None,
    context: dict[str, Any],
) -> dict[str, Any]:
    if len(ids) == 1:
        context["result_ids"] = ids
        loaded = _load_result_cells(
            ids[0], identifier, args, base_filters, axis_selectors, explicit_profile,
            allow_section_list=True,
        )
        return _describe_single_loaded(loaded, context, args)
    loaded_list = [
        _load_result_cells(
            rid, identifier, args, base_filters, axis_selectors, explicit_profile,
            allow_section_list=True,
        )
        for rid in ids
    ]
    metas = [item["meta"] for item in loaded_list]
    combined = _combine_multi_scope(metas)
    context.update(combined, result_ids=ids, source_files=[m["source_file"] for m in metas])
    if any("sections" in item for item in loaded_list):
        common_sections = set.intersection(*(
            set(item.get("sections") or ([item["meta"]["section"]] if "section" in item["meta"] else []))
            for item in loaded_list
        ))
        return {
            **context,
            "ok": True,
            "status": "ok",
            "sections": sorted(common_sections),
            "operations": [],
            "operation_years": {op: [] for op in _OPERATIONS},
        }
    common_years = sorted(set.intersection(*(
        {cell["year"] for cell in item["cells"]} for item in loaded_list
    )))
    common_units = sorted(set.intersection(*(
        {cell["unit"] for cell in item["cells"] if cell["unit"]} for item in loaded_list
    )))
    common_dims: dict[str, list[str]] = {}
    all_keys = sorted(set.intersection(*(set(item["dimensions"].keys()) for item in loaded_list)))
    for k in all_keys:
        common_vals = set.intersection(*(item["dimensions"][k] for item in loaded_list)) - {""}
        if common_vals:
            common_dims[k] = sorted(common_vals)[:1000]
    operable: dict[str, list[int]] = {op: [] for op in _OPERATIONS}
    if len(ids) == 2:
        for year in common_years:
            groups = []
            ok = True
            for item in loaded_list:
                grp = [c for c in item["cells"] if c["year"] == year]
                try:
                    _assert_filter_completeness(grp, item["filters"])
                    if context["basis"] == "corrected":
                        grp, _ = agent_assets.apply_corrections_long(grp)
                    val, unit = queries.aggregate_metric(grp)
                    groups.append((grp, val, unit))
                except MetricAggregationError:
                    ok = False
                    break
            if not ok:
                continue
            (g0, v0, u0), (g1, _v1, u1) = groups
            if u0 != u1:
                continue
            if {queries.cell_coordinates(c, ignore_scenario=True) for c in g0} != {
                queries.cell_coordinates(c, ignore_scenario=True) for c in g1
            }:
                continue
            operable["difference"].append(year)
            if v0 != 0:
                operable["percent_change"].append(year)
    return {
        **context,
        "ok": True,
        "status": "ok",
        "section": metas[0].get("section", ""),
        "metric": metas[0].get("metric", ""),
        "filters": loaded_list[0]["filters"],
        "dimensions": common_dims,
        "units": common_units,
        "years": common_years,
        "operations": [op for op, yrs in operable.items() if yrs],
        "operation_years": operable,
    }


def _describe(args: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    try:
        basis = agent_assets._basis(args)
    except ValueError as exc:
        raise _invalid(str(exc)) from None
    req = args["_require_target"] if ("_require_target" in args and args["_require_target"] is not None) else args.get("require_target", False)
    if not isinstance(req, bool):
        raise _invalid("require_target must be a boolean.")
    base_filters, axis_selectors = _filters(args)
    explicit_profile = _explicit_profile_filter(args, base_filters)
    mode, target = _source_mode(args)
    identifier = _selected_identifier(args, required=False)
    context.update(basis=basis, filters=base_filters)

    if mode == "result_id":
        context["result_id"] = target
        loaded = _load_result_cells(
            target, identifier, args, base_filters, axis_selectors, explicit_profile,
            allow_section_list=True,
        )
        return _describe_single_loaded(loaded, context, args)
    if mode == "path":
        context["path"] = target
        if explicit_profile is not None and args.get("_profile_id") and explicit_profile != args.get("_profile_id"):
            raise _invalid("Conflicting profile_id values.")
        loaded = _load_input_cells(target, identifier, args, base_filters, axis_selectors)
        return _describe_single_loaded(loaded, context, args)
    return _describe_multi(target, identifier, args, base_filters, axis_selectors, explicit_profile, context)


def _evaluate(operation: str, values: list[float]) -> float:
    if operation in ("value", "sum"):
        value = values[0]
    else:
        base, comparison = values
        if operation == "percent_change" and base == 0:
            raise MetricAggregationError("zero_base", "Percent change requires a nonzero base value.")
        difference = comparison - base
        value = difference if operation == "difference" else difference / base * 100
    if not math.isfinite(value):
        raise MetricAggregationError("invalid_value", "The calculation exceeds the numeric range.")
    return value


def _combine_multi_scope(metas: list[dict[str, Any]]) -> dict[str, Any]:
    target_statuses = [m["target_status"] for m in metas]
    if all(s == "achieved" for s in target_statuses):
        target_status = "achieved"
    elif any(s == "not_achieved" for s in target_statuses):
        target_status = "not_achieved"
    elif any(s == "unconfirmed" for s in target_statuses):
        target_status = "unconfirmed"
    elif any(s == "unknown" for s in target_statuses):
        target_status = "unknown"
    else:
        target_status = "not_applicable"

    scopes = [m["scope"] for m in metas]
    if any(s == "unavailable" for s in scopes):
        scope = "unavailable"
    elif any(s == "diagnostic" for s in scopes):
        scope = "diagnostic"
    elif any(s == "validation_only" for s in scopes):
        scope = "validation_only"
    elif any(s == "unknown" for s in scopes):
        scope = "unknown"
    elif all(s == "target_achieved" for s in scopes):
        scope = "target_achieved"
    else:
        scope = "baseline"

    run_statuses = [m["run_status"] for m in metas]
    run_status = "failed" if "failed" in run_statuses else ("success" if all(s == "success" for s in run_statuses) else run_statuses[0])
    result_status = "diagnostic" if any(m["result_status"] == "diagnostic" for m in metas) else "available"
    allowed = sorted(set.intersection(*(set(m["allowed_uses"]) for m in metas)))
    if not allowed and scope in {"diagnostic", "validation_only"} and all(m["allowed_uses"] for m in metas):
        allowed = ["diagnosis"]
    if target_status != "achieved" and "target_achieved_claim" in allowed:
        allowed = [u for u in allowed if u != "target_achieved_claim"]
    return {
        "target_status": target_status,
        "scope": scope,
        "result_scope": scope,
        "result_status": result_status,
        "target_met": target_status == "achieved",
        "allowed_uses": allowed,
        "allowed_usages": allowed + (["target_conclusion"] if target_status == "achieved" else []),
        "run_status": run_status,
        "source_file": ", ".join(m["source_file"] for m in metas),
        "scopes": [
            {
                "result_id": m["result_id"],
                "run_id": m["run_id"],
                "run_status": m["run_status"],
                "scope": m["scope"],
                "result_status": m["result_status"],
                "target_status": m["target_status"],
                "target_status_source": m["target_status_source"],
                "source_file": m["source_file"],
            }
            for m in metas
        ],
    }


def _actual_source(
    cell: dict[str, Any], requested_result_id: str, requested_source_file: str,
) -> tuple[str, str]:
    """The archive actually supplying this cell, falling back to the request."""
    result_id = str(
        cell.get("_archive_result_id") or cell.get("result_id") or requested_result_id or ""
    )
    source_file = str(cell.get("_archive_file") or requested_source_file or "")
    return result_id, source_file


def _group_sources(
    group: list[dict[str, Any]], requested_result_id: str, requested_source_file: str,
) -> tuple[list[str], list[str]]:
    """Ordered distinct actual result IDs and files feeding one aggregated value."""
    result_ids: list[str] = []
    source_files: list[str] = []
    for cell in group:
        result_id, source_file = _actual_source(
            cell, requested_result_id, requested_source_file,
        )
        if result_id and result_id not in result_ids:
            result_ids.append(result_id)
        if source_file and source_file not in source_files:
            source_files.append(source_file)
    return result_ids, source_files


def _calculate_single(
    loaded: dict[str, Any],
    operation: str,
    years: tuple[int, ...],
    context: dict[str, Any],
    *,
    is_input: bool,
) -> dict[str, Any]:
    context.update(loaded["meta"])
    context["filters"] = loaded["filters"]
    requested_result_id = str(context.get("result_id") or "")
    requested_source_file = str(context.get("result_file") or context.get("source_file") or "")
    track_sources = not is_input and bool(requested_result_id)
    cells = loaded["cells"]
    by_year = {year: [cell for cell in cells if cell["year"] == year] for year in years}
    effective_basis = "raw" if is_input else context["basis"]
    hits: list[agent_assets.CorrectionHit] = []
    if effective_basis == "corrected":
        # Fold duplicate archived queries first, so the "original" operand and
        # the corrected value both come from the same authoritative archive.
        flat = [cell for group in by_year.values() for cell in group]
        resolved = agent_assets.resolve_archive_cells(flat)
        by_year = {year: [cell for cell in resolved if cell["year"] == year] for year in years}

    for year, group in by_year.items():
        _assert_filter_completeness(group, loaded["filters"])
        if operation == "value" and len(group) > 1:
            unit_preview = group[0]["unit"]
            if queries.metric_is_non_additive(context["section"], unit_preview):
                raise MetricAggregationError("non_additive", "This metric cannot be summed. Select a single observation per year.")
            raise MetricAggregationError("ambiguous_grain", "Multiple rows match; narrow filters to a single observation or use operation='sum'.")

    originals = [queries.aggregate_metric(group, spatial_sum=operation == "sum") for group in by_year.values()]
    if len(years) == 2:
        if originals[0][1] != originals[1][1]:
            raise MetricAggregationError("incompatible_units", "Both years must have the same unit.")
        if {queries.cell_coordinates(cell) for cell in by_year[years[0]]} != {
            queries.cell_coordinates(cell) for cell in by_year[years[1]]
        }:
            raise MetricAggregationError("ambiguous_grain", "Both years must cover the same dimension members.")

    if effective_basis == "corrected":
        flat = [cell for group in by_year.values() for cell in group]
        corrected, hits = agent_assets.apply_corrections_long(flat, resolve_archives=False)
        by_year = {year: [cell for cell in corrected if cell["year"] == year] for year in years}

    roles = ("value",) if len(years) == 1 else ("base", "comparison")
    operands = []
    original_vals = []
    active_vals = []
    for role, year, (original, unit) in zip(roles, years, originals):
        group = by_year[year]
        active_val, _ = queries.aggregate_metric(group, spatial_sum=operation == "sum")
        op_hits = [h for h in hits if h.year == year]
        op_entry: dict[str, Any] = {
            "role": role,
            "year": year,
            "value": active_val,
            "original_value": original,
            "corrected_value": active_val if effective_basis == "corrected" else None,
            "unit": unit,
            "row_count": len(group),
            "aggregation": "sum" if len(group) > 1 else "single_observation",
            "source_file": context["source_file"],
            "corrections_applied": len(op_hits),
        }
        if track_sources:
            actual_ids, actual_files = _group_sources(
                group, requested_result_id, requested_source_file,
            )
            op_entry["result_id"] = actual_ids[0] if len(actual_ids) == 1 else None
            op_entry["run_id"] = context.get("run_id", "")
            op_entry["source_file"] = actual_files[0] if len(actual_files) == 1 else None
            op_entry["source_result_ids"] = actual_ids
            op_entry["source_files"] = actual_files
            op_entry["requested_result_id"] = requested_result_id
            op_entry["requested_source_file"] = requested_source_file
        elif "result_id" in context:
            op_entry["result_id"] = context["result_id"]
            op_entry["run_id"] = context["run_id"]
        if "path" in context:
            op_entry["path"] = context["path"]
        operands.append(op_entry)
        original_vals.append(original)
        active_vals.append(active_val)

    active_result = _evaluate(operation, active_vals)
    original_error_code = None
    if effective_basis == "corrected":
        try:
            original_derived: float | None = _evaluate(operation, original_vals)
        except MetricAggregationError as exc:
            original_derived = None
            original_error_code = exc.code
        corrected_derived: float | None = active_result
    else:
        original_derived = active_result
        corrected_derived = None

    operand_unit = originals[0][1]
    out_unit = "%" if operation == "percent_change" else operand_unit
    out: dict[str, Any] = {
        **context,
        "ok": True,
        "status": "ok",
        "basis": effective_basis,
        "operation": operation,
        "formula": _FORMULAS[operation],
        "years": list(years),
        "value": active_result,
        "result": active_result,
        "original_value": original_derived,
        "corrected_value": corrected_derived,
        "unit": out_unit,
        "operand_unit": operand_unit,
        "operands": operands,
        "corrections_applied": len(hits),
        "correction_hits": [asdict(hit) for hit in hits],
    }
    if track_sources:
        source_result_ids: list[str] = []
        source_files: list[str] = []
        for operand in operands:
            for result_id in operand.get("source_result_ids") or []:
                if result_id not in source_result_ids:
                    source_result_ids.append(result_id)
            for source_file in operand.get("source_files") or []:
                if source_file not in source_files:
                    source_files.append(source_file)
        out["requested_result_id"] = requested_result_id
        out["requested_source_file"] = requested_source_file
        out["source_result_ids"] = source_result_ids
        out["source_files"] = source_files
        out["result_id"] = source_result_ids[0] if len(source_result_ids) == 1 else None
        out["source_file"] = source_files[0] if len(source_files) == 1 else None
        out["result_file"] = source_files[0] if len(source_files) == 1 else None
    if original_error_code is not None:
        out["original_error_code"] = original_error_code
    if len(years) == 1:
        out["year"] = years[0]
    else:
        out["base_year"] = years[0]
        out["comparison_year"] = years[1]
        out["end_year"] = years[1]
    return out


def _calculate_multi(
    ids: list[str],
    identifier: str,
    operation: str,
    years: tuple[int, int],
    args: dict[str, Any],
    base_filters: dict[str, list[str]],
    axis_selectors: dict[str, str],
    explicit_profile: str | None,
    context: dict[str, Any],
) -> dict[str, Any]:
    if len(ids) != 2:
        raise _invalid("Provide exactly two distinct result_ids for comparison.")
    loaded_pair = [
        _load_result_cells(rid, identifier, args, base_filters, axis_selectors, explicit_profile)
        for rid in ids
    ]
    metas = [item["meta"] for item in loaded_pair]
    combined = _combine_multi_scope(metas)
    context.update(
        combined,
        result_ids=ids,
        source_files=[m["source_file"] for m in metas],
        section=metas[0]["section"],
        metric=metas[0]["metric"],
        filters=loaded_pair[0]["filters"],
        formula=_COMPARE_FORMULAS[operation] if years[0] == years[1] else _FORMULAS[operation],
        years=list(years),
    )

    groups_raw = [
        [cell for cell in item["cells"] if cell["year"] == yr]
        for item, yr in zip(loaded_pair, years)
    ]
    hits: list[agent_assets.CorrectionHit] = []
    if context["basis"] == "corrected":
        groups_raw = [
            agent_assets.resolve_archive_cells(group) for group in groups_raw
        ]
    for item, group in zip(loaded_pair, groups_raw):
        _assert_filter_completeness(group, item["filters"])

    originals = [queries.aggregate_metric(group) for group in groups_raw]
    if originals[0][1] != originals[1][1]:
        raise MetricAggregationError("incompatible_units", "Both results must have the same unit.")
    if {queries.cell_coordinates(c, ignore_scenario=True) for c in groups_raw[0]} != {
        queries.cell_coordinates(c, ignore_scenario=True) for c in groups_raw[1]
    }:
        raise MetricAggregationError("ambiguous_grain", "Both results must cover the same dimension members.")

    groups_active = list(groups_raw)
    if context["basis"] == "corrected":
        groups_active = []
        for group in groups_raw:
            patched, group_hits = agent_assets.apply_corrections_long(group, resolve_archives=False)
            groups_active.append(patched)
            hits.extend(group_hits)

    operands = []
    original_vals = []
    active_vals = []
    for role, rid, meta, year, (original, unit), group in zip(
        ("base", "comparison"), ids, metas, years, originals, groups_active,
    ):
        active_val, _ = queries.aggregate_metric(group)
        op_hits = [h for h in hits if h.result_id == rid and h.year == year]
        actual_ids, actual_files = _group_sources(group, rid, meta["source_file"])
        operands.append({
            "role": role,
            "result_id": actual_ids[0] if len(actual_ids) == 1 else None,
            "run_id": meta["run_id"],
            "source_file": actual_files[0] if len(actual_files) == 1 else None,
            "source_result_ids": actual_ids,
            "source_files": actual_files,
            "requested_result_id": rid,
            "requested_source_file": meta["source_file"],
            "year": year,
            "value": active_val,
            "original_value": original,
            "corrected_value": active_val if context["basis"] == "corrected" else None,
            "unit": unit,
            "row_count": len(group),
            "aggregation": "sum" if len(group) > 1 else "single_observation",
            "corrections_applied": len(op_hits),
        })
        original_vals.append(original)
        active_vals.append(active_val)

    active_result = _evaluate(operation, active_vals)
    original_error_code = None
    if context["basis"] == "corrected":
        try:
            original_derived: float | None = _evaluate(operation, original_vals)
        except MetricAggregationError as exc:
            original_derived = None
            original_error_code = exc.code
        corrected_derived: float | None = active_result
    else:
        original_derived = active_result
        corrected_derived = None

    operand_unit = originals[0][1]
    out: dict[str, Any] = {
        **context,
        "ok": True,
        "status": "ok",
        "value": active_result,
        "result": active_result,
        "original_value": original_derived,
        "corrected_value": corrected_derived,
        "unit": "%" if operation == "percent_change" else operand_unit,
        "operand_unit": operand_unit,
        "operands": operands,
        "corrections_applied": len(hits),
        "correction_hits": [asdict(hit) for hit in hits],
    }
    source_result_ids: list[str] = []
    source_files: list[str] = []
    for operand in operands:
        for result_id in operand.get("source_result_ids") or []:
            if result_id not in source_result_ids:
                source_result_ids.append(result_id)
        for source_file in operand.get("source_files") or []:
            if source_file not in source_files:
                source_files.append(source_file)
    # Scope also feeds evidence links and provenance. Keep the requested
    # archive separate when an operand was supplied by a newer archive.
    out["scopes"] = [
        {**scope, **{field: operand[field] for field in (
            "result_id", "source_file", "source_result_ids", "source_files",
            "requested_result_id", "requested_source_file",
        )}}
        for scope, operand in zip(out["scopes"], operands)
    ]
    out["requested_result_ids"] = list(ids)
    out["requested_source_files"] = [meta["source_file"] for meta in metas]
    out["result_ids"] = source_result_ids
    out["source_files"] = source_files
    out["source_file"] = source_files[0] if len(source_files) == 1 else None
    if original_error_code is not None:
        out["original_error_code"] = original_error_code
    if years[0] == years[1]:
        out["year"] = years[0]
    else:
        out["base_year"] = years[0]
        out["comparison_year"] = years[1]
        out["end_year"] = years[1]
    return out


def _calculate(args: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    try:
        basis = agent_assets._basis(args)
    except ValueError as exc:
        raise _invalid(str(exc)) from None
    req = args["_require_target"] if ("_require_target" in args and args["_require_target"] is not None) else args.get("require_target", False)
    if not isinstance(req, bool):
        raise _invalid("require_target must be a boolean.")

    base_filters, axis_selectors = _filters(args)
    explicit_profile = _explicit_profile_filter(args, base_filters)
    mode, target = _source_mode(args)
    operation, years = _selected_years(args, multi_result=(mode == "result_ids"))
    identifier = _selected_identifier(args, required=(mode != "path"))

    context.update(basis=basis, filters=base_filters, operation=operation, years=list(years), formula=_FORMULAS[operation])
    if mode == "result_id":
        context["result_id"] = target
        loaded = _load_result_cells(target, identifier, args, base_filters, axis_selectors, explicit_profile)
        return _calculate_single(loaded, operation, years, context, is_input=False)
    if mode == "path":
        context["path"] = target
        if explicit_profile is not None and args.get("_profile_id") and explicit_profile != args.get("_profile_id"):
            raise _invalid("Conflicting profile_id values.")
        loaded = _load_input_cells(target, identifier, args, base_filters, axis_selectors)
        return _calculate_single(loaded, operation, years, context, is_input=True)
    return _calculate_multi(
        target, identifier or "", operation, years, args, base_filters, axis_selectors, explicit_profile, context,
    )


def _dispatch(tool, args: dict[str, Any]) -> dict[str, Any]:
    context: dict[str, Any] = {}
    try:
        if not isinstance(args, dict):
            raise _invalid("Arguments must be an object.")
        return tool(args, context)
    except MetricAggregationError as exc:
        return {**context, "ok": False, "status": "error", "error_code": exc.code, "error": str(exc)}
    except (OSError, UnicodeError, csv.Error, sqlite3.Error, ValueError):
        return {
            **context,
            "ok": False,
            "status": "error",
            "error_code": "result_unavailable",
            "error": "The registered result data could not be read.",
        }


def describe_metric(args: dict[str, Any]) -> dict[str, Any]:
    """Describe available dimensions, units, years and valid operations."""
    return _dispatch(_describe, args)


def calculate_metric(args: dict[str, Any]) -> dict[str, Any]:
    """Calculate using every matching source row at the requested years."""
    return _dispatch(_calculate, args)
