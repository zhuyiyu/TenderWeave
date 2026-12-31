"""Structured document projection for DOCX (w:body order), XLSX, PDF, and legacy units."""

from __future__ import annotations

import io
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from core.services.parser import ParseIssue, SourceParser

_HEADING_STYLE_RE = re.compile(r"(?:heading|标题)\s*([1-9])", re.I)
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


@dataclass(frozen=True)
class StructuredBlock:
    kind: str  # "heading" | "paragraph" | "table" | "page" | "legacy_unit"
    ordinal: int
    locator: str
    text: str
    heading_level: int = 0
    sheet_name: str = ""
    table_index: int = 0
    headers: tuple[str, ...] = ()
    header_locator: str = ""
    rows: tuple[tuple[int, str, tuple[str, ...]], ...] = ()
    unit_ids: tuple[int, ...] = ()
    structure_missing: bool = False
    scanned_or_empty: bool = False
    heading_path: str = ""
    inherited_header_from: str = ""
    table_html: str = ""
    v_merge: tuple[tuple[int, int, int, int, str], ...] = ()
    source_page: int = 0
    bbox: tuple[float, float, float, float] | None = None
    element_type: str = ""
    parser_engine: str = "source_parser"
    extra: tuple[tuple[str, object], ...] = ()


def _paragraph_heading_level(paragraph: Any) -> int:
    style_name = getattr(getattr(paragraph, "style", None), "name", "") or ""
    match = _HEADING_STYLE_RE.search(style_name)
    if match:
        return int(match.group(1))
    p_pr = paragraph._p.find(f"{{{_W_NS}}}pPr")
    if p_pr is not None:
        p_style = p_pr.find(f"{{{_W_NS}}}pStyle")
        if p_style is not None:
            m = _HEADING_STYLE_RE.search(p_style.get(f"{{{_W_NS}}}val") or "")
            if m:
                return int(m.group(1))
        outline = p_pr.find(f"{{{_W_NS}}}outlineLvl")
        if outline is not None:
            val = outline.get(f"{{{_W_NS}}}val")
            if val is not None and val.isdigit():
                return int(val) + 1
    return 0


def project_docx_blocks(
    parser: SourceParser,
    data: bytes,
    *,
    max_expanded_bytes: int,
    allow_external_hyperlinks: bool = False,
) -> tuple[list[StructuredBlock], list[ParseIssue]]:
    """Project DOCX paragraphs, headings, and tables in true w:body order."""
    from core.services.parser import ParseIssue

    if not data.startswith(b"PK\x03\x04"):
        return [], [ParseIssue(code="INVALID_MAGIC", detail="DOCX 魔数不匹配", blocking=True)]
    issues: list[ParseIssue] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            ignored_hyperlinks: list[str] = []
            issue = parser.validate_ooxml_archive(
                archive,
                max_expanded_bytes=max_expanded_bytes,
                allow_external_hyperlinks=allow_external_hyperlinks,
                ignored_hyperlinks=ignored_hyperlinks,
            )
            if issue is not None:
                return [], [issue]
        from docx import Document
        from docx.table import Table
        from docx.text.paragraph import Paragraph

        document = Document(io.BytesIO(data))
        blocks: list[StructuredBlock] = []
        ordinal = 0
        p_idx = 0
        t_idx = 0
        for child in document.element.body.iterchildren():
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "p":
                p_idx += 1
                para = Paragraph(child, document)
                text = para.text.strip()
                if not text:
                    continue
                ordinal += 1
                level = _paragraph_heading_level(para)
                blocks.append(
                    StructuredBlock(
                        kind="heading" if level > 0 else "paragraph",
                        ordinal=ordinal,
                        locator=f"段落{p_idx}",
                        text=text,
                        heading_level=level,
                    )
                )
            elif tag == "tbl":
                t_idx += 1
                tbl = Table(child, document)
                raw_rows: list[tuple[int, tuple[str, ...]]] = []
                for r_idx, row in enumerate(tbl.rows, start=1):
                    cells = tuple(cell.text.strip() for cell in row.cells)
                    if any(cells):
                        raw_rows.append((r_idx, cells))
                if not raw_rows:
                    continue
                ordinal += 1
                hdr_row_no, headers = raw_rows[0]
                data_rows = tuple(
                    (r_no, f"表格{t_idx}!行{r_no}", cells)
                    for r_no, cells in (raw_rows[1:] if len(raw_rows) > 1 else raw_rows)
                )
                flat = "\n".join(" | ".join(cells) for _, cells in raw_rows)
                blocks.append(
                    StructuredBlock(
                        kind="table",
                        ordinal=ordinal,
                        locator=f"表格{t_idx}",
                        text=flat,
                        table_index=t_idx,
                        headers=headers,
                        header_locator=f"表格{t_idx}!行{hdr_row_no}",
                        rows=data_rows,
                    )
                )
        if not blocks:
            issues.append(ParseIssue(code="NO_EXTRACTABLE_TEXT", detail="DOCX 无可提取文本", blocking=False))
        if ignored_hyperlinks:
            distinct = len(dict.fromkeys(ignored_hyperlinks))
            issues.append(
                ParseIssue(
                    code="EXTERNAL_HYPERLINK_IGNORED",
                    detail=f"已读取文档文字，忽略 {distinct} 个只读外部超链接（未发起网络访问）",
                    blocking=False,
                )
            )
        return blocks, issues
    except Exception as exc:
        return [], [ParseIssue(code="DOCX_PARSE_FAILED", detail=type(exc).__name__, blocking=True)]


