"""Real-data corrections and output templates for the GCAM-China Studio agent.

Design notes
------------
* The correction library holds trusted measured values that must replace the
  model's own output inside the AI agent only. It never writes to the model
  directory, to a profile overlay or to an exported result CSV - the overlay
  happens in memory on the read path (see :func:`apply_corrections`).
* The template library holds examples of the output the user expects. A
  template may be used as a *reference* (mimic structure and style) or as a
  *fill-in shell* (keep the original columns and write values into them); the
  agent decides which mode fits the question.
* Uploads are stored verbatim under ``data/agent`` so the user can always
  re-check what was uploaded, plus a parsed JSON summary used at runtime.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import math
import re
import shutil
import sqlite3
import threading
import unicodedata
import uuid
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..config import PATHS, chat_template_file
from .region_names import region_match_key

LOG = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_EXCERPT_CHARS = 6000
MAX_ROWS = 20000

SUPPORTED_SUFFIXES = {".csv", ".tsv", ".xlsx", ".xlsm", ".xls", ".docx", ".pdf", ".txt", ".md"}
TABLE_SUFFIXES = {".csv", ".tsv", ".xlsx", ".xlsm", ".xls"}
DOC_SUFFIXES = {".docx", ".pdf", ".txt", ".md"}

YEAR_RE = re.compile(r"(19|20|21)\d{2}")

# --------------------------------------------------------------------------- column aliases
# Uploaded workbooks are written by hand, so accept both Chinese and English
# header names. Keys are normalised (lowercase, no spaces/underscores).
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "metric": (
        "metric", "metrics", "indicator", "index", "item", "name", "variable", "query", "querytitle",
        "section", "指标", "指标名称", "指标名", "查询标题", "查询", "项目", "项目名称", "名称", "变量",
        "科目", "指标代码", "指标编码", "指标id", "项",
    ),
    "region": (
        "region", "regionname", "province", "area", "zone", "geo",
        "地区", "地区名称", "区域", "省份", "省", "国家", "行政区", "地域",
    ),
    "sector": (
        "sector", "subsector", "industry", "fuel", "category", "type",
        "部门", "行业", "品种", "能源品种", "分类", "类别", "部门/行业", "用能部门",
    ),
    "year": (
        "year", "yr", "date", "time", "period",
        "年份", "年度", "年", "时间", "时期",
    ),
    "value": (
        "value", "val", "number", "amount", "quantity", "data", "result", "reading",
        "数值", "值", "数值(单位)", "数值（单位）", "数据", "结果", "实际值", "实测值", "实绩",
    ),
    "unit": ("unit", "units", "单位", "计量单位", "单位说明"),
    "note": ("note", "notes", "remark", "comment", "source", "说明", "备注", "注释", "来源", "口径"),
}

def _norm_key(text: Any) -> str:
    """Normalise a header cell for alias matching."""
    raw = unicodedata.normalize("NFKC", str(text or "")).strip().lower()
    return re.sub(r"[\s_\-（）()\[\]【】/、,.:：;；]+", "", raw)


def _norm_metric(text: Any) -> str:
    """Canonical spelling for an identifier, without fuzzy or substring matching."""
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).casefold().split())


def _norm_unit(text: Any) -> str:
    """Normalise unit whitespace/width while preserving exact symbol casing."""
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).split())


class MetricAggregationError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text or text in {"-", "--", "—", "NA", "na", "N/A", "null", "None"}:
        return None
    # Strip a trailing unit so "96.8 MtCO2" becomes 96.8.
    match = re.match(r"^(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)", text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _to_year(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        year = int(value)
        return year if 1900 <= year <= 2100 else None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        year = int(text)
        return year if 1900 <= year <= 2100 else None
    match = YEAR_RE.search(text)
    return int(match.group(0)) if match else None


# --------------------------------------------------------------------------- paths
def agent_root() -> Path:
    return PATHS.data / "agent"


def corrections_dir() -> Path:
    return agent_root() / "corrections"


def templates_dir() -> Path:
    return agent_root() / "templates"


def exports_dir() -> Path:
    return agent_root() / "exports"


def _ensure_dirs() -> None:
    for path in (corrections_dir(), templates_dir(), exports_dir()):
        path.mkdir(parents=True, exist_ok=True)


def _index_path(kind: str) -> Path:
    return (corrections_dir() if kind == "corrections" else templates_dir()) / "index.json"


def _read_index(kind: str) -> list[dict[str, Any]]:
    path = _index_path(kind)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return []
    return data if isinstance(data, list) else []


def _read_index_strict(kind: str) -> list[dict[str, Any]] | None:
    """Read an existing index without treating corruption as an empty library.

    ``_read_index`` is deliberately tolerant for ordinary listing.  Destructive
    callers such as the legacy migration must not confuse "unreadable" with
    "empty" and overwrite a user's library, so they use this reader and skip
    when it returns ``None``.
    """
    path = _index_path(kind)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    if not isinstance(data, list):
        return None
    if not all(
        isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and bool(item.get("id"))
        for item in data
    ):
        return None
    return data


def _write_index(kind: str, items: list[dict[str, Any]]) -> None:
    _ensure_dirs()
    path = _index_path(kind)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# --------------------------------------------------------------------------- parsing
def _detect_columns(columns: list[str]) -> dict[str, str]:
    """Map canonical field names onto the actual header cells of a sheet."""
    mapping: dict[str, str] = {}
    used: set[str] = set()
    normalised = [(col, _norm_key(col)) for col in columns]
    for field, aliases in COLUMN_ALIASES.items():
        # Exact alias match first, then a containment match for compound headers
        # such as "数值(MtCO2)" or "四川 2025".
        for alias in aliases:
            alias_norm = _norm_key(alias)
            for col, col_norm in normalised:
                if col in used:
                    continue
                if col_norm == alias_norm:
                    mapping[field] = col
                    used.add(col)
                    break
            if field in mapping:
                break
        if field in mapping:
            continue
        for alias in aliases:
            alias_norm = _norm_key(alias)
            if len(alias_norm) < 2:
                continue
            for col, col_norm in normalised:
                if col in used or col_norm in {"", "year"}:
                    continue
                if alias_norm in col_norm and len(col_norm) <= len(alias_norm) + 12:
                    mapping[field] = col
                    used.add(col)
                    break
            if field in mapping:
                break
    return mapping


def _axis_columns(columns: list[str], aliases: tuple[str, ...]) -> list[str]:
    """Return every header column matching an axis (exact first, then compound)."""
    norm_aliases = [_norm_key(alias) for alias in aliases]
    matched: list[str] = []
    for col in columns:
        col_norm = _norm_key(col)
        if not col_norm or col_norm == "year":
            continue
        if col_norm in norm_aliases or any(
            len(a) >= 2 and a in col_norm and len(col_norm) <= len(a) + 12
            for a in norm_aliases
        ):
            matched.append(col)
    return matched


def _rows_from_table(header: list[str], body: list[list[Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """Turn a wide sheet into normalised long-form correction rows."""
    columns = [str(c or "").strip() for c in header]
    mapping = _detect_columns(columns)
    level_columns = {_norm_key(col): col for col in columns if _norm_key(col) in {"regionlevel", "sectorlevel"}}
    member_columns = [col for col in columns if col not in level_columns.values()]
    region_cols = _axis_columns(member_columns, COLUMN_ALIASES["region"])
    sector_cols = _axis_columns(member_columns, COLUMN_ALIASES["sector"])
    notes: list[str] = []
    missing = [f for f in ("metric", "year", "value") if f not in mapping]
    year_cols = [c for c in columns if YEAR_RE.fullmatch(c.strip())]
    wide = "year" not in mapping and bool(year_cols)
    if wide:
        missing = [f for f in ("metric",) if f not in mapping]
    if missing:
        notes.append("缺少必需列：" + "、".join(missing))

    rows: list[dict[str, Any]] = []
    if wide:
        notes.append("按年份列（宽表）解析")
    skipped_ambiguous = 0

    for raw in body:
        record = {c: raw[i] if i < len(raw) else None for i, c in enumerate(columns) if c}
        if not any(str(v).strip() for v in record.values() if v is not None):
            continue
        metric = record.get(mapping["metric"]) if "metric" in mapping else None
        metric_text = str(metric or "").strip()
        if not metric_text:
            continue
        region_vals = {col: record.get(col) for col in region_cols}
        sector_vals = {col: record.get(col) for col in sector_cols}
        region_scope = (
            _axis_scope(region_vals, tuple(region_cols), region_match_key)
            if region_cols else ("", "", "")
        )
        sector_scope = _axis_scope(sector_vals, tuple(sector_cols)) if sector_cols else ("", "", "")
        if region_scope is None or sector_scope is None:
            skipped_ambiguous += 1
            continue
        region, _, region_column = region_scope
        sector, _, sector_column = sector_scope
        # Generic member headers are also used by older uploads. Specific
        # axis headers or explicit level columns pin the correction's grain.
        levels = {}
        for axis, member_column, keys in (
            ("region", region_column, _REGION_KEYS), ("sector", sector_column, _SECTOR_KEYS),
        ):
            level = _norm_metric(record.get(level_columns.get(f"{axis}level", "")))
            column_level = _norm_key(member_column)
            if not level and column_level in keys and column_level != axis:
                level = column_level
            if level:
                levels[f"{axis}_level"] = level
        unit = _norm_unit(record.get(mapping["unit"], "")) if "unit" in mapping else ""
        note = str(record.get(mapping["note"], "") or "").strip() if "note" in mapping else ""
        value_raw = record.get(mapping["value"]) if "value" in mapping else None

        if wide:
            for col in year_cols:
                year = _to_year(col)
                value = _to_float(record.get(col))
                if year is None or value is None:
                    continue
                rows.append({
                    "metric": metric_text, "region": region, "sector": sector,
                    "year": year, "value": value, "unit": unit, "note": note, **levels,
                })
                if len(rows) >= MAX_ROWS:
                    notes.append(f"条目超过 {MAX_ROWS} 条，已截断")
                    break
            if len(rows) >= MAX_ROWS:
                break
            continue

        year = _to_year(record.get(mapping["year"])) if "year" in mapping else None
        value = _to_float(value_raw)
        if year is None or value is None:
            continue
        rows.append({
            "metric": metric_text, "region": region, "sector": sector,
            "year": year, "value": value, "unit": unit, "note": note, **levels,
        })
        if len(rows) >= MAX_ROWS:
            notes.append(f"条目超过 {MAX_ROWS} 条，已截断")
            break
    if skipped_ambiguous:
        notes.append(f"跳过 {skipped_ambiguous} 条多层级地区/部门冲突行")
    return rows, notes


def _parse_csv(raw: bytes) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    text = None
    for encoding in ("utf-8-sig", "gb18030", "cp1252"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("无法识别文件编码，请另存为 UTF-8 CSV。")
    sample = text[:4096]
    delimiter = ","
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=",\t;|").delimiter
    except csv.Error:
        if "\t" in sample:
            delimiter = "\t"
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    table = [row for row in reader if any(str(c).strip() for c in row)]
    if len(table) < 2:
        raise ValueError("CSV 至少需要表头和一行数据。")
    header, body = table[0], table[1:]
    rows, notes = _rows_from_table(header, body)
    return rows, notes, [{"name": "CSV", "rows": len(rows), "columns": [str(c) for c in header if c]}]


def _parse_excel(raw: bytes) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    from openpyxl import load_workbook

    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > 2000 or sum(e.file_size for e in entries) > 64 * 1024 * 1024:
            raise ValueError("Excel 文件展开后过大。")
    workbook = load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
    rows: list[dict[str, Any]] = []
    notes: list[str] = []
    sheets: list[dict[str, Any]] = []
    for name in workbook.sheetnames:
        sheet = workbook[name]
        table: list[list[Any]] = []
        for row in sheet.iter_rows(values_only=True):
            table.append(list(row))
            if len(table) > 5000:
                break
        table = [r for r in table if any(c is not None and str(c).strip() for c in r)]
        if len(table) < 2:
            continue
        parsed, sheet_notes = _rows_from_table(table[0], table[1:])
        rows.extend(parsed)
        notes.extend(sheet_notes)
        sheets.append({"name": name, "rows": len(parsed), "columns": [str(c) for c in table[0] if c is not None]})
    workbook.close()
    if not rows:
        raise ValueError("未能在 Excel 中找到可用的数据表（需要表头与数据行）。")
    return rows, notes, sheets


def _parse_docx_tables(raw: bytes) -> list[list[list[Any]]]:
    from docx import Document

    document = Document(io.BytesIO(raw))
    tables: list[list[list[Any]]] = []
    for table in document.tables:
        grid = [[cell.text.strip() for cell in row.cells] for row in table.rows]
        if len(grid) >= 2:
            tables.append(grid)
    return tables


def _parse_pdf_text(raw: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(raw))
    parts = []
    for page in reader.pages[:80]:
        try:
            parts.append(page.extract_text() or "")
        except Exception:
            continue
    return "\n".join(parts)


def _text_to_rows(text: str) -> list[dict[str, Any]]:
    """Best-effort extraction of "metric year value" triples from free text.

    Word and PDF files rarely carry tidy tables, so accept lines that contain
    a year and a number, e.g. "2025年四川省发电量 320.5 TWh".
    """
    rows: list[dict[str, Any]] = []
    pattern = re.compile(
        r"(?P<metric>[^\d\n]{2,40}?)\s*[:：]?\s*(?P<year>(19|20|21)\d{2})\s*(?:年|年度)?\s*[:：]?\s*"
        r"(?P<value>-?\d+(?:\.\d+)?)\s*(?P<unit>[^\d\n]{0,16})"
    )
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        for match in pattern.finditer(line):
            metric = match.group("metric").strip(" \t:：-—·、,，")
            if len(metric) < 2:
                continue
            rows.append({
                "metric": metric,
                "region": "",
                "sector": "",
                "year": int(match.group("year")),
                "value": float(match.group("value")),
                "unit": match.group("unit").strip(),
                "note": "",
            })
            if len(rows) >= MAX_ROWS:
                return rows
    return rows


def parse_correction_file(name: str, raw: bytes) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse an uploaded correction file into normalised long-form rows.

    Returns the rows plus a metadata dict (parser notes, detected sheets).
    """
    suffix = Path(name).suffix.lower()
    notes: list[str] = []
    sheets: list[dict[str, Any]] = []
    if suffix in {".csv", ".tsv"}:
        rows, notes, sheets = _parse_csv(raw)
    elif suffix in {".xlsx", ".xlsm", ".xls"}:
        rows, notes, sheets = _parse_excel(raw)
    elif suffix == ".docx":
        from docx import Document

        rows = []
        for grid in _parse_docx_tables(raw):
            parsed, table_notes = _rows_from_table(grid[0], grid[1:])
            rows.extend(parsed)
            notes.extend(table_notes)
        if not rows:
            text = "\n".join(p.text for p in Document(io.BytesIO(raw)).paragraphs)
            rows = _text_to_rows(text)
            if rows:
                notes.append("未找到表格，已按正文中的“指标-年份-数值”提取")
    elif suffix == ".pdf":
        rows = _text_to_rows(_parse_pdf_text(raw))
        if rows:
            notes.append("PDF 按正文中的“指标-年份-数值”提取")
    else:
        raise ValueError(f"暂不支持的文件格式：{suffix or name}")
    if not rows:
        raise ValueError("未能从文件中解析出校正条目。请确认表格含指标、年份、数值三列。")
    meta = {"notes": notes, "sheets": sheets}
    return rows[:MAX_ROWS], meta


