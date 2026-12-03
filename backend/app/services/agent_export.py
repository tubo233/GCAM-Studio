"""Render and save exports of a persisted agent report."""
from __future__ import annotations

import csv
import io
import json
import math
import re
import uuid
import zipfile
from pathlib import Path
from typing import Any

from . import agent_assets, agent_reports

EXPORT_FORMATS = ("xlsx", "docx", "csv", "zip")
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_MEDIA_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "zip": "application/zip",
}


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, allow_nan=False)
    return _INVALID_XML.sub("", str(value))


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _csv_cell(value: Any) -> Any:
    if _is_finite_number(value):
        return value
    text = _text(value)
    if text.startswith(("\t", "\r", "\n")) or text.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + text
    return text


def _sheet_title(text: str, fallback: str, used: set[str]) -> str:
    cleaned = re.sub(r"[\\/*?:\[\]]", "-", _text(text)).strip(" '") or fallback
    base = cleaned[:31]
    candidate = base
    suffix_idx = 2
    while candidate.casefold() in used:
        suffix = f"_{suffix_idx}"
        candidate = f"{base[:31 - len(suffix)]}{suffix}"
        suffix_idx += 1
    used.add(candidate.casefold())
    return candidate


def _zip_entry_name(text: str, fallback: str, used: set[str]) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", _text(text)).strip(" .") or fallback
    if cleaned in {".", ".."}:
        cleaned = fallback
    base = cleaned[:80]
    candidate = f"{base}.csv"
    suffix_idx = 2
    while candidate.casefold() in used:
        candidate = f"{base}_{suffix_idx}.csv"
        suffix_idx += 1
    used.add(candidate.casefold())
    return candidate


def _report_lines(report: dict):
    yield "报告编号", report["report_id"]
    yield "报告口径", "校正数据 (corrected)" if report.get("basis") == "corrected" else "原始数据 (raw)"
    yield "要求达标", "是" if report.get("require_target") else "否"
    template = report.get("template")
    if isinstance(template, dict):
        yield "报告模板", template.get("name") or report.get("template_id") or ""
        if report.get("template_id"):
            yield "模板编号", report["template_id"]
        if template.get("sections"):
            yield "模板章节", " / ".join(str(s) for s in template["sections"])
        if template.get("columns"):
            yield "模板列", " / ".join(str(c) for c in template["columns"])
        if template.get("style_notes"):
            yield "模板样式要求", template["style_notes"]
    yield from (("正文", line) for line in str(report.get("answer") or "").splitlines())


def _tables(report: dict):
    for table in report.get("artifacts") or []:
        if isinstance(table, dict) and table.get("type") == "table":
            columns = [str(c) for c in (table.get("columns") or [])]
            if not columns:
                continue
            rows = table.get("rows") or []
            yield str(table.get("title") or "数据表"), columns, ([row.get(column) for column in columns] for row in rows)


