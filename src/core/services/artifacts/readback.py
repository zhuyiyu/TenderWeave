"""Read back deterministic OOXML export observations."""

from __future__ import annotations

import io
import re
import zipfile
import xml.etree.ElementTree as ET
from typing import Any

from core.errors import ChecksBlockedError


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _readback_docx(
    data: bytes,
    *,
    formal: bool,
    export_profile_id: str | None = None,
    template_allows_grey_header: bool = False,
) -> dict[str, Any]:
    """Independent OOXML observation readback used before artifact registration."""
    if not data.startswith(b"PK\x03\x04"):
        raise ChecksBlockedError("导出包不是合法 DOCX/ZIP")
    try:
        from core.services.parser import SourceParser

        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            issue = SourceParser.validate_ooxml_archive(archive)
            if issue is not None:
                raise ChecksBlockedError(f"导出包关系不安全: {issue.code}")
            names = [info.filename for info in archive.infolist()]
            if "word/document.xml" not in set(names):
                raise ChecksBlockedError("导出包缺少 word/document.xml")
            document_xml = archive.read("word/document.xml")
            text = document_xml.decode("utf-8", errors="strict")
            root = ET.fromstring(text)
            page_sections: list[dict[str, Any]] = []
            for section in root.iter(f"{_W}sectPr"):
                size = section.find(f"{_W}pgSz")
                if size is None:
                    continue
                width_twips = float(size.attrib.get(f"{_W}w", "0"))
                height_twips = float(size.attrib.get(f"{_W}h", "0"))
                page_sections.append(
                    {
                        "width_mm": round(width_twips / 56.692913, 2),
                        "height_mm": round(height_twips / 56.692913, 2),
                    }
                )
            if not page_sections:
                raise ChecksBlockedError("导出包未声明页面尺寸")
            for section in page_sections:
                if not (
                    abs(section["width_mm"] - 210) <= 1
                    and abs(section["height_mm"] - 297) <= 1
                ):
                    raise ChecksBlockedError("导出页面不是 A4 210×297mm")
            tables: list[dict[str, Any]] = []
            table_cells: list[dict[str, Any]] = []
            for table_index, table in enumerate(root.iter(f"{_W}tbl")):
                rows = table.findall(f"{_W}tr")
                header = False
                cant_split = False
                table_texts = []
                for row_index, row in enumerate(rows):
                    tr_pr = row.find(f"{_W}trPr")
                    row_is_header = False
                    if tr_pr is not None and tr_pr.find(f"{_W}tblHeader") is not None:
                        header = True
                        row_is_header = True
                    if tr_pr is not None and tr_pr.find(f"{_W}cantSplit") is not None:
                        cant_split = True
                    for col_index, cell in enumerate(row.findall(f"{_W}tc")):
                        cell_text = "".join(node.text or "" for node in cell.iter(f"{_W}t"))
                        table_texts.append(cell_text)
                        background = "FFFFFF"
                        foreground = "000000"
                        tc_pr = cell.find(f"{_W}tcPr")
                        if tc_pr is not None:
                            shd = tc_pr.find(f"{_W}shd")
                            if shd is not None:
                                background = shd.attrib.get(f"{_W}fill", "auto")
                        for color in cell.iter(f"{_W}color"):
                            foreground = color.attrib.get(f"{_W}val", foreground)
                        table_cells.append(
                            {
                                "row": row_index, "col": col_index, "text": cell_text,
                                "background_color": background, "text_color": foreground,
                                "is_header": row_is_header, "tbl_header": row_is_header,
                            }
                        )
                tables.append(
                    {"table_id": f"T{table_index + 1}", "header_repeat": header,
                     "cant_split": cant_split, "texts": table_texts}
                )
            if tables and not all(item["header_repeat"] and item["cant_split"] for item in tables):
                raise ChecksBlockedError("导出表格缺少 tblHeader 或 cantSplit")
            grey_header_allowed = (
                (export_profile_id or "") in {
                    "vendor_materials_checklist_docx",
                    "bidding_response_docx_submission",
                    "deviation_table_xlsx",
                    "quotation_template_xlsx",
                }
                and template_allows_grey_header is True
            )
            for cell in table_cells:
                background = str(cell["background_color"]).upper()
                allowed = {"FFFFFF", "AUTO"}
                if grey_header_allowed and cell.get("row") == 0 and cell.get("is_header"):
                    allowed.add("D9D9D9")
                if background not in allowed:
                    raise ChecksBlockedError("导出表格非白底")
                if str(cell["text_color"]).upper() not in {"000000", "AUTO"}:
                    raise ChecksBlockedError("导出表格非黑字")
            if formal:
                plain = "".join(node.text or "" for node in root.iter(f"{_W}t"))
                if re.search(r"\[EVID-[A-Z0-9_-]+\]|〔\d+〕|【审校|【待填写：", plain):
                    raise ChecksBlockedError("正式导出仍残留内部标记或未补全占位项")
            return {
                "page_sections": page_sections,
                "tables": tables,
                "cells": table_cells,
                "ooxml": {
                    "has_vba_macro": False,
                    "external_relationships": [],
                    "package_entries": names,
                },
                "render": {
                    "page_sections": page_sections,
                    "rendered_tables": [
                        {"table_id": item["table_id"], "rows": [item["texts"]]}
                        for item in tables
                    ],
                    "rendered_paragraphs": [],
                    "rendered_headers_footers": [],
                },
            }
    except (zipfile.BadZipFile, ET.ParseError, UnicodeDecodeError) as exc:
        raise ChecksBlockedError("导出包回读失败") from exc


def render_pdf_readback(data: bytes) -> dict[str, Any]:
    """Render DOCX via LibreOffice and inspect real PDF pagination/geometry."""
    from core.services.lo_worker import render_docx_to_pdf
    import subprocess
    import tempfile
    from pathlib import Path

    pdf = render_docx_to_pdf(data)
    with tempfile.TemporaryDirectory(prefix="gaw-pdf-readback-") as root:
        path = Path(root) / "readback.pdf"
        path.write_bytes(pdf)
        info = subprocess.run(
            ["pdfinfo", str(path)], capture_output=True, text=True, timeout=30, check=False,
        )
        if info.returncode != 0:
            raise ChecksBlockedError("PDF 渲染回读失败")
        pages = 0
        size = None
        for line in info.stdout.splitlines():
            if line.startswith("Pages:"):
                pages = int(line.split(":", 1)[1].strip())
            if line.startswith("Page size:"):
                size = line.split(":", 1)[1].strip()
        if pages < 1:
            raise ChecksBlockedError("PDF 渲染后没有页面")
        bbox = subprocess.run(
            ["pdftotext", "-bbox-layout", str(path), "-"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        if bbox.returncode != 0 or "<page" not in bbox.stdout:
            raise ChecksBlockedError("PDF 坐标索引读取失败")
        return {
            "page_count": pages,
            "page_size": size,
            "a4": bool(size and (match := re.search(
                r"([0-9.]+)\s*x\s*([0-9.]+)", size,
            )) and abs(float(match.group(1)) - 595.3) <= 2
                and abs(float(match.group(2)) - 841.9) <= 2),
            "bbox_layout": bbox.stdout[:2_000_000],
        }
