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
import re
import shutil
import unicodedata
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import PATHS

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

# Metric keyword hints help the agent match a model section title to a
# correction row whose header the user filled in loosely.
METRIC_KEYWORDS: tuple[str, ...] = (
    "emissions", "co2", "energy", "carbon", "electricity", "power", "population",
    "gdp", "消费", "排放", "能源", "碳", "电力", "电量", "人口", "gdp", "能耗",
)


def _norm_key(text: Any) -> str:
    """Normalise a header cell for alias matching."""
    raw = unicodedata.normalize("NFKC", str(text or "")).strip().lower()
    return re.sub(r"[\s_\-（）()\[\]【】/、,.:：;；]+", "", raw)


def _norm_metric(text: Any) -> str:
    """Normalise a metric / section title for fuzzy comparison."""
    raw = unicodedata.normalize("NFKC", str(text or "")).strip().lower()
    raw = re.sub(r"[^\w一-鿿%.\-]+", "", raw)
    return raw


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


def _rows_from_table(header: list[str], body: list[list[Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """Turn a wide sheet into normalised long-form correction rows."""
    columns = [str(c or "").strip() for c in header]
    mapping = _detect_columns(columns)
    notes: list[str] = []
    missing = [f for f in ("metric", "year", "value") if f not in mapping]
    if missing:
        notes.append("缺少必需列：" + "、".join(missing))

    rows: list[dict[str, Any]] = []
    # A sheet may also be wide with one column per year instead of a "year" column.
    year_cols = [c for c in columns if YEAR_RE.fullmatch(c.strip())]
    wide = "year" not in mapping and bool(year_cols)
    if wide:
        notes.append("按年份列（宽表）解析")

    for raw in body:
        record = {c: raw[i] if i < len(raw) else None for i, c in enumerate(columns) if c}
        if not any(str(v).strip() for v in record.values() if v is not None):
            continue
        metric = record.get(mapping["metric"]) if "metric" in mapping else None
        if wide:
            metric = metric or mapping.get("region") or columns[0]
        metric_text = str(metric or "").strip()
        if not metric_text:
            continue
        region = str(record.get(mapping["region"], "") or "").strip() if "region" in mapping else ""
        sector = str(record.get(mapping["sector"], "") or "").strip() if "sector" in mapping else ""
        unit = str(record.get(mapping["unit"], "") or "").strip() if "unit" in mapping else ""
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
                    "year": year, "value": value, "unit": unit, "note": note,
                })
            continue

        year = _to_year(record.get(mapping["year"])) if "year" in mapping else None
        value = _to_float(value_raw)
        if year is None or value is None:
            continue
        rows.append({
            "metric": metric_text, "region": region, "sector": sector,
            "year": year, "value": value, "unit": unit, "note": note,
        })
        if len(rows) >= MAX_ROWS:
            notes.append(f"条目超过 {MAX_ROWS} 条，已截断")
            break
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
    """Fuzzy metric comparison between a model section title and a correction row."""
    a, b = _norm_metric(section), _norm_metric(metric)
    if not a or not b:
        return False
    if a == b:
        return True
    # Containment only counts when the shorter side is substantial enough to be
    # specific (avoids "排放" matching every emission-related title).
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 4 and shorter in longer:
        return True
    a_kw = {k for k in METRIC_KEYWORDS if k in a}
    b_kw = {k for k in METRIC_KEYWORDS if k in b}
    if a_kw and b_kw and a_kw & b_kw:
        # Both sides share a domain keyword: accept only when one is fully
        # contained in the other, or they are equally specific.
        if len(a) == len(b):
            return True
        shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
        return len(shorter) >= 4 and shorter in longer
    return False


AGGREGATE_LABELS = {"", "total", "all", "national", "aggregate", "sum", "合计", "总计", "全国", "汇总", "总"}


def _region_matches(section_region: str, correction_region: str) -> bool:
    a, b = _norm_metric(section_region), _norm_metric(correction_region)
    if not a or not b or a in AGGREGATE_LABELS or b in AGGREGATE_LABELS:
        return True  # An unset or aggregate dimension on either side is not a conflict.
    return a == b or b in a or a in b


def _sector_matches(section_sector: str, correction_sector: str) -> bool:
    a, b = _norm_metric(section_sector), _norm_metric(correction_sector)
    if not a or not b or a in AGGREGATE_LABELS or b in AGGREGATE_LABELS:
        return True
    return a == b or b in a or a in b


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


def _index_corrections(sets: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Pair each enabled correction set's metadata with its parsed payload."""
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for meta in _read_index("corrections"):
        if not meta.get("enabled", True):
            continue
        payload = load_correction(str(meta.get("id") or ""))
        if payload and payload.get("rows"):
            pairs.append((meta, payload))
    return pairs


def _pick_correction(
    candidates: list[tuple[dict[str, Any], dict[str, Any]]],
    section: str,
    region: str,
    sector: str,
    year: int,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Find the best matching correction row for one model cell."""
    best: tuple[tuple[int, dict[str, Any], dict[str, Any]]] | None = None
    for meta, payload in candidates:
        for row in payload.get("rows", []):
            if int(row.get("year") or 0) != year:
                continue
            if not _metric_matches(section, str(row.get("metric") or "")):
                continue
            if not _region_matches(region, str(row.get("region") or "")):
                continue
            if not _sector_matches(sector, str(row.get("sector") or "")):
                continue
            # Prefer the most specific match (values that pin down every dimension).
            score = 0
            if str(row.get("region") or "").strip():
                score += 2
            if str(row.get("sector") or "").strip():
                score += 1
            if best is None or score > best[0]:
                best = (score, meta, row)
    if best is None:
        return None
    return best[1], best[2]


def apply_corrections(
    rows: list[dict[str, Any]],
    *,
    section_key: str = "__section",
    region_keys: tuple[str, ...] = ("region", "province"),
    sector_keys: tuple[str, ...] = ("sector", "subsector", "fuel"),
    year_keys: tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]], list[CorrectionHit]]:
    """Overlay trusted values onto model rows in memory.

    Returns the patched rows plus the list of applied corrections. The input
    rows are not mutated in a way that touches any file on disk - the caller
    only ever passes freshly parsed data.
    """
    candidates = _index_corrections(active_corrections())
    if not candidates:
        return rows, []
    hits: list[CorrectionHit] = []
    patched: list[dict[str, Any]] = []
    for row in rows:
        new_row = dict(row)
        section = str(row.get(section_key) or "")
        region = ""
        for key in region_keys:
            if str(row.get(key) or "").strip():
                region = str(row[key]).strip()
                break
        sector = ""
        for key in sector_keys:
            if str(row.get(key) or "").strip():
                sector = str(row[key]).strip()
                break
        for year_key in year_keys:
            # In a wide result table the year is the column name itself, so
            # read it from the key first and only fall back to the cell value.
            year = _to_year(year_key)
            if year is None:
                year = _to_year(row.get(year_key))
            if year is None:
                continue
            found = _pick_correction(candidates, section, region, sector, year)
            if found is None:
                continue
            meta, crow = found
            original = _to_float(row.get(year_key))
            value = float(crow["value"])
            new_row[year_key] = value
            hits.append(CorrectionHit(
                section=section, region=region, sector=sector, year=year,
                value=value, original=original,
                correction_id=str(meta.get("id") or ""),
                correction_name=str(meta.get("name") or ""),
                source_file=str(meta.get("source_file") or ""),
                note=str(crow.get("note") or ""),
            ))
        patched.append(new_row)
    return patched, hits


def apply_corrections_long(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[CorrectionHit]]:
    """Overlay corrections onto the long-format comparison rows.

    Long rows look like ``{name, section, group, year, value}``; ``group``
    carries either the region or the sector depending on the grouping mode.
    """
    candidates = _index_corrections(active_corrections())
    if not candidates:
        return rows, []
    hits: list[CorrectionHit] = []
    patched: list[dict[str, Any]] = []
    for row in rows:
        new_row = dict(row)
        section = str(row.get("section") or "")
        group = str(row.get("group") or "")
        year = _to_year(row.get("year"))
        if year is not None:
            # A comparison group is either a region or a sector; try both.
            found = _pick_correction(candidates, section, group, "", year)
            if found is None:
                found = _pick_correction(candidates, section, "", group, year)
            if found is not None:
                meta, crow = found
                original = _to_float(row.get("value"))
                value = float(crow["value"])
                new_row["value"] = value
                hits.append(CorrectionHit(
                    section=section, region=group, sector="", year=year,
                    value=value, original=original,
                    correction_id=str(meta.get("id") or ""),
                    correction_name=str(meta.get("name") or ""),
                    source_file=str(meta.get("source_file") or ""),
                    note=str(crow.get("note") or ""),
                ))
        patched.append(new_row)
    return patched, hits


# --------------------------------------------------------------------------- templates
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
        raise ValueError("未能从模版文件中提取到结构信息。")
    return payload


def add_template(name: str, filename: str, raw: bytes) -> dict[str, Any]:
    _ensure_dirs()
    digest = hashlib.sha256(raw).hexdigest()[:16]
    tpl_id = f"tpl_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{digest[:6]}"
    parsed = parse_template_file(filename, raw)
    payload = {
        "id": tpl_id,
        "name": name.strip() or Path(filename).stem,
        "source_file": filename,
        "uploaded_at": _now(),
        **parsed,
    }
    _write_json(templates_dir() / "parsed" / f"{tpl_id}.json", payload)
    original = templates_dir() / "originals" / f"{tpl_id}_{Path(filename).name}"
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_bytes(raw)
    index = _read_index("templates")
    index.append({
        "id": tpl_id,
        "name": payload["name"],
        "source_file": filename,
        "uploaded_at": payload["uploaded_at"],
        "modes": payload.get("modes", ["reference"]),
        "sections": payload.get("sections", [])[:12],
        "columns": (payload.get("table_schema") or {}).get("columns", [])[:20],
        "original": original.name,
    })
    _write_index("templates", index)
    return payload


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
    lines = ["可用的参考输出模版："]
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