# --------------------------------------------------------------------------- correction index
def list_corrections() -> list[dict[str, Any]]:
    """Return the correction library index (metadata only, no row payload)."""
    return _read_index("corrections")


def load_correction(corr_id: str) -> dict[str, Any] | None:
    for item in _read_index("corrections"):
        if item.get("id") == corr_id:
            path = corrections_dir() / "parsed" / f"{corr_id}.json"
            if path.is_file():
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    return None
                return payload if isinstance(payload, dict) else None
    return None


def active_corrections() -> list[dict[str, Any]]:
    """Load every enabled correction set that has parsed rows."""
    active: list[dict[str, Any]] = []
    for item in _read_index("corrections"):
        if not item.get("enabled", True):
            continue
        payload = load_correction(str(item.get("id") or ""))
        if payload and payload.get("rows"):
            active.append(payload)
    return active


def add_correction(name: str, filename: str, raw: bytes) -> dict[str, Any]:
    """Store an uploaded correction file and register it in the index."""
    _ensure_dirs()
    digest = hashlib.sha256(raw).hexdigest()[:16]
    corr_id = f"corr_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{digest[:6]}"
    rows, meta = parse_correction_file(filename, raw)
    payload = {
        "id": corr_id,
        "name": name.strip() or Path(filename).stem,
        "source_file": filename,
        "uploaded_at": _now(),
        "enabled": True,
        "notes": meta.get("notes", []),
        "sheets": meta.get("sheets", []),
        "rows": rows,
    }
    _write_json(corrections_dir() / "parsed" / f"{corr_id}.json", payload)
    original = corrections_dir() / "originals" / f"{corr_id}_{Path(filename).name}"
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_bytes(raw)
    index = _read_index("corrections")
    index.append({
        "id": corr_id,
        "name": payload["name"],
        "source_file": filename,
        "uploaded_at": payload["uploaded_at"],
        "enabled": True,
        "rows": len(rows),
        "notes": payload["notes"],
        "coverage": _coverage(rows),
        "original": original.name,
    })
    _write_index("corrections", index)
    return payload


