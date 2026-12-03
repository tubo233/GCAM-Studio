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
from collections import Counter, OrderedDict
from pathlib import Path
from typing import Any

from ..db import db_path, list_rows
from . import agent_assets, gcam_run, queries

MAX_PREVIEW_ROWS = 2000
_CACHE_LIMIT = 8
_CACHE_MAX_ROWS = 200_000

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


def _load_scope(run_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        run = gcam_run.find_run(run_id)
    except FileNotFoundError as exc:
        raise PreviewError("run_not_found", "运行记录不存在。") from exc
    scope = agent_assets.run_scope(run)
    if not gcam_run.results_usable(run) or not scope["allowed_uses"]:
        raise PreviewError("results_unavailable", "该运行没有可用于诊断的模型结果。")
    return run, scope


def _archived_cells(run: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read registered result CSVs for one run without any side effects."""
    if not db_path().is_file():
        raise PreviewError("results_unavailable", "该运行没有已归档的查询结果。")
    rows = list_rows(
        "SELECT * FROM results WHERE run_id = ? ORDER BY created_at, id",
        (str(run.get("run_id") or ""),),
    )
    if not rows:
        raise PreviewError("results_unavailable", "该运行没有已归档的查询结果。")

    cells: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    usable = 0
    for row in rows:
        result_id = str(row.get("id") or "")
        try:
            path = agent_assets.result_file(row, run)
            records = _parse_result(path)
            prepared = [
                {**cell, "result_id": result_id}
                for cell in queries.result_cells(records)
            ]
            if not prepared:
                raise ValueError("result file has no usable cells")
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            issues.append({
                "result_id": result_id,
                "code": "result_unavailable",
                "detail": "结果文件缺失或无法解析。",
            })
            continue
        usable += 1
        cells.extend(prepared)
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
    }


def _skip_reason(
    entries: list[tuple[dict[str, Any] | None, str | None]],
    identity: tuple[str, str, str, str, int],
) -> str:
    """Explain why no archived cell can accept this correction's exact grain."""
    _, unit, region_norm, sector_norm, _ = identity
    seen: set[str] = set()
    for scope, reason in entries:
        if scope is None:
            if reason == "unsupported_dimension":
                seen.add("unsupported_dimension")
            elif reason == "region_ambiguous":
                seen.add("region_level_mismatch")
            elif reason == "sector_ambiguous":
                seen.add("sector_level_mismatch")
            continue
        if scope["region_norm"] != region_norm:
            seen.add("region_mismatch")
        elif scope["sector_norm"] != sector_norm:
            seen.add("sector_mismatch")
        elif reason == "ambiguous_unit":
            # The parser's preferred unit cannot settle a conflict on this grain.
            seen.add("ambiguous_unit")
        elif scope["unit"] != unit:
            seen.add("missing_unit" if not scope["unit"] else "unit_mismatch")
        elif reason == "missing_data":
            seen.add("missing_data")
    if not seen:
        return "no_model_match"
    return next(code for code in _REASON_PRIORITY if code in seen)


def _compare_row(
    raw: dict[str, Any],
    identity: tuple[str, str, str, str, int] | None,
    identity_count: int,
    cells_by_metric_year: dict[tuple[str, int], list[tuple[dict[str, Any] | None, str | None]]],
    cells_by_key: dict[tuple[str, str, str, str, int], list[dict[str, Any]]],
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

    # Only cells accepted by the shared predicate enter the exact-match index.
    matches = cells_by_key.get(identity, [])
    if not matches:
        out["reason"] = _skip_reason(entries, identity)
        return out
    if len({str(cell.get("result_id") or "") for cell in matches}) > 1:
        out["reason"] = "multiple_results"
        return out
    if len(matches) > 1:
        out["reason"] = "ambiguous_match"
        return out

    cell = matches[0]
    model = agent_assets._finite_number(cell.get("value"))
    if model is None:
        out["reason"] = "missing_data"
        return out
    out["model"] = model
    out["matched"] = True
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
    run, scope = _load_scope(run_id)

    cells, issues = _archived_cells(run)
    cells_by_metric_year: dict[
        tuple[str, int], list[tuple[dict[str, Any] | None, str | None]]
    ] = {}
    cells_by_key: dict[tuple[str, str, str, str, int], list[dict[str, Any]]] = {}
    metrics_present: set[str] = set()
    for cell in cells:
        metric = agent_assets._norm_metric(cell.get("section"))
        year = agent_assets._to_year(cell.get("year"))
        if not metric or year is None:
            continue
        cell_scope, reason = agent_assets._source_cell_scope(cell)
        cells_by_metric_year.setdefault((metric, year), []).append((cell_scope, reason))
        metrics_present.add(metric)
        if cell_scope is not None and reason is None:
            key = (
                cell_scope["metric"], cell_scope["unit"], cell_scope["region_norm"],
                cell_scope["sector_norm"], cell_scope["year"],
            )
            cells_by_key.setdefault(key, []).append(cell)

    raw_rows = payload.get("rows")
    correction_rows = [
        row if isinstance(row, dict) else {}
        for row in (raw_rows if isinstance(raw_rows, list) else [])
    ]
    identities = [agent_assets.correction_identity(row) for row in correction_rows]
    identity_counts = Counter(identity for identity in identities if identity is not None)
    compared = [
        _compare_row(
            row,
            identity,
            identity_counts.get(identity, 0) if identity is not None else 0,
            cells_by_metric_year,
            cells_by_key,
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
