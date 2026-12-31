"""Phase 2b Excel exports: deviation table, quotation template, sub-clauses."""

from __future__ import annotations

import io
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Protection, Side
from openpyxl.worksheet.worksheet import Worksheet

RULES_VERSION = "phase2b-det-v1"
DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n", "＝", "＋", "－", "＠")
_SAFE_FORMULA_RE = re.compile(
    r'^=IF\(OR\(([A-Z]+[0-9]+)="",([A-Z]+[0-9]+)=""\),"",\2\*\1\)$'
)
_TOTAL_FORMULA_RE = re.compile(r'^=IF\(COUNT\(([A-Z]+[0-9]+):([A-Z]+[0-9]+)\)=0,"",SUM\(\1:\2\)\)$')
_RATE_FORMULA_RE = re.compile(
    r'^=IF\(COUNT\(([A-Z]+[0-9]+):([A-Z]+[0-9]+)\)=0,"",1-SUM\(\1:\2\)/COUNT\(\1:\2\)\)$'
)


def is_safe_formula(value: str) -> bool:
    return bool(
        _SAFE_FORMULA_RE.fullmatch(value)
        or _TOTAL_FORMULA_RE.fullmatch(value)
        or _RATE_FORMULA_RE.fullmatch(value)
    )


class ExcelExportError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def safe_write(ws: Worksheet, coordinate: str, value: Any, *, allow_formula: bool = False) -> None:
    cell = ws[coordinate]
    text = "" if value is None else str(value)
    probe = text.lstrip()
    while probe and unicodedata.category(probe[0]) in {"Cf", "Cc", "Zs"}:
        probe = probe[1:]
    dangerous = any(probe.startswith(prefix) for prefix in DANGEROUS_PREFIXES) or any(
        text.startswith(prefix) for prefix in ("\t", "\r", "\n")
    )
    if allow_formula and is_safe_formula(text):
        cell.value = text
        cell.number_format = "General"
        return
    if dangerous:
        cell.value = text
        cell.data_type = "s"
        cell.quotePrefix = True
        cell.number_format = "@"
    else:
        cell.value = text
        cell.data_type = "s"
        cell.number_format = "@"
    cell.alignment = Alignment(vertical="center", wrap_text=True)


@dataclass(frozen=True)
class SubClause:
    index: int
    label: str
    text: str


_SUBCLAUSE_RE = re.compile(
    r"(?m)^\s*(?:(?P<num>\d+)[)）]|（(?P<cnum>\d+)）|(?P<circle>[①-⑳]))\s*(?P<text>.+)$"
)


def expand_subclauses(text: str, *, parent_req_id: str, base_ordinal: int = 1) -> list[dict[str, Any]]:
    matches = list(_SUBCLAUSE_RE.finditer(text or ""))
    if len(matches) < 2:
        return []
    rows: list[dict[str, Any]] = []
    for offset, match in enumerate(matches):
        label = (
            f"{match.group('num')})" if match.group("num")
            else f"（{match.group('cnum')}）" if match.group("cnum")
            else match.group("circle")
        )
        rows.append({
            "parent_req_id": parent_req_id,
            "row_id": f"{parent_req_id}-SC{offset + 1}",
            "sub_index": offset,
            "sub_label": label,
            "source_quote": match.group("text").strip(),
            "ordinal": base_ordinal + offset,
            "expand_needs_manual": False,
        })
    return rows


def _style_sheet(ws: Worksheet, *, header_row: int = 4, grey_header: bool = True) -> None:
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for row in ws.iter_rows():
        for cell in row:
            cell.font = Font(name="微软雅黑", color="000000", size=10)
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            cell.border = border
            if cell.row == header_row:
                cell.fill = PatternFill("solid", fgColor="D9D9D9" if grey_header else "FFFFFF")
    ws.freeze_panes = f"A{header_row + 1}"


def deviation_table_xlsx(
    rows: Iterable[dict[str, Any]],
    *,
    mode: str = "strict",
) -> tuple[bytes, dict[str, Any]]:
    if mode not in {"strict", "working"}:
        raise ExcelExportError("MODE_INVALID")
    workbook = Workbook()
    ws = workbook.active
    ws.title = "偏离表"
    headers = ["条号", "招标原文", "标记", "应答", "证据/页码"]
    if mode == "working":
        ws["A1"] = "工作稿，不可交标"
        safe_write(ws, "A1", "工作稿，不可交标")
        ws.merge_cells("A1:E2")
    for index, header in enumerate(headers, start=1):
        safe_write(ws, f"{chr(64 + index)}4", header)
    included: list[str] = []
    blank: list[str] = []
    for offset, row in enumerate(rows, start=5):
        req_id = str(row.get("req_id") or row.get("row_id") or "")
        confirmed = row.get("confirmed") is True and row.get("review_state") in {"reviewed", "disposed"}
        response = str(row.get("bidder_response_text") or "")
        safe_write(ws, f"A{offset}", req_id)
        safe_write(ws, f"B{offset}", row.get("source_quote") or row.get("tender_verbatim") or "")
        safe_write(ws, f"C{offset}", row.get("symbol_marker") or "")
        if mode == "strict":
            if confirmed and response:
                safe_write(ws, f"D{offset}", response)
                included.append(req_id)
            else:
                safe_write(ws, f"D{offset}", "")
                blank.append(req_id)
        else:
            safe_write(ws, f"D{offset}", response)
            if not confirmed:
                safe_write(ws, f"E{offset}", "AI 建议待核")
    for column, width in zip("ABCDE", (14, 52, 8, 52, 18)):
        ws.column_dimensions[column].width = width
    _style_sheet(ws)
    ws.protection.sheet = True
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue(), {
        "rules_version": RULES_VERSION,
        "profile_id": "deviation_table_xlsx",
        "mode": mode,
        "included_rows": included,
        "blank_rows": blank,
        "formula_cells": {},
        "working_banner": mode == "working",
    }


