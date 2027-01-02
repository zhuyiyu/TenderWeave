from __future__ import annotations

import re
from typing import Any, cast
from core.errors import InvalidInputError
from core.services.workbench.repository import json_load
from .risk import (
    _DeviationBase,
    _build_rich_spans,
    _export_rich_answer,
    _export_row_marker,
    _sanitize_pipe_artifacts,
    _strip_response_style,
)

_EXPORT_INTERNAL_ID_RE = re.compile(
    r"\b(?:REQ|GAP|MOD|BLK|ROW|DOC|BND|AST|VID|EVD|DEV|ART|ASM|TSK|LOG)-[A-Za-z0-9_-]+\b"
)
_EXPORT_LEVEL_TAG_RE = re.compile(r"\[\s*(?:normal|star_disqualify|triangle_key|scoring)\s*\]", re.I)


def _sanitize_export_text(value: Any) -> str:
    """Clean pipe artifacts, internal IDs, and raw English level tags for outward exports."""
    text = _sanitize_pipe_artifacts(value)
    text = _EXPORT_INTERNAL_ID_RE.sub("", text)
    text = _EXPORT_LEVEL_TAG_RE.sub("", text)
    text = re.sub(r"[（(]\s*[）)]|\(\s*\)", "", text)
    text = re.sub(r"\s+([，。；：、])", r"\1", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text.strip()


def _append_evidence_checklist_sheet(
    workbook: Any,
    ordered_rows: list[dict[str, Any]],
    *,
    border: Any,
    white: Any,
    yellow: Any,
) -> None:
    from openpyxl.styles import Alignment, Font
    from core.services.excel_export import safe_write

    checklist = workbook.create_sheet("★▲佐证核对清单")
    check_headers = [
        "序号",
        "重要标记",
        "招标条款号",
        "所属设备/分组",
        "招标要求摘要",
        "所需佐证材料",
        "当前核验状态",
        "对应依据/缺口说明",
    ]
    for index, value in enumerate(check_headers, start=1):
        safe_write(checklist, f"{chr(64 + index)}1", value)
    material_labels = {
        "brochure": "产品彩页/规格书",
        "test_report": "检测报告",
        "qualification_cert": "资质证书",
        "authorization_letter": "原厂授权书",
        "service_commitment": "售后服务承诺函",
        "bom_config": "配置/备件清单",
        "case_study": "案例/业绩证明",
        "staff_cert": "人员证书",
        "solution_doc": "技术方案",
        "commercial_quote": "报价文件",
        "other": "证明材料",
    }
    checklist_offset = 2
    check_seq = 1
    for row in ordered_rows:
        marker = _export_row_marker(row)
        level = str(row.get("importance_level") or row.get("level") or "")
        if not marker and level == "triangle_key":
            marker = "▲"
        if not marker:
            continue
        answer_text = str(row.get("response_text") or "")
        spans = row.get("rich_spans") or []
        if not spans and isinstance(row.get("rich_spans_json"), str):
            spans = json_load(row.get("rich_spans_json"), [])
        has_red = any(isinstance(span, dict) and str(span.get("color") or "") == "red" for span in spans)
        if not answer_text.strip():
            status = "缺佐证材料"
        elif has_red or row.get("readiness_color") in {"red_pending", "needs_vendor_confirm"}:
            status = "待原厂确认"
        else:
            status = "已核验"
        material = str(row.get("material_kind") or "")
        material_label = material_labels.get(material, "证明材料")
        check_values = [
            str(check_seq),
            marker,
            _sanitize_export_text(row.get("section_path") or ""),
            _sanitize_export_text(row.get("product_group") or ""),
            _sanitize_export_text(str(row.get("requirement_text") or ""))[:200],
            material_label,
            status,
            _sanitize_export_text(row.get("red_reason") or ""),
        ]
        for index, value in enumerate(check_values, start=1):
            coordinate = f"{chr(64 + index)}{checklist_offset}"
            safe_write(checklist, coordinate, value)
            cell = checklist[coordinate]
            cell.border = border
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.font = Font(name="SimSun", color="000000", size=10)
            if status != "已核验":
                cell.fill = yellow
        check_seq += 1
        checklist_offset += 1
    for row_cells in checklist.iter_rows(min_row=1, max_row=1):
        for cell in row_cells:
            cell.border = border
            cell.fill = white
            cell.font = Font(name="SimSun", color="000000", size=10)
            cell.alignment = Alignment(vertical="center", wrap_text=True, horizontal="center")
    for column, width in zip("ABCDEFGH", (8, 8, 24, 18, 52, 20, 16, 24), strict=False):
        checklist.column_dimensions[column].width = width
    checklist.freeze_panes = "A2"


class _DeviationExportMixin(_DeviationBase):
    @staticmethod
    def export_xlsx(
        rows: list[dict[str, Any]],
        *,
        profile: str = "working",
        columns_mode: str = "auto",
        template_spec: dict[str, Any] | None = None,
    ) -> bytes:
        import io
        from openpyxl import Workbook
        from openpyxl.cell.rich_text import CellRichText
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from core.services.excel_export import safe_write

        workbook = Workbook()
        sheet = cast(Any, workbook.active)
        sheet.title = "偏离表（工作稿）" if profile == "working" else "偏离表"
        thin = Side(style="thin", color="000000")
        border = Border(left=thin, right=thin, top=thin, bottom=thin)
        white = PatternFill("solid", fgColor="FFFFFF")
        yellow = PatternFill("solid", fgColor="FFFFF280")
        flag_zh = {"none": "无偏离", "positive": "正偏离", "negative": "负偏离", "pending_evidence": "待复核"}
        spec_columns = list((template_spec or {}).get("columns") or [])
        dynamic = (columns_mode == "auto" and len(spec_columns) >= 3) or (
            columns_mode not in {"5col", "6col"} and len(spec_columns) >= 3
        )
        if dynamic:
            columns = spec_columns
            headers = [str(col.get("header") or f"列{idx + 1}") for idx, col in enumerate(columns)]
            role_by_index = {idx: str(col.get("role") or "custom") for idx, col in enumerate(columns)}
            ordered_rows = sorted(
                rows, key=lambda item: (str(item.get("product_group") or ""), int(item.get("display_order") or 0))
            )
        elif columns_mode == "6col":
            headers = ["序号", "招标条款路径与标记", "招标要求", "投标文件章节及条款号", "我方应答", "偏离说明"]
            columns = [
                {"role": r}
                for r in ("seq", "clause_label", "tender_spec", "bid_section_ref", "bid_spec", "deviation_note")
            ]
            role_by_index = {idx: col["role"] for idx, col in enumerate(columns)}
            ordered_rows = list(rows)
        else:
            headers = ["序号", "招标条款路径与标记", "招标要求", "我方应答", "偏离说明"]
            columns = [{"role": r} for r in ("seq", "clause_label", "tender_spec", "bid_spec", "deviation_note")]
            role_by_index = {idx: col["role"] for idx, col in enumerate(columns)}
            ordered_rows = list(rows)
        for index, value in enumerate(headers, start=1):
            safe_write(sheet, f"{chr(64 + index)}1", _sanitize_export_text(value))
        row_offset = 2
        seen_groups: set[str] = set()
        has_group_col = any(role == "group_title" for role in role_by_index.values())
        for row in ordered_rows:
            marker = str(row.get("original_marker") or _export_row_marker(row) or "").strip()
            path = _sanitize_export_text(f"{row.get('section_path') or ''} {marker}".strip())
            group = _sanitize_export_text(row.get("product_group") or "")
            requirement = _sanitize_export_text(row.get("requirement_text") or "")
            if dynamic and not has_group_col and group and group not in seen_groups:
                requirement = f"【{group}】{requirement}"
            answer_raw = _strip_response_style(_sanitize_export_text(row.get("response_text") or ""))
            note = flag_zh.get(str(row.get("deviation_flag") or ""), "")
            if row.get("deviation_note"):
                note = f"{note}（{row['deviation_note']}）" if note else str(row["deviation_note"])
            note = _sanitize_export_text(note)
            spans = row.get("rich_spans")
            if not isinstance(spans, list) or not spans:
                if isinstance(row.get("rich_spans_json"), str):
                    spans = json_load(row.get("rich_spans_json"), [])
                elif isinstance(row.get("rich_spans_json"), list):
                    spans = row.get("rich_spans_json")
            if not spans:
                spans = _build_rich_spans(
                    answer_raw,
                    quote=str(row.get("requirement_text") or ""),
                    verified_specs=row.get("verified_specs") or row.get("vendor_verified_specs"),
                    asset_id=row.get("asset_id"),
                    vendor_id=row.get("vendor_id"),
                )
            values: list[Any] = []
            for col_index in range(len(headers)):
                role = role_by_index.get(col_index, "custom")
                if role == "seq":
                    value: Any = str(row.get("display_no") or row_offset - 1)
                elif role == "clause_label":
                    value = path
                elif role == "group_title":
                    if group and group not in seen_groups:
                        value = group
                        seen_groups.add(group)
                    else:
                        value = ""
                elif role == "tender_spec":
                    value = requirement
                elif role == "bid_section_ref":
                    value = _sanitize_export_text(row.get("bid_section_ref") or "")
                elif role == "bid_spec":
                    value = answer_raw
                elif role == "deviation_verdict":
                    flag_value = str(row.get("deviation_flag") or "")
                    verdict_value = str(row.get("verdict") or "")
                    value = flag_zh.get(flag_value) or {
                        "no_deviation": "无偏离",
                        "positive": "正偏离",
                        "negative": "负偏离",
                        "needs_review": "待复核",
                        "unfilled": "待复核",
                    }.get(verdict_value, "")
                elif role == "deviation_note":
                    value = note
                elif role == "evidence_ref":
                    anchors = row.get("vendor_anchors") or []
                    value = _sanitize_export_text(
                        row.get("evidence_summary") or ("已附佐证" if anchors or row.get("evidence_ids") else "")
                    )
                else:
                    value = _sanitize_export_text(row.get(headers[col_index]) or "")
                values.append(value)
            if not dynamic and group and not marker:
                pass
            if dynamic and not has_group_col and group:
                seen_groups.add(group)
            # Write values; split >32767-char cells across continuation rows and use CellRichText.
            chunks = [
                [str(value)[idx : idx + 32_000] for idx in range(0, max(1, len(str(value))), 32_000)]
                for value in values
            ]
            max_chunks = max((len(chunk) for chunk in chunks), default=1)
            answer_column_index = next((idx for idx, role in role_by_index.items() if role == "bid_spec"), None)
            for chunk_index in range(max_chunks):
                segment = [chunk[chunk_index] if chunk_index < len(chunk) else "" for chunk in chunks]
                if chunk_index > 0:
                    segment[0] = ""
                for index, value in enumerate(segment, start=1):
                    coordinate = f"{chr(64 + index)}{row_offset}"
                    role = role_by_index.get(index - 1, "custom")
                    if role == "bid_spec" and row.get("response_text") and chunk_index == 0 and max_chunks == 1:
                        rich_value = _export_rich_answer(answer_raw, spans, str(row.get("requirement_text") or ""))
                        safe_write(sheet, coordinate, _sanitize_export_text(str(rich_value)))
                        cell = sheet[coordinate]
                        if isinstance(rich_value, CellRichText):
                            cell.value = rich_value
                    else:
                        safe_write(sheet, coordinate, _sanitize_export_text(str(value)))
                    cell = sheet[coordinate]
                    cell.border = border
                    cell.fill = white
                    cell.alignment = Alignment(vertical="top", wrap_text=True)
                    cell.font = Font(name="SimSun", color="000000", size=10)
                if (
                    chunk_index == 0
                    and row.get("readiness_color") in {"red_pending", "needs_vendor_confirm"}
                    and answer_column_index is not None
                ):
                    answer_cell = sheet[f"{chr(64 + answer_column_index + 1)}{row_offset}"]
                    if not isinstance(answer_cell.value, CellRichText):
                        answer_cell.font = Font(name="SimSun", color="FF0000", size=10)
                widest = max((len(str(value or "")) for value in segment), default=0)
                lines = max(1, min(20, (widest + 31) // 32))
                sheet.row_dimensions[row_offset].height = min(409, max(24, 15 * lines + 8))
                row_offset += 1
        for row_cells in sheet.iter_rows(min_row=1, max_row=1):
            for cell in row_cells:
                cell.border = border
                cell.fill = white
                cell.font = Font(name="SimSun", color="000000", size=10)
                cell.alignment = Alignment(vertical="center", wrap_text=True, horizontal="center")
        if dynamic:
            for idx, col in enumerate(columns):
                letter = chr(65 + idx)
                sheet.column_dimensions[letter].width = int(col.get("width_hint") or 20)
            last_column = chr(64 + len(columns))
        else:
            widths = (8, 28, 52, 28, 52, 30) if columns_mode == "6col" else (8, 28, 52, 52, 30)
            for column, width in zip("ABCDEF", widths, strict=False):
                sheet.column_dimensions[column].width = width
            last_column = "F" if columns_mode == "6col" else "E"
        sheet.freeze_panes = "A2"
        sheet.print_title_rows = "1:1"
        sheet.print_area = f"A1:{last_column}{max(1, row_offset - 1)}"
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
        sheet.page_setup.fitToPage = True
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 0
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.horizontalDpi = 300
        sheet.page_setup.verticalDpi = 300
        # Sheet 2: ★▲# evidence checklist.
        _append_evidence_checklist_sheet(workbook, ordered_rows, border=border, white=white, yellow=yellow)
        from core.services.workbench.artifacts import _apply_clean_xlsx_properties

        _apply_clean_xlsx_properties(workbook, sheet.title)
        buffer = io.BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()

    @staticmethod
    def export_docx(
        rows: list[dict[str, Any]],
        *,
        profile: str = "working",
        columns_mode: str = "auto",
        title: str | None = None,
        commercial: list[dict[str, Any]] | None = None,
        template_spec: dict[str, Any] | None = None,
    ) -> bytes:
        import io
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        from docx.shared import Cm, Pt, RGBColor

        document = Document()
        section = document.sections[0]
        section.page_width, section.page_height = Cm(21), Cm(29.7)
        style = cast(Any, document.styles["Normal"])
        style.font.name = "微软雅黑"
        style.font.size = Pt(10)
        style.font.color.rgb = RGBColor(0, 0, 0)
        fonts = style._element.get_or_add_rPr().get_or_add_rFonts()
        fonts.set(qn("w:eastAsia"), "微软雅黑")
        spec_columns = list((template_spec or {}).get("columns") or [])
        dynamic = len(spec_columns) >= 3 and (columns_mode == "auto" or columns_mode not in {"5col", "6col"})
        flag_zh = {"none": "无偏离", "positive": "正偏离", "negative": "负偏离", "pending_evidence": "待确认"}
        if dynamic:
            headers = [str(col.get("header") or f"列{idx + 1}") for idx, col in enumerate(spec_columns)]
            roles = [str(col.get("role") or "custom") for col in spec_columns]
            ordered = sorted(
                rows, key=lambda item: (str(item.get("product_group") or ""), int(item.get("display_order") or 0))
            )
        elif columns_mode == "6col":
            headers = ["序号", "招标条款路径", "招标要求", "投标文件章节及条款号", "我方应答", "偏离说明"]
            roles = ["seq", "clause_label", "tender_spec", "bid_section_ref", "bid_spec", "deviation_note"]
            ordered = list(rows)
        else:
            headers = ["序号", "招标条款路径", "招标要求", "我方应答", "偏离说明"]
            roles = ["seq", "clause_label", "tender_spec", "bid_spec", "deviation_note"]
            ordered = list(rows)

        def add_table(items: list[dict[str, Any]], table_title: str) -> None:
            document.add_heading(table_title + ("（工作版）" if profile == "working" else ""), level=1)
            table = document.add_table(rows=1, cols=len(headers))
            table.style = "Table Grid"
            for index, value in enumerate(headers):
                cell = table.rows[0].cells[index]
                cell.text = _sanitize_export_text(value)
                for run in cell.paragraphs[0].runs:
                    run.font.name = "微软雅黑"
                    run.font.size = Pt(10)
            seen_groups: set[str] = set()
            for offset, row in enumerate(items, start=1):
                group = _sanitize_export_text(row.get("product_group") or "")
                values: list[str] = []
                for role in roles:
                    if role == "seq":
                        value = str(row.get("display_no") or offset)
                    elif role == "clause_label":
                        value = f"{row.get('section_path') or ''} {row.get('original_marker') or ''}".strip()
                    elif role == "group_title":
                        if group and group not in seen_groups:
                            value = group
                            seen_groups.add(group)
                        else:
                            value = ""
                    elif role == "tender_spec":
                        value = str(row.get("requirement_text") or "")
                        if dynamic and group and group not in seen_groups and "group_title" not in roles:
                            value = f"【{group}】{value}"
                    elif role == "bid_section_ref":
                        value = str(row.get("bid_section_ref") or "")
                    elif role == "bid_spec":
                        value = str(row.get("response_text") or "")
                    elif role == "deviation_verdict":
                        value = flag_zh.get(str(row.get("deviation_flag") or ""), "")
                    elif role == "deviation_note":
                        note = flag_zh.get(str(row.get("deviation_flag") or ""), "")
                        if row.get("deviation_note"):
                            note = f"{note}（{row['deviation_note']}）" if note else str(row["deviation_note"])
                        value = note
                    elif role == "evidence_ref":
                        value = str(row.get("evidence_summary") or ("已附佐证" if row.get("vendor_anchors") else ""))
                    else:
                        value = str(row.get(headers[len(values)]) or "")
                    values.append(_sanitize_export_text(value))
                if dynamic and group:
                    seen_groups.add(group)
                cells = table.add_row().cells
                for index, role in enumerate(roles):
                    cell = cells[index]
                    if role == "bid_spec" and row.get("response_text"):
                        spans = row.get("rich_spans") or []
                        if not spans and isinstance(row.get("rich_spans_json"), str):
                            spans = json_load(row.get("rich_spans_json"), [])
                        if not spans:
                            spans = _build_rich_spans(
                                _sanitize_export_text(row.get("response_text") or ""),
                                quote=_sanitize_export_text(row.get("requirement_text") or ""),
                            )
                        paragraph = cell.paragraphs[0]
                        paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
                        for span in spans:
                            run = paragraph.add_run(_sanitize_export_text(span.get("text") or ""))
                            run.font.name = "微软雅黑"
                            run.font.size = Pt(10)
                            run.font.color.rgb = (
                                RGBColor(255, 0, 0) if str(span.get("color") or "") == "red" else RGBColor(0, 0, 0)
                            )
                    else:
                        cell.text = str(values[index])
                        for paragraph in cell.paragraphs:
                            paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
                            for run in paragraph.runs:
                                run.font.name = "微软雅黑"
                                run.font.size = Pt(10)
                                if row.get("readiness_color") == "red_pending" and role == "bid_spec":
                                    run.font.color.rgb = RGBColor(255, 0, 0)
            tr_pr = table.rows[0]._tr.get_or_add_trPr()
            if tr_pr.find(qn("w:tblHeader")) is None:
                tr_pr.append(OxmlElement("w:tblHeader"))
            if tr_pr.find(qn("w:cantSplit")) is None:
                tr_pr.append(OxmlElement("w:cantSplit"))

        if commercial is not None:
            add_table(ordered, "技术偏离表")
            from docx.enum.section import WD_SECTION

            document.add_section(WD_SECTION.NEW_PAGE)
            add_table(commercial, "商务偏离表")
        else:
            add_table(ordered, title or "偏离表")
        from core.services.workbench.artifacts import _apply_clean_core_properties

        _apply_clean_core_properties(document, title or "偏离表")
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()

    @classmethod
    def export_both_xlsx(
        cls,
        technical: list[dict[str, Any]],
        commercial: list[dict[str, Any]],
        *,
        profile: str = "working",
        columns_mode: str = "5col",
        template_spec: dict[str, Any] | None = None,
    ) -> bytes:
        import io
        from openpyxl import load_workbook

        first = load_workbook(
            io.BytesIO(
                cls.export_xlsx(technical, profile=profile, columns_mode=columns_mode, template_spec=template_spec)
            ),
            rich_text=True,
        )
        cast(Any, first.active).title = "技术偏离表"
        if "★▲佐证核对清单" in first.sheetnames:
            first.remove(first["★▲佐证核对清单"])
        _second_book = load_workbook(
            io.BytesIO(
                cls.export_xlsx(commercial, profile=profile, columns_mode=columns_mode, template_spec=template_spec)
            ),
            rich_text=True,
        )
        if "★▲佐证核对清单" in _second_book.sheetnames:
            _second_book.remove(_second_book["★▲佐证核对清单"])
        second = cast(Any, _second_book.active)
        from openpyxl.cell.rich_text import CellRichText

        target = first.create_sheet("商务偏离表")
        for row in second.iter_rows():
            for cell in row:
                target_cell = target.cell(row=cell.row, column=cell.column)
                if isinstance(cell.value, CellRichText):
                    # rich_text=True load keeps TextBlock/InlineFont runs; clone them so red/black spans survive copy.
                    target_cell.value = CellRichText(*cell.value)
                else:
                    target_cell.value = cell.value
                target_cell.data_type = cell.data_type
                target_cell.quotePrefix = bool(cell.quotePrefix)
                target_cell.number_format = "@" if cell.quotePrefix else cell.number_format
                target_cell.font = cell.font.copy()
                target_cell.fill = cell.fill.copy()
                target_cell.border = cell.border.copy()
                target_cell.alignment = cell.alignment.copy()
                target_cell.number_format = cell.number_format
        for index, dimension in second.row_dimensions.items():
            target.row_dimensions[index].height = dimension.height
        for index, dimension in second.column_dimensions.items():
            target.column_dimensions[index].width = dimension.width
        target.freeze_panes = second.freeze_panes
        from openpyxl.styles import Border, PatternFill, Side

        thin = Side(style="thin", color="000000")
        _append_evidence_checklist_sheet(
            first,
            [*technical, *commercial],
            border=Border(left=thin, right=thin, top=thin, bottom=thin),
            white=PatternFill("solid", fgColor="FFFFFF"),
            yellow=PatternFill("solid", fgColor="FFFFF280"),
        )
        from core.services.workbench.artifacts import _apply_clean_xlsx_properties

        _apply_clean_xlsx_properties(first, "偏离表")
        buffer = io.BytesIO()
        first.save(buffer)
        payload = buffer.getvalue()
        import zipfile

        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            for name in archive.namelist():
                if name.startswith("xl/worksheets/") and name.endswith(".xml") and b"<f" in archive.read(name):
                    raise InvalidInputError("偏离表导出含活动公式，已阻断", code="EXPORT_FORMULA_BLOCKED", field="file")
        return payload

    @staticmethod
    def export_legacy_xlsx(rows: list[dict[str, Any]], *, profile: str = "working") -> bytes:
        import io
        from openpyxl import Workbook
        from core.services.excel_export import safe_write, _style_sheet

        level_zh = {
            "star_disqualify": "★ 废标实质项",
            "triangle_key": "▲ 重点扣分项",
            "scoring": "评分 / 对标项",
            "normal": "普通技术指标",
        }
        verdict_zh = {
            "unfilled": "待补充",
            "no_deviation": "无偏离",
            "positive": "正偏离",
            "negative": "负偏离",
            "needs_review": "需人工核对",
        }
        workbook = Workbook()
        sheet = cast(Any, workbook.active)
        sheet.title = "技术偏离表"
        headers = ["条号", "条款档位", "招标原文", "当前应答", "判定", "偏差计数", "符合率"]
        for index, value in enumerate(headers, start=1):
            safe_write(sheet, f"{chr(64 + index)}4", value)
        for offset, row in enumerate(rows, start=5):
            safe_write(sheet, f"A{offset}", row.get("row_id"))
            safe_write(sheet, f"B{offset}", level_zh.get(str(row.get("importance_level") or ""), "普通技术指标"))
            safe_write(sheet, f"C{offset}", row.get("requirement_text"))
            safe_write(sheet, f"D{offset}", row.get("response_text"))
            safe_write(sheet, f"E{offset}", verdict_zh.get(str(row.get("verdict") or ""), "需人工核对"))
            safe_write(sheet, f"F{offset}", "1" if row.get("verdict") in {"negative", "unfilled"} else "0")
            safe_write(
                sheet,
                f"G{offset}",
                f'=IF(COUNT(F{offset}:F{offset})=0,"",1-SUM(F{offset}:F{offset})/COUNT(F{offset}:F{offset}))',
                allow_formula=True,
            )
        last = max(5, len(rows) + 4)
        safe_write(sheet, f"F{last + 1}", f'=IF(COUNT(F5:F{last})=0,"",SUM(F5:F{last}))', allow_formula=True)
        safe_write(
            sheet,
            f"G{last + 1}",
            f'=IF(COUNT(F5:F{last})=0,"",1-SUM(F5:F{last})/COUNT(F5:F{last}))',
            allow_formula=True,
        )
        _style_sheet(sheet)
        if profile == "working":
            safe_write(sheet, "A1", "工作稿，不可交标")
            sheet.merge_cells("A1:G2")
        from core.services.workbench.artifacts import _apply_clean_xlsx_properties

        _apply_clean_xlsx_properties(workbook, sheet.title)
        buffer = io.BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()
