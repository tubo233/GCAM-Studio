"""Read-only comparison of a correction set against archived run results.

Design notes
------------
* Only already-exported result CSVs registered for the requested run are read.
  This module never asks ModelInterface to query a database, never creates or
  rewrites result files, never writes the correction audit log, and never
  starts or stops a model run.
* A correction row counts as matched only when exactly one archived cell has
  the same apply-compatible grain: metric, year, unit and the full
  region/sector hierarchy, with no extra detailed dimension the correction
  schema cannot describe.  This uses the same read-only predicate as
  :func:`agent_assets.apply_corrections_long`, so a preview never reports a
  replacement the apply path would skip.  Multiple results, multiple cells at
  the same grain, duplicate correction keys in one set, missing units and
  missing values are reported as unmatched with stable reason codes, so
  callers can tell an ambiguity from genuinely absent data.
* Parsing large result CSVs is cached by resolved path, ``mtime_ns`` and size
  with a small bounded cache.  Statistics are always computed on the full
  correction list before the response rows are capped.
"""
from __future__ import annotations

import math
import threading
from collections import Counter, OrderedDict, defaultdict
from pathlib import Path
from typing import Any

from . import agent_assets, gcam_run, queries
from .agent_assets import ArchiveGrain, AxisLevels, CorrectionIdentity

MAX_PREVIEW_ROWS = 2000
_CACHE_LIMIT = 8
_CACHE_MAX_ROWS = 200_000

ArchiveCandidate = tuple[ArchiveGrain, dict[str, Any] | None, str | None]

# Stable precedence when several archived cells fail for different reasons.
_REASON_PRIORITY = (
    "ambiguous_unit",
    "missing_data",
    "missing_unit",
    "unsupported_dimension",
    "region_level_mismatch",
    "sector_level_mismatch",
    "region_mismatch",
    "sector_mismatch",
    "unit_mismatch",
    "no_model_match",
)

_PARSE_CACHE: OrderedDict[tuple[str, int, int], list[dict[str, Any]]] = OrderedDict()
_PARSE_CACHE_LOCK = threading.Lock()


class PreviewError(ValueError):
    """A sanitized, machine-readable preview failure."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def clear_parse_cache() -> None:
    with _PARSE_CACHE_LOCK:
        _PARSE_CACHE.clear()


def _parse_result(path: Path) -> list[dict[str, Any]]:
    """Parse a result CSV through a path+mtime_ns+size bounded cache."""
    stat = path.stat()
    key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    with _PARSE_CACHE_LOCK:
        cached = _PARSE_CACHE.get(key)
        if cached is not None:
            _PARSE_CACHE.move_to_end(key)
            return cached
    records = queries.parse_result_csv(path)
    with _PARSE_CACHE_LOCK:
        _PARSE_CACHE[key] = records
        _PARSE_CACHE.move_to_end(key)
        while _PARSE_CACHE and (
            len(_PARSE_CACHE) > _CACHE_LIMIT
            or sum(len(records) for records in _PARSE_CACHE.values()) > _CACHE_MAX_ROWS
        ):
            _PARSE_CACHE.popitem(last=False)
    return records


def _load_run(run_id: str) -> dict[str, Any]:
    try:
        return gcam_run.find_run(run_id)
    except FileNotFoundError as exc:
        raise PreviewError("run_not_found", "运行记录不存在。") from exc


def _require_run_result_library(run: dict[str, Any], rows: list[dict[str, Any]] | None) -> None:
    """Settle the requested run's own BaseX evidence before archive rows.

    The shared Studio SQLite index only records exports; its absence says
    nothing about this run's result database, and stale index rows must not
    turn a vanished BaseX database into "never queried".
    """
    if not agent_assets.has_results_database(run):
        raise PreviewError("run_results_missing", "结果库不存在。")
    if not rows:
        raise PreviewError("no_archived_results", "该运行没有已归档的查询结果。")


def _archived_cells(
    run: dict[str, Any], rows: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read registered result CSVs for one run without any side effects."""
    if rows is None:
        rows = agent_assets.result_rows_for_run(str(run.get("run_id") or ""))
        _require_run_result_library(run, rows)

    cells, issues, usable = agent_assets.load_run_archive_cells(run, rows=rows)
    if usable == 0:
        raise PreviewError("results_unavailable", "该运行没有可读取的已归档结果。")
    return cells, issues