def toggle_correction(corr_id: str, enabled: bool) -> dict[str, Any]:
    index = _read_index("corrections")
    for item in index:
        if item.get("id") == corr_id:
            item["enabled"] = enabled
            _write_index("corrections", index)
            return item
    raise ValueError("校正集不存在。")


def delete_correction(corr_id: str) -> None:
    index = [item for item in _read_index("corrections") if item.get("id") != corr_id]
    _write_index("corrections", index)
    (corrections_dir() / "parsed" / f"{corr_id}.json").unlink(missing_ok=True)
    originals = corrections_dir() / "originals"
    if originals.is_dir():
        for path in originals.glob(f"{corr_id}_*"):
            path.unlink(missing_ok=True)


def _coverage(rows: list[dict[str, Any]]) -> dict[str, Any]:
    years = sorted({int(r["year"]) for r in rows if r.get("year")})
    regions = sorted({str(r.get("region") or "") for r in rows if r.get("region")})
    sectors = sorted({str(r.get("sector") or "") for r in rows if r.get("sector")})
    metrics = sorted({str(r.get("metric") or "") for r in rows if r.get("metric")})
    return {
        "years": years[:20],
        "regions": regions[:20],
        "sectors": sectors[:20],
        "metrics": metrics[:20],
        "metric_count": len(metrics),
    }


# --------------------------------------------------------------------------- correction matching
def _metric_matches(section: str, metric: str) -> bool:
    return bool(_norm_metric(section)) and _norm_metric(section) == _norm_metric(metric)


def _region_matches(section_region: str, correction_region: str) -> bool:
    return region_match_key(section_region) == region_match_key(correction_region)


AGGREGATE_LABELS = {
    "total", "all", "national", "aggregate", "sum", "world", "global",
    "合计", "小计", "总计", "全国", "全球", "汇总", "总", "全部",
}
_REGION_KEYS = ("region", "province", "country", "geography")
_SECTOR_KEYS = ("sector", "subsector", "fuel", "industry", "category")
_FINAL_TARGET_PREFIX = "Target finding for all years completed with status"
_FINAL_TARGET = re.compile(r"Target finding for all years completed with status\s+(\d+)(?=\.|\s|$)")
_TARGET_DISPATCH = re.compile(r"Policy Target Runner:\s+scenario dispatch #\d+")
_FAILED_PERIOD = re.compile(r"Model did not solve period \d+")
_CALIBRATION_FAIL = re.compile(r"Model did not calibrate successfully in period \d+")
_TARGET_SOLVER_ERRORS = (
    "Failed due to invalid trial price generated by solver.",
    "Exiting target finding search as the iterations limit was reached.",
    "Failed because target is too high",
)


def _safe_run_dir(run: dict[str, Any]) -> Path | None:
    raw = run.get("run_dir")
    if not raw:
        return None
    try:
        run_dir = Path(raw).resolve()
        if run_dir.is_relative_to(PATHS.data.resolve()) and run_dir.is_dir():
            return run_dir
    except (OSError, RuntimeError, TypeError, ValueError):
        pass
    return None


def _safe_data_file(raw: Any, run_dir: Path | None) -> Path | None:
    if not raw:
        return None
    try:
        path = Path(raw).resolve()
        data_root = PATHS.data.resolve()
        if not path.is_relative_to(data_root) or not path.is_file():
            return None
        if run_dir is not None and not path.is_relative_to(run_dir):
            return None
        return path
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _has_basex_db(run: dict[str, Any], run_dir: Path | None) -> tuple[bool, bool]:
    """Return (db_specified_or_present, has_basex_files)."""
    candidates: list[Path] = []
    if run.get("db"):
        try:
            db_path = Path(run["db"]).resolve()
            if db_path.is_relative_to(PATHS.data.resolve()) and (run_dir is None or db_path.is_relative_to(run_dir)):
                candidates.append(db_path)
            else:
                return True, False
        except (OSError, RuntimeError, TypeError, ValueError):
            return True, False
    elif run_dir is not None:
        candidates.append((run_dir / "database_basexdb").resolve())
    else:
        return False, False
    for db_path in candidates:
        if db_path.is_dir() and any(f.is_file() for f in db_path.glob("*.basex")):
            return True, True
    return bool(run.get("db") or run_dir is not None), False


def has_results_database(run: dict[str, Any]) -> bool:
    """Whether this run's own BaseX result database still exists on disk.

    Uses the same run-directory validation and ``db``/``run_dir`` fallback as
    :func:`run_scope`, so manifests written before ``db`` was recorded still
    resolve.  A shared Studio archive index is deliberately not consulted.
    """
    return _has_basex_db(run, _safe_run_dir(run))[1]


def _read_config_find_path(run_dir: Path | None) -> bool | None:
    if run_dir is None:
        return None
    cfg = _safe_data_file(run_dir / "configuration.xml", run_dir)
    if cfg is None:
        return None
    try:
        from lxml import etree

        root = etree.parse(str(cfg), etree.XMLParser(resolve_entities=False, no_network=True)).getroot()
    except Exception:
        return None
    bools = {
        (v.get("name") or "").strip(): (v.text or "").strip().lower()
        for v in root.findall("./Bools/Value")
    }
    if "BatchMode" in bools and bools["BatchMode"] in {"1", "true"}:
        return False
    if "find-path" in bools:
        if bools["find-path"] in {"1", "true"}:
            return True
        if bools["find-path"] in {"0", "false"}:
            return False
    return None