def project_xlsx_blocks(
    parser: SourceParser,
    data: bytes,
    *,
    max_expanded_bytes: int,
    allow_external_hyperlinks: bool = False,
) -> tuple[list[StructuredBlock], list[ParseIssue]]:
    """Project XLSX sheets preserving real sheet names, header rows, and row locators."""
    from core.services.parser import ParseIssue

    if not data.startswith(b"PK\x03\x04"):
        return [], [ParseIssue(code="INVALID_MAGIC", detail="XLSX 魔数不匹配", blocking=True)]
    ns = {
        "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        "p": "http://schemas.openxmlformats.org/package/2006/relationships",
    }
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            ignored_hyperlinks: list[str] = []
            issue = parser.validate_ooxml_archive(
                archive,
                max_expanded_bytes=max_expanded_bytes,
                allow_external_hyperlinks=allow_external_hyperlinks,
                ignored_hyperlinks=ignored_hyperlinks,
            )
            if issue is not None:
                return [], [issue]
            names = {info.filename for info in archive.infolist()}
            if "xl/workbook.xml" not in names:
                return [], [ParseIssue(code="XLSX_PARSE_FAILED", detail="XLSX 缺少 workbook.xml", blocking=True)]

            def read_xml(part: str) -> ET.Element:
                if archive.getinfo(part).file_size > 8 * 1024 * 1024:
                    raise ValueError(f"XLSX XML 部件超过上限: {part}")
                text = archive.read(part).decode("utf-8-sig")
                upper = text.upper()
                if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
                    raise ValueError(f"XLSX XML 禁止 DTD/实体: {part}")
                return ET.fromstring(text)

            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                for item in read_xml("xl/sharedStrings.xml").findall("m:si", ns):
                    shared.append("".join(node.text or "" for node in item.iterfind(".//m:t", ns)))
            workbook = read_xml("xl/workbook.xml")
            rels: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in names:
                for rel in read_xml("xl/_rels/workbook.xml.rels").findall("p:Relationship", ns):
                    rid = rel.get("Id")
                    target = rel.get("Target")
                    if rid and target:
                        rels[rid] = posixpath.normpath(posixpath.join("xl", target.lstrip("/")))
            blocks: list[StructuredBlock] = []
            ordinal = 0
            for s_idx, sheet in enumerate(workbook.findall(".//m:sheets/m:sheet", ns), start=1):
                sheet_name = sheet.get("name") or f"Sheet{s_idx}"
                rid = sheet.get(f"{{{ns['r']}}}id")
                part = rels.get(rid or "")
                if not part or part not in names:
                    continue
                sheet_xml = read_xml(part)
                if sheet_xml.find(".//m:f", ns) is not None:
                    return [], [ParseIssue(code="FORMULA_INJECTION_BLOCKED", detail=f"工作表 {sheet_name} 含公式节点 <f>，拒绝导入", blocking=True)]
                parsed_rows: list[tuple[int, tuple[str, ...]]] = []
                for r_idx, row_el in enumerate(sheet_xml.findall(".//m:sheetData/m:row", ns), start=1):
                    row_no = int(row_el.get("r")) if (row_el.get("r") or "").isdigit() else r_idx
                    cells: list[str] = []
                    for cell in row_el.findall("m:c", ns):
                        ctype = cell.get("t")
                        val = ""
                        if ctype == "inlineStr":
                            val = "".join(t.text or "" for t in cell.iterfind(".//m:t", ns))
                        else:
                            v_el = cell.find("m:v", ns)
                            if v_el is not None and v_el.text is not None:
                                if ctype == "s" and v_el.text.isdigit():
                                    idx = int(v_el.text)
                                    val = shared[idx] if 0 <= idx < len(shared) else ""
                                else:
                                    val = v_el.text
                        cells.append(val.strip())
                    if any(cells):
                        parsed_rows.append((row_no, tuple(cells)))
                if not parsed_rows:
                    continue
                ordinal += 1
                hdr_no, headers = parsed_rows[0]
                data_rows = tuple(
                    (r_no, f"{sheet_name}!行{r_no}", cells)
                    for r_no, cells in (parsed_rows[1:] if len(parsed_rows) > 1 else parsed_rows)
                )
                flat = "\n".join(" | ".join(cells) for _, cells in parsed_rows)
                blocks.append(
                    StructuredBlock(
                        kind="table",
                        ordinal=ordinal,
                        locator=f"工作表:{sheet_name}",
                        text=flat,
                        sheet_name=sheet_name,
                        table_index=s_idx,
                        headers=headers,
                        header_locator=f"{sheet_name}!行{hdr_no}",
                        rows=data_rows,
                    )
                )
            return blocks, []
    except Exception as exc:
        return [], [ParseIssue(code="XLSX_PARSE_FAILED", detail=type(exc).__name__, blocking=True)]