def _empty_row(raw: dict[str, Any], year: int | None, actual: float | None) -> dict[str, Any]:
    return {
        "metric": str(raw.get("metric") or "").strip(),
        "region": str(raw.get("region") or "").strip(),
        "year": year if year is not None else raw.get("year"),
        "unit": agent_assets._norm_unit(raw.get("unit")),
        "actual": actual,
        "model": None,
        "diff_pct": None,
        "matched": False,
        "reason": None,
        "source_result_id": None,
        "source_result_name": None,
        "source_file": None,
        "source_created_at": None,
        "source_query_id": None,
    }


def _skip_reason(
    entries: list[tuple[dict[str, Any] | None, str | None]],
    identity: CorrectionIdentity,
    levels: AxisLevels,
) -> str:
    """Explain why no archived cell can accept this correction's exact grain.

    Region and sector are settled before unit: a cell in another region or
    sector never explains a unit mismatch for this grain, and a same-region
    same-sector cell with a different unit always does.
    """
    _, unit, region_norm, sector_norm, _ = identity
    same_scope = [
        (scope, reason)
        for scope, reason in entries
        if scope is not None
        and scope["region_norm"] == region_norm
        and scope["sector_norm"] == sector_norm
    ]
    exact_level = [
        (scope, reason) for scope, reason in same_scope
        if agent_assets.levels_match(agent_assets.correction_levels(scope), levels)
    ]
    if same_scope and not exact_level:
        if levels[0] and all(scope["region_level"] != levels[0] for scope, _ in same_scope):
            return "region_level_mismatch"
        return "sector_level_mismatch"
    if exact_level:
        seen: set[str] = set()
        for scope, reason in exact_level:
            if reason == "ambiguous_unit":
                seen.add("ambiguous_unit")
            elif reason == "missing_unit" or not scope["unit"]:
                seen.add("missing_unit")
            elif scope["unit"] != unit:
                seen.add("unit_mismatch")
            elif reason == "missing_data":
                seen.add("missing_data")
        if seen:
            return next(code for code in _REASON_PRIORITY if code in seen)
        return "no_model_match"

    # No cell shares both axes; report the axis that is actually absent.
    region_seen = any(scope is not None and scope["region_norm"] == region_norm for scope, _ in entries)
    sector_seen = any(scope is not None and scope["sector_norm"] == sector_norm for scope, _ in entries)
    if region_seen:
        return "sector_mismatch"
    scoped_reasons = {
        {"region_ambiguous": "region_level_mismatch",
         "sector_ambiguous": "sector_level_mismatch"}.get(reason, reason)
        for scope, reason in entries if scope is None and reason is not None
    }
    if sector_seen:
        return "region_mismatch"
    for code in _REASON_PRIORITY:
        if code in scoped_reasons:
            return code
    return "region_mismatch"


def _compare_row(
    raw: dict[str, Any],
    identity: CorrectionIdentity | None,
    identity_count: int,
    cells_by_metric_year: dict[tuple[str, int], list[tuple[dict[str, Any] | None, str | None]]],
    by_identity: dict[CorrectionIdentity, list[ArchiveCandidate]],
    metrics_present: set[str],
) -> dict[str, Any]:
    year = agent_assets._to_year(raw.get("year"))
    actual = agent_assets._finite_number(raw.get("value"))
    out = _empty_row(raw, year, actual)

    metric_text = out["metric"]
    if not metric_text:
        out["reason"] = "invalid_metric"
        return out
    if year is None:
        out["reason"] = "invalid_year"
        return out
    if actual is None:
        out["reason"] = "missing_correction_value"
        return out
    unit = out["unit"]
    if not unit:
        out["reason"] = "missing_unit"
        return out
    if identity is None:
        out["reason"] = "invalid_metric"
        return out

    metric_key, _, _, _, _ = identity
    entries = cells_by_metric_year.get((metric_key, year), [])
    if not entries:
        out["reason"] = "year_not_found" if metric_key in metrics_present else "metric_not_found"
        return out

    # Duplicate rows inside one set share an exact apply key but disagree on the
    # replacement (apply raises ``ambiguous_correction``), so neither can be
    # previewed as a match.
    if identity_count > 1:
        out["reason"] = "ambiguous_correction"
        return out

    # Keep levels through selection, then check scenario/query ambiguity within
    # the remaining grain. Only finite, exact-unit cells are in this index.
    levels = agent_assets.correction_levels(raw)
    candidates = [
        item for item in by_identity.get(identity, ())
        if agent_assets.levels_match(item[0][2], levels)
    ]
    if not candidates:
        out["reason"] = _skip_reason(entries, identity, levels)
        return out
    reason = agent_assets.level_ambiguity({key[2] for key, _, _ in candidates})
    if reason is not None:
        out["reason"] = reason
        return out
    if len(candidates) > 1:
        has_conflicting_queries = any(reason == "multiple_results" for _, _, reason in candidates)
        out["reason"] = "multiple_results" if has_conflicting_queries else "ambiguous_match"
        return out
    key, cell, reason = candidates[0]
    if cell is None:
        out["reason"] = reason
        return out

    model = agent_assets._finite_number(cell.get("value"))
    if model is None:
        out["reason"] = "missing_data"
        return out
    out["model"] = model
    out["matched"] = True
    out["region_level"], out["sector_level"] = key[2]
    out["source_result_id"] = str(cell.get("result_id") or "") or None
    out["source_result_name"] = str(cell.get("name") or "") or None
    out["source_file"] = str(cell.get("_archive_file") or "") or None
    out["source_created_at"] = str(cell.get("archive_created_at") or "") or None
    out["source_query_id"] = str(cell.get("_archive_query_id") or "") or None
    if model == 0:
        out["diff_pct"] = None
    else:
        try:
            diff = (actual - model) / model * 100.0
        except (OverflowError, ZeroDivisionError):
            diff = None
        out["diff_pct"] = diff if diff is not None and math.isfinite(diff) else None
    return out