def _xlsx(report: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "报告正文"
    used_sheets = {sheet.title.casefold()}
    header_font = Font(bold=True)
    fill = PatternFill("solid", fgColor="E8F1FB")

    def cell_at(target, row, column, value):
        cell = target.cell(row=row, column=column)
        if _is_finite_number(value):
            cell.value = value
        else:
            cell.value = _text(value)
            cell.data_type = "s"  # Text from records and the draft is never a formula.
        return cell

    template = report.get("template")
    banner = "AI 智能体分析报告"
    if isinstance(template, dict):
        primary = (template.get("sections") or [None])[0] or template.get("name")
        if primary:
            banner = f"AI 智能体分析报告 · {_text(primary)}"
    cell_at(sheet, 1, 1, banner).font = Font(bold=True, size=14)
    sheet.column_dimensions["A"].width = 21
    sheet.column_dimensions["B"].width = 100
    for row, (label, line) in enumerate(_report_lines(report), start=3):
        cell_at(sheet, row, 1, label).font = header_font
        cell_at(sheet, row, 2, line).alignment = Alignment(wrap_text=True, vertical="top")

    for index, (title, columns, rows) in enumerate(_tables(report), start=1):
        target = workbook.create_sheet(_sheet_title(title, f"数据表{index}", used_sheets))
        widths = [len(column) for column in columns]
        for column, header in enumerate(columns, start=1):
            cell = cell_at(target, 1, column, header)
            cell.font = header_font
            cell.fill = fill
        for row, record in enumerate(rows, start=2):
            for column, value in enumerate(record, start=1):
                cell = cell_at(target, row, column, value)
                if columns[column - 1] in {"内容", "证据链接"}:
                    cell.alignment = Alignment(wrap_text=True, vertical="top")
                widths[column - 1] = max(widths[column - 1], len(_text(value)))
        for column, width in enumerate(widths, start=1):
            letter = target.cell(row=1, column=column).column_letter
            target.column_dimensions[letter].width = min(max(12, width + 2), 90 if columns[column - 1] == "内容" else 45)
        target.freeze_panes = "A2"
        if target.max_row >= 1 and target.max_column >= 1:
            target.auto_filter.ref = target.dimensions

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _docx(report: dict) -> bytes:
    from docx import Document
    from docx.shared import Inches, Pt

    document = Document()
    template = report.get("template")
    title_text = "AI 智能体分析报告"
    if isinstance(template, dict):
        tpl_name = _text(template.get("name") or "").strip()
        if tpl_name:
            title_text = f"AI 智能体分析报告 · {tpl_name}"
    document.add_heading(title_text, level=0)

    rendered_headings: set[str] = set()
    for label, value in _report_lines(report):
        text = _text(value).rstrip()
        if label != "正文":
            document.add_paragraph(f"{label}：{text}")
        elif text.startswith("#"):
            level = len(text) - len(text.lstrip("#"))
            heading_text = text.lstrip("#").strip()
            if heading_text:
                rendered_headings.add(heading_text)
                document.add_heading(heading_text, level=min(level, 3))
        elif text.startswith(("- ", "· ", "* ")):
            document.add_paragraph(text[2:].strip(), style="List Bullet")
        elif text:
            p = document.add_paragraph(text)
            for run in p.runs:
                run.font.size = Pt(10.5)

    if isinstance(template, dict):
        for sec in template.get("sections") or []:
            sec_text = _text(sec).strip()
            if sec_text and sec_text not in rendered_headings:
                document.add_heading(sec_text, level=2)
                document.add_paragraph("参见正文与下列查证结果及数据来源与计算明细。")

    for title, columns, rows in _tables(report):
        document.add_heading(title, level=2)
        if title == agent_reports.APPENDIX_TITLE:
            # Stack fields to keep long arguments and operand JSON readable in Word.
            current = None
            for identifier, kind, field, value in rows:
                if (identifier, kind) != current:
                    document.add_heading(f"{_text(kind)} {_text(identifier)}".strip(), level=3)
                    current = (identifier, kind)
                paragraph = document.add_paragraph()
                paragraph.add_run(_text(field) + "：").bold = True
                paragraph.add_run(_text(value))
            continue
        grid = document.add_table(rows=1, cols=len(columns))
        try:
            grid.style = "Light Grid Accent 1"
        except KeyError:
            pass
        grid.autofit = False
        if grid.columns:
            grid.columns[-1].width = Inches(1.65)
        for cell, column in zip(grid.rows[0].cells, columns):
            cell.text = _text(column)
        for record in rows:
            for cell, value in zip(grid.add_row().cells, record):
                cell.text = _text(value)

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _csv_zip(report: dict) -> bytes:
    def encode(columns, rows):
        text = io.StringIO(newline="")
        writer = csv.writer(text)
        writer.writerow([_csv_cell(col) for col in columns])
        writer.writerows([_csv_cell(value) for value in record] for record in rows)
        return text.getvalue().encode("utf-8-sig")

    used_names: set[str] = {"报告正文.csv".casefold()}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("报告正文.csv", encode(("栏目", "内容"), _report_lines(report)))
        for index, (title, columns, rows) in enumerate(_tables(report), start=1):
            filename = _zip_entry_name(title, f"table_{index}", used_names)
            archive.writestr(filename, encode(columns, rows))
    return buffer.getvalue()


def export_report(report_id: str, fmt: str, template_id: str = "") -> tuple[bytes, str, str]:
    """Render the stored snapshot using its original template binding."""
    if not isinstance(fmt, str):
        raise ValueError("不支持的导出格式。")
    if not isinstance(template_id, str):
        raise ValueError("模板 ID 无效。")
    fmt = fmt.strip().lower()
    if fmt not in EXPORT_FORMATS:
        raise ValueError("不支持的导出格式。")
    report = agent_reports.load_report(report_id)
    if template_id != report["template_id"]:
        raise ValueError("所选模板与此报告绑定的模板不一致。")
    extension = "zip" if fmt in ("csv", "zip") else fmt
    render = {"xlsx": _xlsx, "docx": _docx, "zip": _csv_zip}[extension]
    return render(report), f"GCAM-report-{report_id}.{extension}", _MEDIA_TYPES[extension]


def save_export(content: bytes, filename: str) -> Path:
    """Retain each download under the active Studio data directory."""
    if not re.fullmatch(r"GCAM-report-[0-9a-f]{32}\.(?:xlsx|docx|zip)", filename):
        raise ValueError("导出文件名无效。")
    folder = agent_assets.exports_dir()
    if not folder.resolve().is_relative_to(agent_assets.PATHS.data.resolve()):
        raise ValueError("导出目录超出当前数据目录。")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uuid.uuid4().hex}_{filename}"
    with path.open("xb") as stream:
        stream.write(content)
    return path
