"""Deterministic V1.1 DOCX artifacts with native Heading 1-9 and table headers."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
from collections.abc import Callable, Sequence
from typing import Any

from core.errors import InvalidInputError, InvalidStateError
from core.models import ActorContext, Scope
from core.services.workbench.repository import iso, new_id

MAX_BLOCK_TEXT = 20_000
MAX_TABLE_ROWS = 200
MAX_TABLE_COLS = 32
MAX_TABLE_GRID = 2_000
MAX_ROW_SPAN = 50
MAX_COL_SPAN = 16
_EDITOR_LIMITS = {
    "module": {"blocks": 2_500, "characters": 180_000, "grid": 12_000, "bytes": 8 * 1024 * 1024},
    "assembly": {"blocks": 10_000, "characters": 900_000, "grid": 60_000, "bytes": 32 * 1024 * 1024},
}
_BLOCK_KINDS = {"heading", "paragraph", "table_cell"}


def _limit_error(dimension: str, actual: int, limit: int) -> InvalidInputError:
    return InvalidInputError(
        "文档内容超过编辑器容量上限，请拆分后重试",
        code="EDITOR_LIMIT_EXCEEDED",
        details={"dimension": dimension, "actual": actual, "limit": limit},
    )


def _strict_int(value: Any, field: str, *, minimum: int | None = None,
                maximum: int | None = None) -> int:
    if type(value) is not int:
        raise InvalidInputError("文档块字段必须是严格整数", field=field)
    if minimum is not None and value < minimum:
        raise InvalidInputError("文档块字段低于允许范围", field=field)
    if maximum is not None and value > maximum:
        raise InvalidInputError("文档块字段超过允许范围", field=field)
    return value


def _table_cell_values(block: dict[str, Any]) -> tuple[int, int, int, int]:
    if "row" not in block or "column" not in block:
        raise InvalidInputError("表格单元格缺少行列坐标", field="blocks")
    row = _strict_int(block.get("row"), "blocks.row", minimum=0, maximum=MAX_TABLE_ROWS - 1)
    column = _strict_int(block.get("column"), "blocks.column", minimum=0, maximum=MAX_TABLE_COLS - 1)
    row_span = 1 if block.get("row_span") is None else _strict_int(
        block.get("row_span"), "blocks.row_span", minimum=1, maximum=MAX_ROW_SPAN,
    )
    col_span = 1 if block.get("col_span") is None else _strict_int(
        block.get("col_span"), "blocks.col_span", minimum=1, maximum=MAX_COL_SPAN,
    )
    return row, column, row_span, col_span


def validate_blocks(blocks: list[dict[str, Any]], *, kind: str = "module",
                    require_block_id: bool = False) -> None:
    """Reject unbounded/invalid editor blocks before any DOCX or XML work."""
    if not isinstance(blocks, list):
        raise InvalidInputError("文档块必须是数组", field="blocks")
    limits = _EDITOR_LIMITS.get(kind)
    if limits is None:
        raise InvalidInputError("文档块容量类型不合法", field="kind")
    if len(blocks) > limits["blocks"]:
        raise _limit_error("blocks", len(blocks), limits["blocks"])
    total_characters = 0
    document_table_grid = 0
    seen_block_ids: set[str] = set()
    index = 0
    while index < len(blocks):
        block = blocks[index]
        if not isinstance(block, dict):
            raise InvalidInputError("文档块必须是对象", field="blocks")
        kind_value = block.get("kind", "paragraph")
        if kind_value not in _BLOCK_KINDS:
            raise InvalidInputError("文档块类型不合法", field="blocks")
        block_id = block.get("block_id")
        if block_id is None:
            if require_block_id:
                raise InvalidInputError("文档块缺少 block_id", field="blocks")
        else:
            if not isinstance(block_id, str) or not block_id.strip():
                raise InvalidInputError("文档块 ID 不合法", field="blocks")
            if block_id in seen_block_ids:
                raise InvalidStateError("文档块 ID 重复", code="ASSEMBLY_BLOCK_ID_CONFLICT",
                                        field="blocks")
            seen_block_ids.add(block_id)
        text = block.get("text")
        if text is not None and (not isinstance(text, str) or len(text) > MAX_BLOCK_TEXT):
            raise InvalidInputError("文档块文本必须是不超过 20000 字的字符串", field="blocks")
        if kind_value != "table_cell":
            total_characters += len(text or "")
        if kind_value == "heading":
            level = block.get("level")
            if level is not None:
                _strict_int(level, "blocks.level", minimum=1, maximum=9)
        if kind_value == "table_cell":
            _table_cell_values(block)
            table_id = block.get("table_id")
            table_start = index
            occupied_cells: set[tuple[int, int]] = set()
            max_row = max_col = 0
            while (
                index < len(blocks)
                and isinstance(blocks[index], dict)
                and blocks[index].get("kind") == "table_cell"
                and blocks[index].get("table_id") == table_id
            ):
                cell = blocks[index]
                if index != table_start:
                    inner_id = cell.get("block_id")
                    if inner_id is None:
                        if require_block_id:
                            raise InvalidInputError("文档块缺少 block_id", field="blocks")
                    else:
                        if not isinstance(inner_id, str) or not inner_id.strip():
                            raise InvalidInputError("文档块 ID 不合法", field="blocks")
                        if inner_id in seen_block_ids:
                            raise InvalidStateError("文档块 ID 重复",
                                                    code="ASSEMBLY_BLOCK_ID_CONFLICT",
                                                    field="blocks")
                        seen_block_ids.add(inner_id)
                    inner_text = cell.get("text")
                    if inner_text is not None and (
                            not isinstance(inner_text, str)
                            or len(inner_text) > MAX_BLOCK_TEXT):
                        raise InvalidInputError(
                            "文档块文本必须是不超过 20000 字的字符串", field="blocks")
                row, column, row_span, col_span = _table_cell_values(cell)
                positions = {
                    (row + dr, column + dc)
                    for dr in range(min(row_span, MAX_TABLE_ROWS - row))
                    for dc in range(min(col_span, MAX_TABLE_COLS - column))
                }
                if positions & occupied_cells:
                    raise InvalidStateError(
                        "表格单元格网格重叠，禁止静默丢弃单元格文本",
                        code="TABLE_CELL_OVERLAP", field="blocks")
                occupied_cells.update(positions)
                total_characters += len(str(cell.get("text") or ""))
                max_row = max(max_row, row + row_span)
                max_col = max(max_col, column + col_span)
                index += 1
            if max_row > MAX_TABLE_ROWS or max_col > MAX_TABLE_COLS:
                raise InvalidInputError("表格行列数超过上限", field="blocks")
            if max_row * max_col > MAX_TABLE_GRID:
                raise _limit_error("grid", max_row * max_col, MAX_TABLE_GRID)
            document_table_grid += max_row * max_col
            if document_table_grid > limits["grid"]:
                raise _limit_error("grid", document_table_grid, limits["grid"])
        else:
            index += 1
    if total_characters > limits["characters"]:
        raise _limit_error("characters", total_characters, limits["characters"])
    import json as _json
    serialized = _json.dumps(blocks, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(serialized) > limits["bytes"]:
        raise _limit_error("bytes", len(serialized), limits["bytes"])


def _write_inline_runs(paragraph, text: str, marks: list[dict[str, Any]] | None) -> None:
    normalized: list[tuple[int, int, str]] = []
    for mark in marks or []:
        if not isinstance(mark, dict):
            continue
        try:
            start = max(0, min(len(text), int(mark.get("start", 0))))
            end = max(start, min(len(text), int(mark.get("end", 0))))
        except (TypeError, ValueError):
            continue
        if end > start:
            normalized.append((start, end, str(mark.get("style") or "bold")))
    normalized.sort()
    cursor = 0
    for start, end, style in normalized:
        if start < cursor:
            start = cursor
        if start > cursor:
            paragraph.add_run(text[cursor:start])
        run = paragraph.add_run(text[start:end])
        if style == "bold":
            run.bold = True
        elif style == "italic":
            run.italic = True
        cursor = end
    if cursor < len(text):
        paragraph.add_run(text[cursor:])


def serialize_generated_docx(document) -> bytes:
    """Save a generated Word document through the clean-OOXML boundary.

    Every generated artifact must clear author/company/manager/description
    metadata before persistence.  The sanitizer also asserts the final ZIP
    contains no comments, revisions, macros, external relationships or local
    image paths.
    """
    import io as _io
    from core.security.ooxml_document import sanitize_docx

    buffer = _io.BytesIO()
    document.save(buffer)
    data, _counts = sanitize_docx(buffer.getvalue(), mode="review_copy")
    return data


def _apply_clean_core_properties(document: Any, title: str) -> None:
    props = document.core_properties
    props.author = ""
    props.last_modified_by = ""
    props.comments = ""
    props.subject = ""
    props.keywords = ""
    props.category = ""
    props.title = str(title or "")


def _apply_clean_xlsx_properties(workbook: Any, title: str = "") -> None:
    props = workbook.properties
    props.creator = ""
    props.lastModifiedBy = ""
    props.description = ""
    props.subject = ""
    props.keywords = ""
    props.category = ""
    props.title = str(title or "")


def _write_placeholder_runs(paragraph, text: str, open_texts: list[str],
                            inline_marks: list[dict[str, Any]] | None = None) -> None:
    from docx.shared import RGBColor

    if not open_texts:
        _write_inline_runs(paragraph, text, inline_marks)
        for run in paragraph.runs:
            run.font.color.rgb = RGBColor(0, 0, 0)
        return
    markers = [item for item in open_texts if item]
    cursor = 0
    while cursor < len(text):
        found = None
        for marker in markers:
            pos = text.find(marker, cursor)
            if pos >= 0 and (found is None or pos < found[0]):
                found = (pos, marker)
        if found is None:
            run = paragraph.add_run(text[cursor:])
            run.font.color.rgb = RGBColor(0, 0, 0)
            break
        pos, marker = found
        if pos > cursor:
            run = paragraph.add_run(text[cursor:pos])
            run.font.color.rgb = RGBColor(0, 0, 0)
        run = paragraph.add_run(marker)
        run.font.color.rgb = RGBColor(0xFF, 0, 0)
        cursor = pos + len(marker)


def build_docx(title: str, blocks: list[dict[str, Any]], *, placeholders: list[dict[str, Any]] | None = None,
               kind: str = "module", template_bytes: bytes | None = None,
               image_loader: Callable[[str], bytes] | None = None,
               attachment_bindings: Sequence[dict[str, Any]] = (),
               inline_placeholders: Sequence[dict[str, Any]] | None = None) -> bytes:
    validate_blocks(blocks, kind=kind)
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    from core.services.docx_layout import (
        add_page_fields, add_toc_field, apply_a4, clean_styles,
        configure_heading_numbering,
    )

    if template_bytes:
        import copy as _copy
        import io as _io
        document = Document(_io.BytesIO(template_bytes))
        # Render the generated body into a temporary built-in document, then
        # transplant its body children into the two frozen content controls.
        from docx.oxml.ns import qn as _qn
        generated = _io.BytesIO(build_docx(title, blocks, placeholders=placeholders, kind=kind,
                                           image_loader=image_loader,
                                           attachment_bindings=attachment_bindings,
                                           inline_placeholders=inline_placeholders))
        generated_doc = Document(generated)
        body_xml = generated_doc.element.body
        generated_children = [child for child in list(body_xml) if child.tag != _qn("w:sectPr")]
        # Select the real updatable TOC field, never the preceding “目录”
        # heading.  Include that heading in gaw_toc and exclude both nodes
        # from gaw_body so the body can never contain a second TOC field.
        toc_field_index = next(
            (index for index, child in enumerate(generated_children)
             if "TOC" in child.xml and ("instrText" in child.xml or "fldSimple" in child.xml)),
            None,
        )
        toc_indexes: set[int] = set()
        if toc_field_index is not None:
            toc_indexes.add(toc_field_index)
            if toc_field_index > 0 and "目录" in generated_children[toc_field_index - 1].xml:
                toc_indexes.add(toc_field_index - 1)
        toc_children = [generated_children[index] for index in sorted(toc_indexes)]
        body_children = [child for index, child in enumerate(generated_children)
                         if index not in toc_indexes]
        if body_children:
            body_children = body_children[1:]
        image_rids: dict[str, str] = {}

        def _copy_with_images(child):
            copied = _copy.deepcopy(child)
            for element in copied.iter():
                for attr in (_qn("r:embed"), _qn("r:link"), _qn("r:id")):
                    old_rid = element.get(attr)
                    if not old_rid:
                        continue
                    new_rid = image_rids.get(old_rid)
                    if new_rid is None:
                        source_part = generated_doc.part.related_parts.get(old_rid)
                        blob = getattr(source_part, "blob", None) if source_part is not None else None
                        if not isinstance(blob, (bytes, bytearray)) or not blob:
                            continue
                        new_rid, _image = document.part.get_or_add_image(_io.BytesIO(bytes(blob)))
                        image_rids[old_rid] = new_rid
                    element.set(attr, new_rid)
            return copied

        found_toc = False
        found_body = False
        for sdt in document.element.body.iter(_qn("w:sdt")):
            tag_el = sdt.find(".//" + _qn("w:tag"))
            if tag_el is None:
                tag_el = sdt.find(".//" + _qn("w:alias"))
            tag = tag_el.get(_qn("w:val")) if tag_el is not None else ""
            content = sdt.find(_qn("w:sdtContent"))
            if content is None:
                continue
            if tag == "gaw_toc":
                found_toc = True
                for child in list(content):
                    content.remove(child)
                for child in toc_children:
                    content.append(_copy_with_images(child))
            elif tag == "gaw_body":
                found_body = True
                for child in list(content):
                    content.remove(child)
                for child in body_children:
                    content.append(_copy_with_images(child))
        if not (found_toc and found_body):
            raise InvalidInputError("Word 模板必须包含 gaw_toc 与 gaw_body 两处内容控件",
                                    code="WORD_TEMPLATE_MARKERS_REQUIRED", field="file")
        from core.services.docx_layout import ensure_update_fields_setting

        settings = document.settings.element
        ensure_update_fields_setting(settings)
        _apply_clean_core_properties(document, title)
        return serialize_generated_docx(document)
    document = Document()
    apply_a4(document)
    configure_heading_numbering(document)
    clean_styles(document)
    document.add_heading(title, level=1)
    add_toc_field(document, "目录")
    add_page_fields(document)
    bindings_by_anchor: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    tail_bindings: list[tuple[int, dict[str, Any]]] = []
    known_anchor_ids: set[str] = set()
    for candidate in blocks:
        if isinstance(candidate, dict) and candidate.get("block_id"):
            known_anchor_ids.add(str(candidate["block_id"]))
        if isinstance(candidate, dict) and candidate.get("table_id"):
            known_anchor_ids.add(str(candidate["table_id"]))
    for position, binding in enumerate(attachment_bindings):
        if not isinstance(binding, dict):
            continue
        anchor_id = str(binding.get("after_block_id") or "")
        if anchor_id:
            bindings_by_anchor.setdefault(anchor_id, []).append((position, binding))
        else:
            tail_bindings.append((position, binding))
    fired_anchors: set[str] = set()

    def _inject_bindings(anchor_ids: set[str], anchor_element) -> None:
        if not anchor_ids:
            return
        fired_anchors.update(anchor_ids)
        from docx.shared import Cm as _Cm
        current = anchor_element
        matches = sorted((entry for anchor in anchor_ids for entry in bindings_by_anchor.get(anchor, [])),
                         key=lambda entry: entry[0])
        for _position, binding in matches:
            for page in binding.get("pages") or []:
                if not isinstance(page, dict) or not page.get("png_artifact_id"):
                    continue
                if image_loader is None:
                    raise InvalidInputError("附件图片读取器不可用", code="ATTACHMENT_IMAGE_UNAVAILABLE")
                png = image_loader(str(page["png_artifact_id"]))
                picture = document.add_paragraph()
                picture.add_run().add_picture(io.BytesIO(png), width=_Cm(15.4))
                current.addnext(picture._p)
                current = picture._p
                caption = document.add_paragraph(f"图：{binding.get('title') or '证明附件'}")
                current.addnext(caption._p)
                current = caption._p
    placeholder_map: dict[str, list[str]] = {}
    placeholder_blocks: set[str] = set()
    for entry in inline_placeholders or []:
        if not isinstance(entry, dict):
            continue
        bid = str(entry.get("block_id") or "")
        if not bid:
            continue
        placeholder_blocks.add(bid)
        if str(entry.get("status") or "") == "open" and str(entry.get("placeholder_text") or ""):
            placeholder_map.setdefault(bid, []).append(str(entry.get("placeholder_text") or ""))
    index = 0
    document_kind = kind
    while index < len(blocks):
        block = blocks[index]
        kind = block.get("kind", "paragraph")
        text = str(block.get("text") or "")
        def _render_images(paragraph, block=block) -> None:
            if image_loader is None:
                return
            from docx.shared import Cm as _Cm
            for image in block.get("images") or []:
                if not isinstance(image, dict) or not image.get("artifact_id"):
                    continue
                try:
                    paragraph.add_run().add_picture(
                        io.BytesIO(image_loader(str(image["artifact_id"]))), width=_Cm(15.4))
                except Exception:
                    continue
        if kind == "heading":
            level = int(block.get("level") or 1)
            heading = document.add_heading(text, level=level)
            from core.services.docx_layout import clean_run as _clean_run
            for _run in heading.runs:
                _clean_run(_run)
            heading.paragraph_format.keep_with_next = True
            _render_images(heading)
            _inject_bindings({str(block.get("block_id") or "")}, heading._p)
            index += 1
        elif kind == "table_cell":
            table_id = block.get("table_id")
            cells: list[dict[str, Any]] = []
            while (
                index < len(blocks)
                and blocks[index].get("kind") == "table_cell"
                and blocks[index].get("table_id") == table_id
            ):
                cells.append(blocks[index])
                index += 1
            table = _add_table(document, cells, kind=document_kind)
            if table is not None:
                table_ids = {str(block.get("table_id") or "")}
                table_ids.update(str(cell_block.get("block_id") or "") for cell_block in cells)
                _inject_bindings(table_ids, table._tbl)
        else:
            paragraph = document.add_paragraph()
            paragraph.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
            _block_id = str(block.get("block_id") or "")
            if _block_id in placeholder_blocks:
                _write_placeholder_runs(paragraph, text, placeholder_map.get(_block_id, []),
                                        block.get("inline_marks"))
            else:
                _write_inline_runs(paragraph, text, block.get("inline_marks"))
            _render_images(paragraph)
            _inject_bindings({str(block.get("block_id") or "")}, paragraph._p)
            index += 1
    stale = sorted(anchor for anchor in bindings_by_anchor
                   if anchor not in fired_anchors and anchor != "__tail__"
                   and (not known_anchor_ids or anchor in known_anchor_ids))
    if stale:
        raise InvalidInputError("附件插入锚点已失效，请重新绑定", code="ATTACHMENT_ANCHOR_STALE",
                                field="after_block_id", details={"anchors": stale[:20]})
    # Any explicit anchor that was never present is stale even when the caller
    # supplied a partial block window.
    unknown = sorted(anchor for anchor in bindings_by_anchor
                     if anchor not in fired_anchors and anchor != "__tail__"
                     and anchor not in known_anchor_ids)
    if unknown:
        raise InvalidInputError("附件插入锚点已失效，请重新绑定", code="ATTACHMENT_ANCHOR_STALE",
                                field="after_block_id", details={"anchors": unknown[:20]})
    for placeholder in placeholders or []:
        document.add_paragraph(f"【待补充：{placeholder.get('title') or '本模块内容'}】")
    for _position, binding in tail_bindings:
        for page in binding.get("pages") or []:
            if not isinstance(page, dict) or not page.get("png_artifact_id"):
                continue
            if image_loader is None:
                raise InvalidInputError("附件图片读取器不可用", code="ATTACHMENT_IMAGE_UNAVAILABLE")
            from docx.shared import Cm
            document.add_paragraph().add_run().add_picture(
                io.BytesIO(image_loader(str(page["png_artifact_id"]))), width=Cm(15.4))
            document.add_paragraph(f"图：{binding.get('title') or '证明附件'}")
    _apply_clean_core_properties(document, title)
    return serialize_generated_docx(document)



def _add_table(document, cells: list[dict[str, Any]], *, kind: str = "module") -> Any | None:
    """Render contiguous ``table_cell`` editor blocks as a real Word table.

    The editor uses row-major cell blocks with optional spans.  Keep the
    source order deterministic and merge only after the grid is allocated so
    downstream LibreOffice readback sees a normal Word table.
    """
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    from core.services.docx_layout import clean_run, decorate_table

    if not cells:
        return None
    validate_blocks(cells, kind=kind)
    parsed: list[tuple[int, int, int, int, dict[str, Any]]] = []
    max_row = max_col = 0
    for cell in cells:
        row, column, row_span, col_span = _table_cell_values(cell)
        parsed.append((row, column, row_span, col_span, cell))
        max_row = max(max_row, row + row_span)
        max_col = max(max_col, column + col_span)
    if max_row == 0 or max_col == 0:
        return None
    table = document.add_table(rows=max_row, cols=max_col)
    table.style = "Table Grid"
    occupied: set[tuple[int, int]] = set()
    for row, column, row_span, col_span, cell in sorted(parsed, key=lambda item: (item[0], item[1])):
        positions = {
            (row + dr, column + dc)
            for dr in range(min(row_span, max_row - row))
            for dc in range(min(col_span, max_col - column))
        }
        if positions & occupied:
            raise InvalidStateError(
                "表格单元格网格重叠，禁止静默丢弃单元格文本",
                code="TABLE_CELL_OVERLAP", field="blocks")
        occupied.update(positions)
        target = table.cell(row, column)
        if row_span > 1 or col_span > 1:
            target = target.merge(
                table.cell(
                    min(max_row - 1, row + row_span - 1),
                    min(max_col - 1, column + col_span - 1),
                )
            )
        target.text = str(cell.get("text") or "")
    tr_pr = table.rows[0]._tr.get_or_add_trPr()
    if tr_pr.find(qn("w:tblHeader")) is None:
        tr_pr.append(OxmlElement("w:tblHeader"))
    if tr_pr.find(qn("w:cantSplit")) is None:
        tr_pr.append(OxmlElement("w:cantSplit"))
    decorate_table(table, grey_header=True)
    if table.rows:
        for cell in table.rows[0].cells:
            for paragraph in cell.paragraphs:
                for run in paragraph.runs:
                    run.bold = True
                    clean_run(run)
        for row in table.rows[1:]:
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    for run in paragraph.runs:
                        clean_run(run)
    return table


def technical_response_table_blocks() -> list[dict[str, Any]]:
    """Standard editable ICT response/implementation table for MOD-RESPONSE."""
    rows = [
        ("1", "总体架构与核心设备", "采用成熟稳定的分层架构，核心设备满足招标技术要求并通过原厂兼容性验证。", "原厂授权函、产品彩页、兼容性说明"),
        ("2", "可用性与冗余", "关键节点采用冗余部署，单点故障不影响业务连续性。", "原厂技术白皮书、配置清单"),
        ("3", "性能与容量", "按招标参数配置计算、存储与网络资源，预留业务增长余量。", "性能测试报告、配置清单"),
        ("4", "实施与迁移", "提供分阶段实施方案、回退方案及业务窗口保障。", "实施计划、项目经理履历"),
        ("5", "运维与服务保障", "提供 7×24 小时响应、备件保障与定期巡检服务。", "服务承诺函、备件清单"),
        ("6", "验收与交付", "按招标文件及合同约定完成初验、试运行与终验。", "验收方案、交付物清单"),
    ]
    headers = ("序号", "关键技术要求", "我方响应", "证明材料")
    blocks: list[dict[str, Any]] = []
    for row_index, row in enumerate((headers, *rows)):
        for column, text in enumerate(row):
            blocks.append({
                "block_id": f"BLK-RESPONSE-{row_index:02d}-{column:02d}",
                "kind": "table_cell",
                "table_id": "TBL-RESPONSE",
                "row": row_index,
                "column": column,
                "row_span": 1,
                "col_span": 1,
                "text": text,
                "level": None,
                "inline_marks": [],
                "paragraph_style": "plain",
            })
    return blocks

def block_projection(title: str, text: str) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = [{"block_id": "BLK-TITLE", "kind": "heading", "text": title,
                                    "level": 1, "inline_marks": [], "paragraph_style": "plain"}]
    for index, paragraph in enumerate([part.strip() for part in text.split("\n\n") if part.strip()], start=1):
        blocks.append({"block_id": f"BLK-{index:04d}", "kind": "paragraph", "text": paragraph,
                       "level": None, "inline_marks": [], "paragraph_style": "plain"})
    return blocks


def build_table_docx(title: str, headers: list[str], rows: list[list[str]],
                     readiness: list[str] | None = None,
                     rich_spans: list[list[dict[str, Any]] | None] | None = None) -> bytes:
    from docx import Document

    from core.services.docx_layout import (
        add_page_fields, add_toc_field, apply_a4, clean_styles,
        configure_heading_numbering, decorate_table,
    )

    document = Document()
    apply_a4(document)
    configure_heading_numbering(document)
    clean_styles(document)
    document.add_heading(title, level=1)
    add_toc_field(document, "目录")
    table = document.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    for index, value in enumerate(headers):
        table.rows[0].cells[index].text = value
        for paragraph in table.rows[0].cells[index].paragraphs:
            for run in paragraph.runs:
                from docx.oxml.ns import qn as _qn
                from docx.shared import Pt as _Pt
                run.font.name = "SimSun"
                run.font.size = _Pt(10)
                fonts = run._element.get_or_add_rPr().get_or_add_rFonts()
                for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
                    fonts.set(_qn(attr), "SimSun")
    response_columns = {index for index, header in enumerate(headers)
                       if "应答" in str(header) or "响应" in str(header)}
    if not response_columns and len(headers) >= 2:
        response_columns = {len(headers) - 2}
    for row_index, row in enumerate(rows):
        cells = table.add_row().cells
        row_spans = (rich_spans[row_index] if rich_spans and row_index < len(rich_spans) else None)
        for index, value in enumerate(row[:len(headers)]):
            if index in response_columns and row_spans:
                paragraph = cells[index].paragraphs[0]
                for span in row_spans:
                    run = paragraph.add_run(str(span.get("text") or ""))
                    from docx.shared import Pt as _Pt, RGBColor as _RGB
                    run.font.name = "SimSun"
                    run.font.size = _Pt(10)
                    run.font.color.rgb = (_RGB(0xFF, 0x00, 0x00)
                                          if str(span.get("color") or "") == "red" else _RGB(0, 0, 0))
                continue
            cells[index].text = value
            for paragraph in cells[index].paragraphs:
                for run in paragraph.runs:
                    from docx.oxml.ns import qn
                    from docx.shared import Pt, RGBColor
                    run.font.name = "SimSun"
                    run.font.size = Pt(10)
                    rpr = run._element.get_or_add_rPr()
                    fonts = rpr.get_or_add_rFonts()
                    for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
                        fonts.set(qn(attr), "SimSun")
                    for attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
                        if fonts.get(qn(attr)) is not None:
                            del fonts.attrib[qn(attr)]
                    if (readiness and row_index < len(readiness)
                            and readiness[row_index] in {"red_pending", "needs_vendor_confirm"}
                            and index in response_columns):
                        run.font.color.rgb = RGBColor(0xDC, 0x26, 0x26)
    tr_pr = table.rows[0]._tr.get_or_add_trPr()
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    if tr_pr.find(qn("w:tblHeader")) is None:
        tr_pr.append(OxmlElement("w:tblHeader"))
    if tr_pr.find(qn("w:cantSplit")) is None:
        tr_pr.append(OxmlElement("w:cantSplit"))
    decorate_table(table, grey_header=True)
    # decorate_table() normalizes every run to the default Microsoft YaHei
    # style; re-apply the submission font and red pending answer after it.
    from docx.oxml.ns import qn as _qn
    from docx.shared import Pt as _Pt, RGBColor as _RGBColor
    for row_no, table_row in enumerate(table.rows):
        for column_no, cell in enumerate(table_row.cells):
            for paragraph in cell.paragraphs:
                for run in paragraph.runs:
                    run.font.name = "SimSun"
                    run.font.size = _Pt(10)
                    fonts = run._element.get_or_add_rPr().get_or_add_rFonts()
                    for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
                        fonts.set(_qn(attr), "SimSun")
                    for attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
                        if fonts.get(_qn(attr)) is not None:
                            del fonts.attrib[_qn(attr)]
                    if (row_no > 0 and readiness and row_no - 1 < len(readiness)
                            and readiness[row_no - 1] in {"red_pending", "needs_vendor_confirm"}
                            and column_no in response_columns
                            and not (rich_spans and row_no - 1 < len(rich_spans)
                                     and rich_spans[row_no - 1])):
                        run.font.color.rgb = _RGBColor(0xDC, 0x26, 0x26)
    add_page_fields(document)
    _apply_clean_core_properties(document, title)
    return serialize_generated_docx(document)


class V11Artifacts:
    def __init__(self, core) -> None:
        self.core = core

    def create_preview(
        self,
        scope: Scope,
        actor: ActorContext,
        paths,
        conn,
        *,
        source_artifact_id: str,
        docx: bytes,
        name: str,
        source_revision: int,
    ) -> dict[str, Any] | None:
        """Render a persisted assembly DOCX and link a real PDF preview.

        LibreOffice is an optional runtime capability: if the sandboxed
        renderer is unavailable or the derived PDF cannot be parsed, callers
        keep the normal save/export result and simply return ``preview=None``.
        Any database/payload failure after a successful render is not hidden.
        """
        import io

        try:
            from core.services.parsing.pdf_utils import PdfReader

            from core.services.lo_worker import render_docx_to_pdf

            pdf = render_docx_to_pdf(docx)
            page_count = max(1, len(PdfReader(io.BytesIO(pdf)).pages))
        except Exception:
            return None
        return self.persist_preview(
            scope, actor, paths, conn, source_artifact_id=source_artifact_id,
            pdf=pdf, page_count=page_count, name=name, source_revision=source_revision,
        )

    def persist_preview(
        self, scope: Scope, actor: ActorContext, paths, conn, *,
        source_artifact_id: str | None, pdf: bytes, page_count: int, name: str,
        source_revision: int, image_artifact_id: str | None = None,
        source_doc_id: str | None = None, source_version: int | None = None,
        original_sha256: str | None = None,
        pending_payloads: list[tuple[Any, str, str]] | None = None,
    ) -> dict[str, Any]:
        """Persist a pre-rendered PDF preview without doing heavy rendering."""
        pdf_artifact = self.persist_bytes(
            scope, actor, paths, conn, pdf,
            name=f"{Path(name).stem}.pdf",
            extension="pdf",
            role="preview",
            source_revision=source_revision,
            media_type="application/pdf",
            pending_payloads=pending_payloads,
        )
        preview_id = new_id("PREVIEW")
        if image_artifact_id:
            conn.execute(
                """INSERT INTO document_previews(
                       project_id,lot_id,preview_id,source_doc_id,source_version,original_sha256,
                       artifact_id,pdf_artifact_id,pdf_sha256,renderer_version,sanitizer_mode,
                       sanitizer_version,font_profile,preview_format_version,indexer_version,
                       page_count,notice_json,operator,created_at,image_artifact_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, preview_id, source_doc_id, source_version,
                 original_sha256, source_artifact_id, pdf_artifact["artifact_id"],
                 hashlib.sha256(pdf).hexdigest(), "libreoffice-24.2", "strip_active",
                 "v1.1", "default", "1.1", "v1.1", page_count, None,
                 actor.operator, iso(), image_artifact_id),
            )
        else:
            conn.execute(
                """INSERT INTO document_previews(
                       project_id,lot_id,preview_id,source_doc_id,source_version,original_sha256,
                       artifact_id,pdf_artifact_id,pdf_sha256,renderer_version,sanitizer_mode,
                       sanitizer_version,font_profile,preview_format_version,indexer_version,
                       page_count,notice_json,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, preview_id, source_doc_id, source_version,
                 original_sha256, source_artifact_id, pdf_artifact["artifact_id"],
                 hashlib.sha256(pdf).hexdigest(), "libreoffice-24.2", "strip_active",
                 "v1.1", "default", "1.1", "v1.1", page_count, None,
                 actor.operator, iso()),
            )
        return {
            "preview_id": preview_id,
            "source_ref": {"source_doc_id": source_doc_id, "version": source_version,
                           "sha256": original_sha256} if source_doc_id else None,
            "artifact_id": source_artifact_id,
            "content_url": f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/workbench/previews/{preview_id}/content",
            "page_count": page_count,
        }

    def persist(self, scope: Scope, actor: ActorContext, paths, conn, data: bytes, *,
                name: str, role: str = "assembly", source_revision: int = 1) -> dict[str, Any]:
        extension = Path(name).suffix.lstrip(".").casefold() or "docx"
        media_type = {
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "pdf": "application/pdf",
        }.get(extension, "application/octet-stream")
        return self.persist_bytes(scope, actor, paths, conn, data, name=name,
                                  extension=extension, role=role, source_revision=source_revision,
                                  media_type=media_type)

    def persist_bytes(self, scope: Scope, actor: ActorContext, paths, conn, data: bytes, *,
                      name: str, extension: str, role: str = "document", source_revision: int = 1,
                      media_type: str = "application/octet-stream",
                      pending_payloads: list[tuple[Any, str, str]] | None = None) -> dict[str, Any]:
        if extension.casefold() == "docx":
            from core.security.ooxml_document import sanitize_docx
            data, _counts = sanitize_docx(data, mode="review_copy")
        artifact_id = new_id("ART")
        key = f"v11/{artifact_id}.{extension}"
        pending_entry: tuple[Any, str, str] | None = None
        if pending_payloads is not None:
            pending_entry = (paths, key, artifact_id)
            pending_payloads.append(pending_entry)
        prepared_key = self.core.artifacts.payloads.prepare(paths, scope, artifact_id, key, data)
        if pending_payloads is not None and pending_entry is not None:
            if not prepared_key.startswith("v11/"):
                try:
                    pending_payloads.remove(pending_entry)
                except ValueError:
                    pass
            elif prepared_key != key:
                try:
                    idx = pending_payloads.index(pending_entry)
                    pending_payloads[idx] = (paths, prepared_key, artifact_id)
                except ValueError:
                    pending_payloads.append((paths, prepared_key, artifact_id))
        key = prepared_key
        self.core.artifacts.payloads.insert(conn, scope, artifact_id, data)
        digest = hashlib.sha256(data).hexdigest()
        conn.execute(
            """INSERT INTO artifacts(project_id,lot_id,artifact_id,state,source_run_id,source_revision,
                   pack_id,pack_version,sha256,size_bytes,content_type,storage_key,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (scope.project_id, scope.lot_id, artifact_id, "completed", "V11", max(1, source_revision),
             "bidding", "1.1.0", digest, len(data), media_type, key, iso()),
        )
        return {"artifact_id": artifact_id, "name": name,
                "media_type": media_type,
                "download_url": f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/artifacts/{artifact_id}"}