def preview_correction(correction_id: str, run_id: str) -> dict[str, Any]:
    """Compare every correction row with one run's archived results."""
    payload = agent_assets.load_correction(correction_id)
    if payload is None:
        raise PreviewError("correction_not_found", "校正集不存在。")
    run = _load_run(run_id)

    # Physical archive state is settled before run usability: a missing result
    # library is not the same thing as a run that never archived a query, and
    # neither is the same thing as a run whose results are not usable.
    rows = agent_assets.result_rows_for_run(str(run.get("run_id") or run_id))
    _require_run_result_library(run, rows)
    scope = agent_assets.run_scope(run)
    if not gcam_run.results_usable(run) or not scope["allowed_uses"]:
        raise PreviewError("results_unavailable", "该运行没有可用于诊断的模型结果。")

    cells, issues = _archived_cells(run, rows=rows)
    cells_by_metric_year: dict[
        tuple[str, int], list[tuple[dict[str, Any] | None, str | None]]
    ] = {}
    metrics_present: set[str] = set()
    for cell in cells:
        metric = agent_assets._norm_metric(cell.get("section"))
        year = agent_assets._to_year(cell.get("year"))
        if not metric or year is None:
            continue
        cell_scope, reason = agent_assets._source_cell_scope(cell)
        cells_by_metric_year.setdefault((metric, year), []).append((cell_scope, reason))
        metrics_present.add(metric)
    resolved_full, ambiguous_full = agent_assets.select_archive_cells(cells)
    by_identity: dict[CorrectionIdentity, list[ArchiveCandidate]] = defaultdict(list)
    for key, cell in resolved_full.items():
        by_identity[key[0]].append((key, cell, None))
    for key, reason in ambiguous_full.items():
        by_identity[key[0]].append((key, None, reason))

    raw_rows = payload.get("rows")
    correction_rows = [
        row if isinstance(row, dict) else {}
        for row in (raw_rows if isinstance(raw_rows, list) else [])
    ]
    identities = [agent_assets.correction_identity(row) for row in correction_rows]
    identity_counts = Counter(
        (identity, agent_assets.correction_levels(row))
        for row, identity in zip(correction_rows, identities) if identity is not None
    )
    compared = [
        _compare_row(
            row,
            identity,
            identity_counts[(identity, agent_assets.correction_levels(row))],
            cells_by_metric_year,
            by_identity,
            metrics_present,
        )
        for row, identity in zip(correction_rows, identities)
    ]
    matched = sum(1 for row in compared if row["matched"])

    return {
        "id": str(payload.get("id") or correction_id),
        "name": str(payload.get("name") or ""),
        "run_id": str(run.get("run_id") or run_id),
        "total": len(compared),
        "matched": matched,
        "unmatched": len(compared) - matched,
        "rows": compared[:MAX_PREVIEW_ROWS],
        "truncated": len(compared) > MAX_PREVIEW_ROWS,
        "issues": issues,
        "run_status": str(run.get("status") or "unknown"),
        "target_status": scope.get("target_status"),
        "allowed_uses": list(scope.get("allowed_uses") or []),
        "result_scope": "diagnostic",
        "diagnostic": True,
        "claim_allowed": False,
    }
