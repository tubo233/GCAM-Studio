"""Export an AI agent answer to Excel, Word or CSV.

Every value written here comes from the answer and its artifacts, which the
agent produced from the corrected data - so the exported file carries the
corrected values, never the raw model output.
"""
from __future__ import annotations

import csv
import io
import re
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from . import agent_assets

EXPORT_FORMATS = ("xlsx", "docx", "csv", "zip")
YEAR_RE = re.compile(r"(19|20|21)\d{2}")


def _safe_name(text: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(text or "")).strip(" ._")
    return cleaned[:80] or "AI智能体输出"


def _tables(artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [a for a in artifacts if isinstance(a, dict) and a.get("type") == "table"]


def _sheet_title(text: str, fallback: str) -> str:
    title = str(text or "").strip() or fallback
    # Excel forbids these characters in a sheet name and limits it to 31 chars.
    title = re.sub(r"[\\/*?:\[\]]", "-", title)[:31]
    return title or fallback


def export_xlsx(answer: str, artifacts: list[dict[str, Any]]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "报告正文"
    header_font = Font(bold=True)
    fill = PatternFill("solid", fgColor="E8F1FB")

    lines = [line for line in str(answer or "").splitlines()]
    sheet.cell(row=1, column=1, value="AI 智能体分析报告").font = Font(bold=True, size=14)
    row = 3
    for line in lines:
        text = line.rstrip()
        if not text:
            row += 1
            continue
        if text.startswith("#"):
            cell = sheet.cell(row=row, column=1, value=text.lstrip("#").strip())
            cell.font = Font(bold=True, size=12)
        else:
            sheet.cell(row=row, column=1, value=text).alignment = Alignment(wrap_text=True, vertical="top")
        row += 1
    sheet.column_dimensions["A"].width = 100

    for index, table in enumerate(_tables(artifacts), start=1):
        columns = [str(c) for c in (table.get("columns") or [])]
        rows = table.get("rows") or []
        name = _sheet_title(str(table.get("title") or ""), f"数据{index}")
        target = workbook.create_sheet(name)
        for col_index, column in enumerate(columns, start=1):
            cell = target.cell(row=1, column=col_index, value=column)
            cell.font = header_font
            cell.fill = fill
        for row_index, record in enumerate(rows, start=2):
            for col_index, column in enumerate(columns, start=1):
                value = record.get(column, "") if isinstance(record, dict) else ""
                if isinstance(value, (dict, list)):
                    value = str(value)
                target.cell(row=row_index, column=col_index, value=value)
        widths = {}
        for col_index, column in enumerate(columns, start=1):
            longest = len(column)
            for record in rows[:200]:
                if isinstance(record, dict):
                    longest = max(longest, len(str(record.get(column, ""))))
            letter = target.cell(row=1, column=col_index).column_letter
            target.column_dimensions[letter].width = min(max(12, longest + 2), 40)
        target.freeze_panes = "A2"

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def export_docx(answer: str, artifacts: list[dict[str, Any]], template_id: str = "") -> bytes:
    from docx import Document
    from docx.shared import Pt

    document = Document()
    sections: list[str] = []
    if template_id:
        payload = agent_assets.load_template(template_id)
        if payload:
            sections = [str(s) for s in (payload.get("sections") or [])]

    document.add_heading("AI 智能体分析报告", level=0)
    for line in str(answer or "").splitlines():
        text = line.rstrip()
        if not text:
            continue
        if text.startswith("###"):
            document.add_heading(text.lstrip("#").strip(), level=3)
        elif text.startswith("##"):
            document.add_heading(text.lstrip("#").strip(), level=2)
        elif text.startswith("#"):
            document.add_heading(text.lstrip("#").strip(), level=1)
        elif text.startswith(("- ", "· ", "* ")):
            document.add_paragraph(text[2:].strip(), style="List Bullet")
        else:
            paragraph = document.add_paragraph(text)
            for run in paragraph.runs:
                run.font.size = Pt(10.5)

    for table in _tables(artifacts):
        columns = [str(c) for c in (table.get("columns") or [])]
        rows = table.get("rows") or []
        if not columns:
            continue
        document.add_heading(str(table.get("title") or "数据表"), level=2)
        grid = document.add_table(rows=1, cols=len(columns))
        try:
            grid.style = "Light Grid Accent 1"
        except KeyError:
            pass
        for cell, column in zip(grid.rows[0].cells, columns):
            cell.text = column
        for record in rows[:500]:
            cells = grid.add_row().cells
            for index, column in enumerate(columns):
                value = record.get(column, "") if isinstance(record, dict) else ""
                cells[index].text = str(value)

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def export_csvs(artifacts: list[dict[str, Any]]) -> bytes:
    """Pack every table into a zip of CSV files."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        tables = _tables(artifacts)
        if not tables:
            archive.writestr("empty.csv", "")
        for index, table in enumerate(tables, start=1):
            columns = [str(c) for c in (table.get("columns") or [])]
            name = _safe_name(str(table.get("title") or f"数据{index}")) + ".csv"
            with archive.open(name, "w") as stream:
                text = io.TextIOWrapper(stream, encoding="utf-8-sig", newline="")
                writer = csv.writer(text)
                writer.writerow(columns)
                for record in table.get("rows") or []:
                    writer.writerow([
                        record.get(column, "") if isinstance(record, dict) else ""
                        for column in columns
                    ])
                text.flush()
                text.detach()
    return buffer.getvalue()


def export_answer(
    answer: str,
    artifacts: list[dict[str, Any]],
    fmt: str,
    template_id: str = "",
) -> tuple[bytes, str, str]:
    """Build the export file and return (content, filename, media type)."""
    fmt = (fmt or "").lower().strip()
    if fmt not in EXPORT_FORMATS:
        raise ValueError(f"不支持的导出格式：{fmt}")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    title = _safe_name(str((artifacts[0].get("title") if artifacts else "") or "AI智能体输出"))
    if fmt == "xlsx":
        return export_xlsx(answer, artifacts), f"{title}_{stamp}.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if fmt == "docx":
        return export_docx(answer, artifacts, template_id), f"{title}_{stamp}.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if fmt == "csv":
        return export_csvs(artifacts), f"{title}_{stamp}.zip", "application/zip"
    return export_csvs(artifacts), f"{title}_{stamp}.zip", "application/zip"


def save_export(content: bytes, filename: str) -> Path:
    """Persist an export so the user can find it again on disk."""
    folder = agent_assets.exports_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uuid.uuid4().hex[:8]}_{filename}"
    path.write_bytes(content)
    return path