def project_pdf_blocks(parser: SourceParser, data: bytes) -> tuple[list[StructuredBlock], list[ParseIssue]]:
    """Project PDF pages preserving physical page numbers and empty/scanned hints."""
    units, issues = parser._parse_pdf(data)
    scanned_pages = {
        int(m.group(1))
        for issue in issues
        if issue.code == "SCANNED_PAGE_OR_EMPTY"
        for m in [re.search(r"第\s*(\d+)\s*页", issue.detail)]
        if m
    }
    blocks: list[StructuredBlock] = []
    for unit in units:
        blocks.append(
            StructuredBlock(
                kind="page",
                ordinal=unit.ordinal,
                locator=unit.page_or_section,
                text=unit.raw_text,
                scanned_or_empty=unit.ordinal in scanned_pages,
            )
        )
    return blocks, issues


def blocks_from_legacy_units(units: list[dict[str, Any]]) -> list[StructuredBlock]:
    """Build verifiable fallback blocks from legacy source_units without fabricating structure."""
    blocks: list[StructuredBlock] = []
    for idx, unit in enumerate(units, start=1):
        uid = int(unit["unit_id"])
        blocks.append(
            StructuredBlock(
                kind="legacy_unit",
                ordinal=int(unit.get("ordinal") or idx),
                locator=str(unit["page_or_section"]),
                text=str(unit["raw_text"]),
                unit_ids=(uid,),
                structure_missing=True,
            )
        )
    return blocks


def block_to_dict(block: StructuredBlock) -> dict[str, Any]:
    return {
        "kind": block.kind, "ordinal": block.ordinal, "locator": block.locator,
        "text": block.text, "heading_level": block.heading_level,
        "sheet_name": block.sheet_name, "table_index": block.table_index,
        "headers": list(block.headers), "header_locator": block.header_locator,
        "rows": [[int(rno), str(loc), list(cells)] for rno, loc, cells in block.rows],
        "unit_ids": list(block.unit_ids),
        "structure_missing": bool(block.structure_missing),
        "scanned_or_empty": bool(block.scanned_or_empty),
    }


def block_from_dict(item: Mapping[str, Any]) -> StructuredBlock:
    rows = tuple(
        (int(row[0]), str(row[1]), tuple(str(cell) for cell in row[2]))
        for row in item.get("rows", ())
    )
    return StructuredBlock(
        kind=str(item["kind"]), ordinal=int(item["ordinal"]),
        locator=str(item["locator"]), text=str(item["text"]),
        heading_level=int(item.get("heading_level", 0)),
        sheet_name=str(item.get("sheet_name", "")),
        table_index=int(item.get("table_index", 0)),
        headers=tuple(str(h) for h in item.get("headers", ())),
        header_locator=str(item.get("header_locator", "")),
        rows=rows, unit_ids=tuple(int(u) for u in item.get("unit_ids", ())),
        structure_missing=bool(item.get("structure_missing", False)),
        scanned_or_empty=bool(item.get("scanned_or_empty", False)),
    )