def _read_target_finder_log(run_dir: Path | None) -> tuple[bool, bool, str | None, bool]:
    """Read target_finder_log.txt and return (present, has_content, final_status, has_solver_error)."""
    if run_dir is None:
        return False, False, None, False
    for candidate in (run_dir / "logs" / "target_finder_log.txt", run_dir / "target_finder_log.txt"):
        report = _safe_data_file(candidate, run_dir)
        if report is None:
            continue
        status: str | None = None
        solver_error = False
        saw_content = False
        try:
            with report.open(encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    if line.strip():
                        saw_content = True
                    if "Model run beginning." in line or "Starting new scenario:" in line:
                        status = None
                        solver_error = False
                    elif _TARGET_DISPATCH.search(line):
                        status = None
                    if _FINAL_TARGET_PREFIX in line:
                        match = _FINAL_TARGET.search(line)
                        status = match[1] if match else None
                    if any(err in line for err in _TARGET_SOLVER_ERRORS):
                        solver_error = True
                        status = None
        except OSError:
            return True, True, None, False
        return True, saw_content, status, solver_error
    return False, False, None, False


def _read_gcam_log(run: dict[str, Any], run_dir: Path | None) -> dict[str, bool] | None:
    candidates: list[Any] = []
    if run.get("log"):
        candidates.append(run["log"])
    if run_dir is not None:
        candidates.append(run_dir / "gcam.log")
    log_path = next((p for p in (_safe_data_file(c, run_dir) for c in candidates) if p is not None), None)
    if log_path is None:
        return None
    started = False
    all_solved = False
    failed_period = False
    calibration_failed = False
    target_error = False
    try:
        with log_path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if "Model run beginning." in line or _TARGET_DISPATCH.search(line):
                    started = True
                    all_solved = False
                    failed_period = False
                    calibration_failed = False
                    target_error = False
                if "All model periods solved correctly." in line:
                    all_solved = True
                if _FAILED_PERIOD.search(line):
                    failed_period = True
                if _CALIBRATION_FAIL.search(line):
                    calibration_failed = True
                if any(err in line for err in _TARGET_SOLVER_ERRORS):
                    target_error = True
    except OSError:
        return None
    return {
        "started": started,
        "all_solved": all_solved,
        "failed_period": failed_period,
        "calibration_failed": calibration_failed,
        "target_error": target_error,
    }


def run_scope(run: dict[str, Any]) -> dict[str, Any]:
    """Separate evidence of target achievement from the usability of results."""
    inputs = run.get("inputs")
    find_path: bool | None = run.get("find_path") if isinstance(run.get("find_path"), bool) else None
    find_path_source = "manifest" if find_path is not None else None
    if find_path is None and isinstance(inputs, dict) and isinstance(inputs.get("find_path"), bool):
        find_path = inputs["find_path"]
        find_path_source = "manifest"

    run_dir = _safe_run_dir(run)
    if find_path is None:
        cfg_fp = _read_config_find_path(run_dir)
        if cfg_fp is not None:
            find_path = cfg_fp
            find_path_source = "configuration"

    tf_present, tf_has_content, tf_status, tf_solver_error = (
        _read_target_finder_log(run_dir) if find_path is not False else (False, False, None, False)
    )
    if find_path is None and tf_has_content:
        find_path = True

    gcam_log = _read_gcam_log(run, run_dir)
    db_checked, has_db = _has_basex_db(run, run_dir)

    run_status = str(run.get("status") or "").strip().lower()
    in_progress_or_aborted = run_status in {"running", "queued", "cancelled", "interrupted", "dry-run"}
    validation_only = bool(run.get("validation_only"))
    has_period_errors = bool(run.get("failed_periods") or run.get("calibration_warnings"))
    log_target_error = bool(run.get("target_error")) or tf_solver_error or bool(gcam_log and gcam_log["target_error"])

    if in_progress_or_aborted or has_period_errors:
        model_complete = False
    elif gcam_log is not None:
        model_complete = gcam_log["all_solved"] and not gcam_log["failed_period"] and not gcam_log["calibration_failed"]
    elif run_status == "success":
        model_complete = run.get("all_periods_solved") is not False and run.get("results_available") is not False
    elif run_status == "failed":
        model_complete = run.get("all_periods_solved") is True and run.get("results_available") is not False
    else:
        model_complete = False

    complete_db = model_complete and (has_db if (db_checked or run_status == "failed") else True)
    declared = str(run.get("target_status") if run.get("target_status") is not None else "").strip()
    declared_outcome = str(run.get("target_outcome") or "").strip()

    # Determine target_status strictly:
    # - "achieved" ONLY when find_path is not False, model run actually succeeded,
    #   not validation_only, no errors, complete DB, AND target_finder_log's final
    #   dispatch explicitly ended with status 1.
    # - "not_applicable" ONLY when find_path is explicitly False (baseline).
    # - "unknown" when find_path is None (never conflated with baseline!).
    if find_path is False:
        target_status = "not_applicable"
        evidence = find_path_source
    elif find_path is None:
        if log_target_error or declared in {"0", "not_achieved"} or declared_outcome == "not_achieved":
            target_status = "not_achieved"
            evidence = "gcam_log" if (gcam_log and gcam_log["target_error"]) else ("manifest" if (declared or declared_outcome) else None)
        else:
            target_status = "unknown"
            evidence = None
    else:
        # find_path is True
        if tf_status == "1" and not log_target_error:
            if run_status == "success" and not validation_only and complete_db:
                target_status = "achieved"
            else:
                target_status = "unconfirmed"
            evidence = "target_finder_log"
        elif tf_status == "0" or tf_solver_error or (gcam_log and gcam_log["target_error"]) or declared in {"0", "not_achieved"} or declared_outcome == "not_achieved":
            target_status = "not_achieved"
            if tf_status == "0" or tf_solver_error:
                evidence = "target_finder_log"
            elif gcam_log and gcam_log["target_error"]:
                evidence = "gcam_log"
            else:
                evidence = "manifest"
        else:
            target_status = "unconfirmed"
            evidence = "target_finder_log" if tf_present else ("manifest" if declared else None)

    # Determine allowed uses and scope:
    # - Failed runs with complete DB are strictly diagnosis-only.
    # - Successful find_path runs whose target failed/unconfirmed are diagnosis-only.
    # - Validation-only successful runs allow validation only.
    # - Baseline successful runs allow scenario_analysis & scenario_comparison.
    # - Target-achieved successful runs allow scenario_analysis, scenario_comparison & target_achieved_claim.
    uses: list[str] = []
    if not complete_db or run_status not in {"success", "failed"}:
        scope = "unavailable"
        result_status = "unavailable"
    elif run_status == "failed":
        uses = ["diagnosis"]
        scope = "diagnostic"
        result_status = "diagnostic"
    elif validation_only:
        uses = ["validation"]
        scope = "validation_only"
        result_status = "diagnostic"
    elif find_path is True:
        if target_status == "achieved":
            uses = ["scenario_analysis", "scenario_comparison", "target_achieved_claim"]
            scope = "target_achieved"
            result_status = "available"
        else:
            uses = ["diagnosis"]
            scope = "diagnostic"
            result_status = "diagnostic"
    elif find_path is False:
        if log_target_error:
            uses = ["diagnosis"]
            scope = "diagnostic"
            result_status = "diagnostic"
        else:
            uses = ["scenario_analysis", "scenario_comparison"]
            scope = "baseline"
            result_status = "available"
    else:
        # find_path is None (unknown) and run succeeded without errors
        if log_target_error or target_status == "not_achieved":
            uses = ["diagnosis"]
            scope = "diagnostic"
            result_status = "diagnostic"
        else:
            uses = ["scenario_analysis", "scenario_comparison"]
            scope = "unknown"
            result_status = "available"

    usages = list(uses)
    if target_status == "achieved":
        usages.append("target_conclusion")
    return {
        "target_status": target_status,
        "allowed_uses": uses,
        "allowed_usages": usages,
        "target_status_source": evidence,
        "scope": scope,
        "result_scope": scope,
        "result_status": result_status,
        "target_met": target_status == "achieved",
        "complete_db": complete_db,
    }


def _basis(args: dict[str, Any]) -> str:
    if "_basis" in args and args["_basis"] is not None:
        basis = args["_basis"]
    else:
        basis = args.get("basis", "raw")
    if basis not in ("raw", "corrected"):
        raise ValueError("basis must be raw or corrected.")
    if "_basis" in args and "basis" in args and args["basis"] is not None:
        if args["basis"] not in ("raw", "corrected"):
            raise ValueError("basis must be raw or corrected.")
    return basis


def _require_target(args: dict[str, Any], run: dict[str, Any]) -> None:
    if "_require_target" in args and args["_require_target"] is not None:
        required = args["_require_target"]
    else:
        required = args.get("require_target", False)
    if not isinstance(required, bool):
        raise ValueError("require_target must be a boolean.")
    scope = run if "allowed_uses" in run else run_scope(run)
    if required and scope["target_status"] != "achieved":
        raise ValueError(f"Target achievement is required. This run is {scope['target_status']}.")


def result_file(row: dict[str, Any], run: dict[str, Any]) -> Path:
    """Resolve only a CSV underneath this run's own Studio results directory."""
    try:
        raw_run_dir = Path(run["run_dir"])
        run_dir = raw_run_dir.resolve()
        result_dir = (run_dir / "results").resolve()
        raw_path = Path(row["path"])
        path = raw_path.resolve()
        if (
            row["run_id"] == run["run_id"] == raw_run_dir.name == run_dir.name
            and run_dir.is_relative_to(PATHS.data.resolve())
            and result_dir == run_dir / "results"
            and raw_path.is_absolute()
            and path.is_relative_to(result_dir)
            and path.suffix.casefold() == ".csv"
            and path.is_file()
        ):
            return path
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        pass
    raise ValueError("The result CSV is unavailable in the matching run's results directory.")


@dataclass
class CorrectionHit:
    section: str
    region: str
    sector: str
    year: int
    value: float
    original: float | None
    correction_id: str
    correction_name: str
    source_file: str
    note: str = ""
    unit: str = ""
    original_value: float | None = None
    corrected_value: float | None = None
    result_id: str = ""
    run_id: str = ""
    region_level: str = ""
    sector_level: str = ""
    scenario: str = ""
    archive_result_id: str = ""
    archive_result_name: str = ""
    archive_file: str = ""
    archive_created_at: str = ""


CorrectionIdentity = tuple[str, str, str, str, int]
AxisLevels = tuple[str, str]
ArchiveGrain = tuple[str, str, str, str, int, str, str, str]


def correction_identity(row: dict[str, Any]) -> CorrectionIdentity | None:
    """Matchable metric, unit, axis members and year before level selection."""
    year = _to_year(row.get("year"))
    value = _finite_number(row.get("value"))
    unit = _norm_unit(row.get("unit"))
    metric = _norm_metric(row.get("metric"))
    if year is None or value is None or not metric or not unit:
        return None
    return (metric, unit, region_match_key(row.get("region")), _norm_metric(row.get("sector")), year)


def correction_levels(row: dict[str, Any]) -> AxisLevels:
    return _norm_metric(row.get("region_level")), _norm_metric(row.get("sector_level"))


def levels_match(levels: AxisLevels, requested: AxisLevels) -> bool:
    return all(not wanted or actual == wanted for actual, wanted in zip(levels, requested))


def level_ambiguity(levels: set[AxisLevels]) -> str | None:
    if len({region for region, _ in levels}) > 1:
        return "region_level_ambiguous"
    if len({sector for _, sector in levels}) > 1:
        return "sector_level_ambiguous"
    return None


def _index_corrections() -> dict[CorrectionIdentity, list[tuple[dict, dict]]]:
    index: dict[CorrectionIdentity, list[tuple[dict, dict]]] = {}
    for meta in _read_index("corrections"):
        if not meta.get("enabled", True):
            continue
        payload = load_correction(str(meta.get("id") or "")) or {}
        for row in payload.get("rows", []):
            key = correction_identity(row)
            if key is None:
                continue
            index.setdefault(key, []).append((meta, row))
    return index


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _axis_scope(
    dimensions: dict[str, Any],
    keys: tuple[str, ...],
    normalize: Callable[[Any], str] = _norm_metric,
) -> tuple[str, str, str] | None:
    pairs = [
        (k, str(dimensions[k]).strip())
        for k in keys
        if dimensions.get(k) is not None and str(dimensions[k]).strip()
    ]
    detailed = [(k, value) for k, value in pairs if _norm_metric(value) not in AGGREGATE_LABELS]
    if len({normalize(v) for _, v in detailed}) > 1:
        # The correction schema can name one member per axis. Matching only
        # the first part of a hierarchy would broadcast a coarse correction.
        return None
    if detailed:
        level, shown = detailed[0]
    elif pairs:
        level, shown = pairs[0]
    else:
        level, shown = "", ""
    # The normalizer only supplies the match key; ``shown`` keeps the original spelling.
    return shown, normalize(shown), level


def _source_cell_scope(row: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Return the correction-compatible grain of one source cell, or a reason.

    Applying a correction and previewing it must agree on what counts as the
    same grain.  Both call this read-only predicate, which encodes the existing
    apply rules: no extra detailed dimensions (the correction schema cannot
    describe them), one unambiguous region/sector hierarchy, an explicit and
    unambiguous unit, and a finite original value.
    """
    if row.get("aggregation") not in (None, "source_cell") or "original_value" in row:
        return None, "aggregation"
    dimensions = row.get("dimensions")
    if not isinstance(dimensions, dict):
        # Display group labels alone do not identify geographic scope.
        dimensions = {k: row[k] for k in (*_REGION_KEYS, *_SECTOR_KEYS, "scenario") if k in row}
        if not any(k in dimensions for k in (*_REGION_KEYS, *_SECTOR_KEYS)):
            return None, "no_scope"
    dimensions = {str(k).casefold().strip(): v for k, v in dimensions.items()}
    # The correction schema cannot distinguish extra detailed dimensions.
    if any(v and _norm_metric(v) not in AGGREGATE_LABELS for k, v in dimensions.items()
           if k not in (*_REGION_KEYS, *_SECTOR_KEYS, "scenario")):
        return None, "unsupported_dimension"
    region = _axis_scope(dimensions, _REGION_KEYS, region_match_key)
    if region is None:
        return None, "region_ambiguous"
    sector = _axis_scope(dimensions, _SECTOR_KEYS)
    if sector is None:
        return None, "sector_ambiguous"
    year = _to_year(row.get("year"))
    if year is None:
        return None, "invalid_year"
    section = str(row.get("section") or "")
    unit = _norm_unit(row.get("unit") or row.get("Units") or row.get("units") or "")
    scope = {
        "metric": _norm_metric(section),
        "section": section,
        "unit": unit,
        "region": region[0],
        "region_norm": region[1],
        "region_level": region[2],
        "sector": sector[0],
        "sector_norm": sector[1],
        "sector_level": sector[2],
        "year": year,
        "original": _finite_number(row.get("value")),
        "scenario": str(dimensions.get("scenario") or "").strip(),
    }
    if row.get("__unit_conflict"):
        # Keep the grain so the preview can attribute the conflict to this cell.
        return scope, "ambiguous_unit"
    if not unit:
        return scope, "missing_unit"
    if scope["original"] is None:
        return scope, "missing_data"
    return scope, None


# --------------------------------------------------------------------------- archived query identity
# Several archived queries can contain the very same grain.  The archive name,
# the archive id, the unit or a coincidentally equal number are not evidence
# that two archives came from the same query.  Identity comes from the stored
# query-set id, else from the canonical bytes of the ``selected_queries.xml``
# written next to the result CSV.  Without either, the archive stays unique so
# two unrelated queries are never silently merged.
_QUERY_DIGEST_CACHE: dict[tuple[str, int, int], str] = {}
_QUERY_DIGEST_LOCK = threading.Lock()
_QUERY_DIGEST_LIMIT = 64
_ARCHIVE_SQLITE_ERRORS = (sqlite3.Error, OSError, ValueError, TypeError)


def _query_definition_digest(path: Path) -> str:
    """A canonical digest of one archived ``selected_queries.xml`` file."""
    try:
        stat = path.stat()
    except OSError:
        return ""
    key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    with _QUERY_DIGEST_LOCK:
        cached = _QUERY_DIGEST_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        from lxml import etree

        root = etree.parse(
            str(path), etree.XMLParser(resolve_entities=False, no_network=True),
        ).getroot()
        data = etree.tostring(root, method="c14n")
    except Exception:
        try:
            data = path.read_bytes()
        except OSError:
            return ""
    digest = hashlib.sha256(data).hexdigest()
    with _QUERY_DIGEST_LOCK:
        _QUERY_DIGEST_CACHE[key] = digest
        while len(_QUERY_DIGEST_CACHE) > _QUERY_DIGEST_LIMIT:
            _QUERY_DIGEST_CACHE.pop(next(iter(_QUERY_DIGEST_CACHE)))
    return digest


def archive_query_identity(row: dict[str, Any], path: Path | None) -> str:
    """The stable identity of the query that produced one archived CSV."""
    query_set_id = str(row.get("query_set_id") or "").strip()
    if query_set_id:
        return f"query_set:{query_set_id}"
    if path is not None:
        digest = _query_definition_digest(path.parent / "selected_queries.xml")
        if digest:
            return f"query:{digest}"
    # Unknown identity is kept unique: never merge two archives by result id.
    return f"archive:{row.get('id') or ''}"


def _archive_timestamp(row: dict[str, Any], path: Path | None) -> float:
    raw = row.get("created_at")
    if raw:
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    if path is not None:
        try:
            return path.stat().st_mtime
        except OSError:
            pass
    return 0.0


def _archive_order(cell: dict[str, Any]) -> tuple[float, str]:
    """Newest archive wins; the result id is only a deterministic tie-breaker."""
    try:
        stamp = float(cell.get("_archive_time") or 0.0)
    except (TypeError, ValueError, OverflowError):
        stamp = 0.0
    return (stamp, str(cell.get("result_id") or ""))


def _archive_grain_key(
    cell: dict[str, Any],
) -> ArchiveGrain | None:
    scope, reason = _source_cell_scope(cell)
    if scope is None or reason is not None:
        return None
    return _scope_identity(scope), _norm_metric(scope["scenario"]), correction_levels(scope)


def _scope_identity(scope: dict[str, Any]) -> CorrectionIdentity:
    return scope["metric"], scope["unit"], scope["region_norm"], scope["sector_norm"], scope["year"]


def select_archive_cells(
    cells: list[dict[str, Any]],
) -> tuple[dict[ArchiveGrain, dict[str, Any]], dict[ArchiveGrain, str]]:
    """Collapse archived cells for one run to one authoritative cell per grain.

    * Cells from the same query are folded to the newest archive first.
    * Distinct queries with exactly equal values count as one place.
    * Distinct queries with different values are ambiguous (``multiple_results``).
    * Duplicate rows at one grain inside a single archive cannot be resolved.
    """
    grouped: dict[ArchiveGrain, list[dict[str, Any]]] = defaultdict(list)
    for cell in cells:
        key = _archive_grain_key(cell)
        if key is not None:
            grouped[key].append(cell)

    resolved: dict[ArchiveGrain, dict[str, Any]] = {}
    ambiguous: dict[ArchiveGrain, str] = {}
    for key, entries in grouped.items():
        by_query: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for entry in entries:
            by_query[str(entry.get("_archive_query_id") or "")].append(entry)
        winners: list[dict[str, Any]] = []
        duplicate_in_archive = False
        for items in by_query.values():
            ids = [str(item.get("result_id") or "") for item in items]
            if len(set(ids)) < len(ids):
                duplicate_in_archive = True
            winners.append(max(items, key=_archive_order))
        if duplicate_in_archive:
            ambiguous[key] = "ambiguous_match"
            continue
        if len(winners) == 1:
            resolved[key] = winners[0]
            continue
        values = [_finite_number(item.get("value")) for item in winners]
        if len(set(values)) == 1:
            resolved[key] = max(winners, key=_archive_order)
        else:
            ambiguous[key] = "multiple_results"
    return resolved, ambiguous


def result_rows_for_run(run_id: str) -> list[dict[str, Any]] | None:
    """Rows for one run, or ``None`` when the result library is missing/unreadable."""
    from ..db import db_path, list_rows

    if not db_path().is_file():
        return None
    try:
        return list_rows(
            "SELECT * FROM results WHERE run_id = ? ORDER BY created_at, id",
            (str(run_id or ""),),
        )
    except _ARCHIVE_SQLITE_ERRORS:
        return None


def load_run_archive_cells(
    run: dict[str, Any], rows: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Read every registered result CSV for one run, read-only, with metadata.

    This is the single archive reader shared by the preview and the live agent
    correction path, so both see the same query identities and timestamps.
    """
    from . import queries

    def parse(path: Path) -> list[dict[str, Any]]:
        # Reuse the preview module's bounded path+mtime+size cache so the read
        # path and the live correction path never parse the same CSV twice.
        from .agent_previews import _parse_result

        return _parse_result(path)

    run_id = str(run.get("run_id") or "")
    if rows is None:
        rows = result_rows_for_run(run_id)
        if rows is None:
            return [], [], 0

    run_dir: Path | None = None
    try:
        run_dir = Path(run["run_dir"]).resolve()
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        run_dir = None

    cells: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    usable = 0
    for row in rows:
        result_id = str(row.get("id") or "")
        try:
            path = result_file(row, run)
            records = parse(path)
            prepared = [
                {
                    **cell,
                    "result_id": result_id,
                    "run_id": run_id,
                    "name": str(row.get("name") or result_id),
                    "_archive_query_id": archive_query_identity(row, path),
                    "_archive_time": _archive_timestamp(row, path),
                    "_archive_file": (
                        path.relative_to(run_dir).as_posix()
                        if run_dir is not None else path.name
                    ),
                    "archive_created_at": str(row.get("created_at") or ""),
                }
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
    return cells, issues, usable


def resolve_archive_cells(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Public wrapper: fold duplicate archived queries for one run."""
    return _resolve_archive_values(rows)


def _resolve_archive_values(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replace result cells with the authoritative archive cell for their grain."""
    run_ids = {
        str(row.get("run_id") or "")
        for row in rows
        if str(row.get("run_id") or "")
    }
    if not run_ids:
        return rows

    from . import gcam_run

    selections: dict[str, tuple[
        dict[ArchiveGrain, dict[str, Any]], dict[ArchiveGrain, str], dict[CorrectionIdentity, set[AxisLevels]],
    ]] = {}
    for run_id in run_ids:
        try:
            run = gcam_run.find_run(run_id)
        except (FileNotFoundError, ValueError, OSError):
            continue
        cells, _issues, usable = load_run_archive_cells(run)
        if usable:
            resolved, ambiguous = select_archive_cells(cells)
            levels_by_identity: dict[CorrectionIdentity, set[AxisLevels]] = defaultdict(set)
            for grains in (resolved, ambiguous):
                for identity, _, levels in grains:
                    levels_by_identity[identity].add(levels)
            selections[run_id] = resolved, ambiguous, levels_by_identity
    if not selections:
        return rows

    prepared: list[dict[str, Any]] = []
    for row in rows:
        selection = selections.get(str(row.get("run_id") or ""))
        if selection is None:
            prepared.append(row)
            continue
        resolved, ambiguous, levels_by_identity = selection
        key = _archive_grain_key(row)
        if key is None:
            prepared.append(row)
            continue
        # Filters may already have selected just one level. Keep the other
        # viable levels in this run visible when deciding if a correction fits.
        identity, _, _ = key
        row = {**row, "_archive_levels": tuple(sorted(levels_by_identity.get(identity, ())))}
        reason = ambiguous.get(key)
        if reason is not None:
            prepared.append({**row, "__archive_skip": True, "__archive_reason": reason})
            continue
        entry = resolved.get(key)
        if entry is None:
            prepared.append(row)
            continue
        prepared.append({
            **row,
            "value": entry.get("value"),
            "_archive_result_id": entry.get("result_id"),
            "_archive_result_name": entry.get("name"),
            "_archive_file": entry.get("_archive_file"),
            "archive_created_at": entry.get("archive_created_at"),
        })
    return prepared


def apply_corrections_long(
    rows: list[dict[str, Any]], *, resolve_archives: bool = True,
) -> tuple[list[dict[str, Any]], list[CorrectionHit]]:
    """Correct source cells with exact section, unit, geography, sector and year."""
    candidates = _index_corrections()
    if not candidates:
        return rows, []
    if resolve_archives:
        rows = _resolve_archive_values(rows)
    levels_by_target: dict[tuple[str, CorrectionIdentity], set[AxisLevels]] = defaultdict(set)
    eligible: list[tuple[int, dict[str, Any], tuple[str, CorrectionIdentity]]] = []
    for i, row in enumerate(rows):
        scope, reason = _source_cell_scope(row)
        if scope is None or reason is not None:
            continue
        identity = _scope_identity(scope)
        if identity not in candidates:
            continue
        target = (str(row.get("run_id") or ""), identity)
        levels_by_target[target].add(correction_levels(scope))
        levels_by_target[target].update(row.get("_archive_levels", ()))
        eligible.append((i, scope, target))

    hits: list[CorrectionHit] = []
    patched = list(rows)
    for i, scope, target in eligible:
        row = rows[i]
        levels = correction_levels(scope)
        matches = []
        for meta, correction in candidates[target[1]]:
            requested = correction_levels(correction)
            if not levels_match(levels, requested):
                continue
            matching_levels = {level for level in levels_by_target[target] if levels_match(level, requested)}
            reason = level_ambiguity(matching_levels)
            if reason is not None:
                axis = "region" if reason == "region_level_ambiguous" else "sector"
                raise MetricAggregationError(
                    reason, f"Specify {axis}_level for {scope['section']} ({scope[axis]}, {scope['year']}, {scope['unit']}).",
                )
            matches.append((meta, correction))
        if not matches or row.get("__archive_skip"):
            continue
        if len(matches) > 1:
            raise MetricAggregationError(
                "ambiguous_correction",
                f"Multiple enabled corrections match {scope['section']} "
                f"({scope['region'] or 'all'}, {scope['sector'] or 'all'}, {scope['year']}, {scope['unit']}).",
            )
        meta, correction = matches[0]
        value = float(correction["value"])
        patched[i] = {**row, "value": value, "original_value": scope["original"]}
        hits.append(CorrectionHit(
            section=scope["section"],
            region=scope["region"],
            region_level=scope["region_level"],
            sector=scope["sector"],
            sector_level=scope["sector_level"],
            scenario=scope["scenario"],
            year=scope["year"],
            value=value,
            corrected_value=value,
            original=scope["original"],
            original_value=scope["original"],
            unit=scope["unit"],
            correction_id=str(meta.get("id") or ""),
            correction_name=str(meta.get("name") or ""),
            source_file=str(meta.get("source_file") or ""),
            note=str(correction.get("note") or ""),
            result_id=str(row.get("result_id") or ""),
            run_id=str(row.get("run_id") or ""),
            archive_result_id=str(row.get("_archive_result_id") or row.get("result_id") or ""),
            archive_result_name=str(row.get("_archive_result_name") or row.get("name") or ""),
            archive_file=str(row.get("_archive_file") or ""),
            archive_created_at=str(row.get("archive_created_at") or ""),
        ))
    return patched, hits


def apply_corrections(
    rows: list[dict[str, Any]],
    *,
    section_key: str = "__section",
    region_keys: tuple[str, ...] = ("region", "province"),
    sector_keys: tuple[str, ...] = ("sector", "subsector", "fuel"),
    year_keys: tuple[str, ...] = (),
    run_id: str = "",
    result_id: str = "",
    name: str = "",
) -> tuple[list[dict[str, Any]], list[CorrectionHit]]:
    """Overlay the same source-cell corrections on a preview without editing CSVs."""
    from .queries import result_cells

    cells = []
    for index, row in enumerate(rows):
        for cell in result_cells([{**row, "__section": row.get(section_key, "")}], year_keys=year_keys):
            for canonical, aliases in (("region", region_keys), ("sector", sector_keys)):
                for alias in aliases:
                    alias_key = str(alias).casefold().strip()
                    if alias_key not in (*_REGION_KEYS, *_SECTOR_KEYS) and alias_key in cell["dimensions"]:
                        val = cell["dimensions"].pop(alias_key)
                        if canonical not in cell["dimensions"] or not str(cell["dimensions"][canonical]).strip():
                            cell["dimensions"][canonical] = val
                        elif str(val).strip() and _norm_metric(val) != _norm_metric(cell["dimensions"][canonical]):
                            # Preserve both values on a synthetic axis key so _axis_scope rejects ambiguity.
                            cell["dimensions"][alias_key] = val
            cells.append({
                **cell, "row_index": index,
                "run_id": run_id, "result_id": result_id, "name": name,
            })
    corrected, hits = apply_corrections_long(cells)
    if not hits:
        return rows, hits
    patched = [dict(row) for row in rows]
    for cell in corrected:
        if "original_value" in cell:
            patched[cell["row_index"]][cell["value_key"]] = cell["value"]
    return patched, hits


def list_templates() -> list[dict[str, Any]]:
    return _read_index("templates")


def load_template(tpl_id: str) -> dict[str, Any] | None:
    for item in _read_index("templates"):
        if item.get("id") == tpl_id:
            path = templates_dir() / "parsed" / f"{tpl_id}.json"
            if path.is_file():
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    return None
                return payload if isinstance(payload, dict) else None
    return None


def _parse_template_docx(raw: bytes) -> dict[str, Any]:
    from docx import Document

    document = Document(io.BytesIO(raw))
    sections: list[str] = []
    style_notes: list[str] = []
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        if not text:
            continue
        style = (paragraph.style.name or "") if paragraph.style is not None else ""
        if style.lower().startswith("heading") or style.startswith("标题"):
            sections.append(text)
        elif len(text) <= 120:
            style_notes.append(text)
    table_schema: dict[str, Any] = {}
    if document.tables:
        header = [cell.text.strip() for cell in document.tables[0].rows[0].cells]
        samples = []
        for row in document.tables[0].rows[1:4]:
            samples.append([cell.text.strip() for cell in row.cells])
        table_schema = {"columns": header, "sample_rows": samples}
    excerpt = "\n".join(p.text.strip() for p in document.paragraphs if p.text.strip())
    return {
        "sections": sections[:60],
        "style_notes": "\n".join(style_notes[:40])[:2000],
        "table_schema": table_schema,
        "text_excerpt": excerpt[:MAX_EXCERPT_CHARS],
        "modes": ["reference"],
    }


def _parse_template_excel(raw: bytes) -> dict[str, Any]:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
    sections: list[str] = []
    table_schema: dict[str, Any] = {}
    samples: list[list[Any]] = []
    for name in workbook.sheetnames:
        sheet = workbook[name]
        sections.append(name)
        table: list[list[Any]] = []
        for row in sheet.iter_rows(values_only=True):
            table.append(list(row))
            if len(table) > 40:
                break
        table = [r for r in table if any(c is not None and str(c).strip() for c in r)]
        if not table:
            continue
        header = [str(c) for c in table[0] if c is not None]
        if not table_schema.get("columns"):
            table_schema = {"columns": header, "sample_rows": [list(r) for r in table[1:4]]}
        samples = table[1:4]
    workbook.close()
    return {
        "sections": sections[:60],
        "style_notes": "",
        "table_schema": table_schema,
        "text_excerpt": "",
        # An Excel workbook can be used as a fill-in shell as well as a reference.
        "modes": ["reference", "fill"],
    }


def parse_template_file(name: str, raw: bytes) -> dict[str, Any]:
    suffix = Path(name).suffix.lower()
    if suffix == ".docx":
        payload = _parse_template_docx(raw)
    elif suffix in {".xlsx", ".xlsm", ".xls"}:
        payload = _parse_template_excel(raw)
    elif suffix in {".txt", ".md"}:
        text = raw.decode("utf-8-sig", errors="replace")
        payload = {
            "sections": [line.strip() for line in text.splitlines() if line.strip().startswith("#")][:60],
            "style_notes": "",
            "table_schema": {},
            "text_excerpt": text[:MAX_EXCERPT_CHARS],
            "modes": ["reference"],
        }
    elif suffix == ".pdf":
        text = _parse_pdf_text(raw)
        payload = {
            "sections": [],
            "style_notes": "",
            "table_schema": {},
            "text_excerpt": text[:MAX_EXCERPT_CHARS],
            "modes": ["reference"],
        }
    else:
        raise ValueError(f"暂不支持的文件格式：{suffix or name}")
    payload.setdefault("modes", ["reference"])
    if not payload.get("text_excerpt") and not payload.get("table_schema") and not payload.get("sections"):
        raise ValueError("未能从模板文件中提取到结构信息。")
    return payload


def add_template(
    name: str,
    filename: str,
    raw: bytes,
    *,
    tpl_id: str | None = None,
    legacy_source: str = "",
    index: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    _ensure_dirs()
    digest = hashlib.sha256(raw).hexdigest()[:16]
    template_id = tpl_id or f"tpl_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{digest[:6]}"
    parsed = parse_template_file(filename, raw)
    payload = {
        "id": template_id,
        "name": name.strip() or Path(filename).stem,
        "source_file": filename,
        "uploaded_at": _now(),
        **parsed,
    }
    _write_json(templates_dir() / "parsed" / f"{template_id}.json", payload)
    original = templates_dir() / "originals" / f"{template_id}_{Path(filename).name}"
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_bytes(raw)
    current = _read_index("templates") if index is None else index
    if any(item.get("id") == template_id for item in current):
        return payload
    entry: dict[str, Any] = {
        "id": template_id,
        "name": payload["name"],
        "source_file": filename,
        "uploaded_at": payload["uploaded_at"],
        "modes": payload.get("modes", ["reference"]),
        "sections": payload.get("sections", [])[:12],
        "columns": (payload.get("table_schema") or {}).get("columns", [])[:20],
        "original": original.name,
    }
    if legacy_source:
        entry["legacy_source"] = legacy_source
    current.append(entry)
    _write_index("templates", current)
    return payload


# --------------------------------------------------------------------------- legacy template migration
LEGACY_TEMPLATE_ID = "tpl_legacy_chat_template"
LEGACY_TEMPLATE_NAME = "回答范例（旧）"
LEGACY_TEMPLATE_SOURCE = "chat/template.txt"
_LEGACY_TEMPLATE_LOCK = threading.Lock()


def _legacy_migration_marker() -> Path:
    return agent_root() / "migrations" / "legacy_chat_template.json"


_MARKER_RESERVED = "reserved"
_MARKER_COMPLETED = "completed"


def _legacy_marker_payload(template_id: str, state: str) -> dict[str, Any]:
    return {
        "source": LEGACY_TEMPLATE_SOURCE,
        "template_id": template_id,
        "state": state,
        "imported_at": _now(),
    }


def _legacy_marker_state(marker: Path) -> str | None:
    """Return ``completed`` only when the marker proves a committed import."""
    if not marker.is_file():
        return None
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return _MARKER_RESERVED
    if isinstance(payload, dict) and payload.get("state") == _MARKER_COMPLETED:
        return _MARKER_COMPLETED
    # Markers written before the two-phase state existed were reserved before
    # the index commit, so they cannot prove success on their own.
    return _MARKER_RESERVED


def _index_legacy_template_id(index: list[dict[str, Any]]) -> str:
    for item in index:
        if item.get("legacy_source") == LEGACY_TEMPLATE_SOURCE:
            return str(item.get("id") or "")
        if item.get("id") == LEGACY_TEMPLATE_ID:
            return LEGACY_TEMPLATE_ID
    return ""


def import_legacy_chat_template() -> str | None:
    """Import ``chat/template.txt`` into the template library exactly once.

    The legacy file is kept in place and is never rewritten here.  The marker
    has two states: ``reserved`` is written before the index commit and never
    stands in for success, ``completed`` is written only after the commit.  A
    crash between the two is healed from the deterministic template id, while
    a user deleting the imported template later is respected.  An unreadable
    or structurally invalid index is never treated as an empty library: the
    migration is skipped and the existing bytes are left untouched.  Failures
    are logged without file content or paths so startup is never blocked.
    """
    try:
        with _LEGACY_TEMPLATE_LOCK:
            marker = _legacy_migration_marker()
            if _legacy_marker_state(marker) == _MARKER_COMPLETED:
                return None
            path = chat_template_file()
            if not path.is_file():
                return None
            raw = path.read_bytes()
            if not raw.strip():
                return None

            index = _read_index_strict("templates")
            if index is None:
                LOG.warning(
                    "Legacy chat template migration skipped: template index is unreadable or malformed"
                )
                return None

            existing_id = _index_legacy_template_id(index)
            if existing_id:
                _write_json(marker, _legacy_marker_payload(existing_id, _MARKER_COMPLETED))
                return existing_id

            # Reserve, commit the index, then mark complete.  If the import
            # itself fails the reservation is removed so a later startup can
            # retry; if the process dies after the commit, the next startup
            # finds the deterministic id and heals the marker without a
            # duplicate.
            _write_json(marker, _legacy_marker_payload(LEGACY_TEMPLATE_ID, _MARKER_RESERVED))
            try:
                payload = add_template(
                    LEGACY_TEMPLATE_NAME,
                    path.name,
                    raw,
                    tpl_id=LEGACY_TEMPLATE_ID,
                    legacy_source=LEGACY_TEMPLATE_SOURCE,
                    index=index,
                )
            except Exception:
                marker.unlink(missing_ok=True)
                raise
            template_id = str(payload.get("id") or LEGACY_TEMPLATE_ID)
            _write_json(marker, _legacy_marker_payload(template_id, _MARKER_COMPLETED))
            return template_id
    except Exception as exc:  # noqa: BLE001 - startup must never be blocked
        LOG.warning("Legacy chat template migration failed (%s)", type(exc).__name__)
        return None


def delete_template(tpl_id: str) -> None:
    index = [item for item in _read_index("templates") if item.get("id") != tpl_id]
    _write_index("templates", index)
    (templates_dir() / "parsed" / f"{tpl_id}.json").unlink(missing_ok=True)
    originals = templates_dir() / "originals"
    if originals.is_dir():
        for path in originals.glob(f"{tpl_id}_*"):
            path.unlink(missing_ok=True)


def template_original(tpl_id: str) -> Path | None:
    for item in _read_index("templates"):
        if item.get("id") == tpl_id:
            path = templates_dir() / "originals" / str(item.get("original") or "")
            return path if path.is_file() else None
    return None


# --------------------------------------------------------------------------- prompt material
def corrections_summary() -> str:
    """A compact description of the enabled correction sets for the prompt."""
    sets = active_corrections()
    if not sets:
        return ""
    lines = ["当前启用的真实数据校正集："]
    for payload in sets[:10]:
        rows = payload.get("rows", [])
        years = sorted({int(r["year"]) for r in rows if r.get("year")})
        regions = sorted({str(r.get("region") or "") for r in rows if r.get("region")})
        lines.append(
            f"- {payload.get('name')}（来源文件：{payload.get('source_file')}，条目 {len(rows)}，"
            f"覆盖年份 {years[0]}-{years[-1] if years else '-'}，地区 {('、'.join(regions[:6]) or '不限')}）"
        )
    return "\n".join(lines)


def templates_summary() -> str:
    """Describe the available output templates for the prompt."""
    templates = list_templates()
    if not templates:
        return ""
    lines = ["可用的参考输出模板："]
    for item in templates[:10]:
        modes = item.get("modes") or ["reference"]
        mode_text = "、".join("填充式（保留原表头写入数据）" if m == "fill" else "参考式（模仿结构与风格）" for m in modes)
        columns = item.get("columns") or []
        lines.append(
            f"- {item.get('name')}（来源文件：{item.get('source_file')}，可用方式：{mode_text}"
            + (f"，表格列：{'、'.join(str(c) for c in columns[:8])}" if columns else "")
            + "）"
        )
    return "\n".join(lines)