def quotation_template_xlsx(*, data_rows: int = 12) -> tuple[bytes, dict[str, Any]]:
    if data_rows < 1 or data_rows > 500:
        raise ExcelExportError("LIMIT_COUNT")
    workbook = Workbook()
    ws = workbook.active
    ws.title = "报价明细"
    headers = ["序号", "名称", "单位", "数量", "单价", "小计"]
    for index, header in enumerate(headers, start=1):
        safe_write(ws, f"{chr(64 + index)}4", header)
    start, end = 5, 4 + data_rows
    expected: dict[str, str] = {}
    for row_no in range(start, end + 1):
        safe_write(ws, f"A{row_no}", row_no - 4)
        safe_write(ws, f"B{row_no}", "")
        safe_write(ws, f"C{row_no}", "")
        safe_write(ws, f"D{row_no}", "")
        safe_write(ws, f"E{row_no}", "")
        formula = f'=IF(OR(D{row_no}="",E{row_no}=""),"",E{row_no}*D{row_no})'
        safe_write(ws, f"F{row_no}", formula, allow_formula=True)
        expected[f"报价明细!F{row_no}"] = formula
    total_row = end + 1
    safe_write(ws, f"A{total_row}", "合计")
    total_formula = f'=IF(COUNT(F{start}:F{end})=0,"",SUM(F{start}:F{end}))'
    safe_write(ws, f"F{total_row}", total_formula, allow_formula=True)
    expected[f"报价明细!F{total_row}"] = total_formula
    for column, width in zip("ABCDEF", (8, 32, 10, 12, 14, 16)):
        ws.column_dimensions[column].width = width
    _style_sheet(ws)
    ws.protection.sheet = True
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue(), {
        "rules_version": RULES_VERSION,
        "profile_id": "quotation_template_xlsx",
        "formula_cells": expected,
        "data_rows": data_rows,
        "protected_without_unprotected_columns": True,
    }


def validate_xlsx_outpackage(
    data: bytes, *, expected_formula_cells: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Independent OOXML formula/relationship audit for exported workbooks."""
    import zipfile
    import xml.etree.ElementTree as ET

    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    unsafe: list[str] = []
    formulas: dict[str, str] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = {name for name in archive.namelist()}
            for name in names:
                lower = name.lower()
                if lower.startswith(("xl/externallinks/", "xl/embeddings/", "xl/activex/")):
                    unsafe.append(name)
                if lower.endswith("vbaproject.bin") or lower.endswith("connections.xml"):
                    unsafe.append(name)
            workbook = ET.fromstring(archive.read("xl/workbook.xml"))
            rels_root = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
            rels = {
                rel.attrib.get("Id", ""): rel.attrib.get("Target", "")
                for rel in rels_root
            }
            sheet_paths: dict[str, str] = {}
            for sheet in workbook.findall("m:sheets/m:sheet", ns):
                name = str(sheet.attrib.get("name", "Sheet"))
                if sheet.attrib.get("state") in {"hidden", "veryHidden"}:
                    unsafe.append(f"hidden:{name}")
                rid = sheet.attrib.get(
                    "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id", ""
                )
                target = rels.get(rid, "")
                target = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
                sheet_paths[name] = target
            for name, path in sheet_paths.items():
                if path not in names:
                    unsafe.append(f"missing-sheet:{name}")
                    continue
                root = ET.fromstring(archive.read(path))
                for cell in root.findall(".//m:c", ns):
                    formula = cell.find("m:f", ns)
                    if formula is None:
                        continue
                    ref = f"{name}!{cell.attrib.get('r', '')}"
                    kind = formula.attrib.get("t", "")
                    if kind in {"shared", "array", "dataTable"}:
                        unsafe.append(f"formula-type:{ref}:{kind}")
                    formulas[ref] = "=" + (formula.text or "")
    except Exception as exc:
        return {"safe": False, "unsafe": [f"parse:{type(exc).__name__}"], "formulas": {}}
    mismatch = expected_formula_cells is not None and formulas != expected_formula_cells
    return {
        "safe": not unsafe and not mismatch,
        "unsafe": unsafe,
        "formulas": formulas,
        "formula_mismatch": mismatch,
    }