def _project_isolated(
    display_name: str,
    suffix: str,
    data: bytes,
    *,
    allow_external_hyperlinks: bool,
    max_bytes: int,
    max_expanded_bytes: int,
) -> tuple[list[StructuredBlock], list[ParseIssue]]:
    from core.services.parser import ParseIssue

    if os.name != "posix":
        return [], [ParseIssue(code="PARSER_UNAVAILABLE", detail="当前平台不支持文档解析隔离", blocking=True)]
    temp_root = Path(tempfile.mkdtemp(prefix="gaw-proj-"))
    input_path = temp_root / f"input{suffix}"
    result_path = temp_root / "result.json"
    try:
        fd = os.open(input_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        command = (
            [sys.executable, "--parse-worker"]
            if getattr(sys, "frozen", False)
            else [sys.executable, "-m", "core.services.parser_worker"]
        )
        command.extend([
            display_name,
            str(input_path),
            "1" if allow_external_hyperlinks else "0",
            str(max_bytes),
            str(max_expanded_bytes),
            "blocks",
        ])
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "GAW_PARSE_RESULT": str(result_path),
        }
        try:
            proc = subprocess.run(command, cwd=temp_root, env=env, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, timeout=120, close_fds=True, check=False)
        except subprocess.TimeoutExpired:
            return [], [ParseIssue(code="PARSE_TIMEOUT", detail="解析超时", blocking=True)]
        except (OSError, ValueError, subprocess.SubprocessError):
            return [], [ParseIssue(code="PARSER_UNAVAILABLE", detail="解析隔离不可用", blocking=True)]
        if proc.returncode != 0:
            return [], [ParseIssue(code="PARSER_FAILED", detail="解析子进程异常退出", blocking=True)]
        from core.services.parser import read_worker_result
        try:
            raw = read_worker_result(result_path)
        except FileNotFoundError:
            raw = proc.stdout or b""
            if len(raw) > 128 * 1024 * 1024:
                return [], [ParseIssue(code="PARSE_LIMIT_EXCEEDED", detail="解析输出超过上限", blocking=True)]
        except OSError:
            return [], [ParseIssue(code="PARSE_LIMIT_EXCEEDED", detail="解析输出超过上限", blocking=True)]
        try:
            payload = json.loads(raw.decode("utf-8"))
            blocks = [block_from_dict(item) for item in payload.get("blocks", [])]
            issues = [ParseIssue.model_validate(item) for item in payload.get("issues", [])]
        except Exception:
            return [], [ParseIssue(code="PARSER_FAILED", detail="解析输出无效", blocking=True)]
        return blocks, issues
    finally:
        try:
            input_path.unlink(missing_ok=True)
            result_path.unlink(missing_ok=True)
            temp_root.rmdir()
        except OSError:
            pass


def project_document_blocks(
    parser: SourceParser,
    filename: str,
    data: bytes,
    *,
    isolate: bool = True,
    allow_external_hyperlinks: bool = False,
    max_bytes: int | None = None,
    max_expanded_bytes: int | None = None,
) -> tuple[list[StructuredBlock], list[ParseIssue]]:
    """Project an untrusted source file into structured blocks without altering legacy source_units."""
    display_name = Path(filename).name
    if not display_name or display_name in {".", ".."}:
        raise ValueError("非法文件名")
    suffix = Path(display_name).suffix.lower()
    eff_max_bytes = max_bytes if max_bytes is not None else parser.max_bytes
    eff_max_expanded = max_expanded_bytes if max_expanded_bytes is not None else parser.max_expanded_bytes
    if len(data) > eff_max_bytes:
        raise ValueError(f"文件超过上限 {eff_max_bytes} bytes")
    if suffix in {".docx", ".xlsx", ".pdf"} and isolate:
        return _project_isolated(
            display_name, suffix, data, allow_external_hyperlinks=allow_external_hyperlinks,
            max_bytes=eff_max_bytes, max_expanded_bytes=eff_max_expanded,
        )
    if suffix == ".docx":
        return project_docx_blocks(parser, data, max_expanded_bytes=eff_max_expanded, allow_external_hyperlinks=allow_external_hyperlinks)
    if suffix == ".xlsx":
        return project_xlsx_blocks(parser, data, max_expanded_bytes=eff_max_expanded, allow_external_hyperlinks=allow_external_hyperlinks)
    if suffix == ".pdf":
        return project_pdf_blocks(parser, data)
    parsed = parser.parse(
        display_name, data, isolate=isolate, allow_external_hyperlinks=allow_external_hyperlinks,
        max_bytes=eff_max_bytes, max_expanded_bytes=eff_max_expanded,
    )
    return [StructuredBlock(kind="paragraph", ordinal=u.ordinal, locator=u.page_or_section, text=u.raw_text) for u in parsed.units], parsed.issues
