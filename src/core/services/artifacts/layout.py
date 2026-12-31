"""Word outline, attached media and source mapping layout."""

from __future__ import annotations

import json
import re

from core.models import Scope
from core.services.document.outline_state import loads, render_outline_refs


_INTERNAL_MARKERS = re.compile(r"\[EVID-[A-Z0-9_-]+\]|〔\d+〕|【审校[^】]*】")


def _strip_internal(text: str) -> str:
    return _INTERNAL_MARKERS.sub("", text).strip()


def _apply_a4(document) -> None:
    from docx.shared import Mm

    for section in document.sections:
        section.page_width = Mm(210)
        section.page_height = Mm(297)


def _decorate_table(table, *, grey_header: bool = False) -> None:
    from core.services.docx_layout import decorate_table

    decorate_table(table, grey_header=grey_header)


class ArtifactLayout:
    def _build_source_mapping(self, *, scope: Scope, run_id: str, export_items: list, outline_rows: list, deviation_rows: list) -> bytes:
        from docx import Document

        doc = Document()
        doc.add_heading("参考资料对应说明（内部，不随正式正文提交）", level=0)
        doc.add_paragraph(f"项目：{scope.project_id} / 标包：{scope.lot_id}")
        doc.add_paragraph(f"运行：{run_id}")
        doc.add_paragraph("本说明由核心确定性生成，仅供内部审阅与来源核对。")
        table = doc.add_table(rows=1, cols=6)
        for index, header in enumerate(("对象", "条款/章节", "证据", "来源文档", "版本", "锚点")):
            table.rows[0].cells[index].text = header
        for row in export_items:
            body = json.loads(row["body_json"])
            ext = json.loads(row["ext_json"] or "{}")
            cells = table.add_row().cells
            values = (
                row["item_id"],
                str(body.get("req_id") or body.get("section_path") or ""),
                ",".join(str(item) for item in body.get("cited_evidence_ids", [])),
                str(row["source_doc_id"] or body.get("anchor", {}).get("source_doc_id", "")),
                str(body.get("anchor", {}).get("doc_version", "")),
                str(body.get("anchor", {}).get("page_or_section", ext.get("target_section_no", ""))),
            )
            for index, value in enumerate(values):
                cells[index].text = value
        for row in deviation_rows:
            source = loads(row["source_json"], {})
            grounding = loads(row["grounding_json"], {})
            cells = table.add_row().cells
            values = (
                row["row_id"], row["req_id"],
                ",".join(str(item) for item in grounding.get("cited_evidence_ids", [])),
                str(source.get("anchor", {}).get("source_doc_id", "")),
                str(source.get("anchor", {}).get("source_version", "")),
                str(source.get("anchor", {}).get("page_or_section", source.get("clause_no", ""))),
            )
            for index, value in enumerate(values):
                cells[index].text = value
        _decorate_table(table)
        _apply_a4(doc)
        from core.services.workbench.artifacts import serialize_generated_docx
        return serialize_generated_docx(doc)

    def _add_outline_card(
        self, document, row, all_rows, numbers, export_mode: str,
        media: list | None = None, media_receipts: list | None = None,
        conn=None, paths=None, scope=None,
    ) -> None:
        # Phase 2b: numbering comes from native Heading 1-4 styles; strip any
        # matching legacy number prefix from persisted titles without touching
        # product names or quoted source text.
        title = str(row["title"]).strip()
        prefix = str(numbers.get(row["section_id"], "")).strip()
        if prefix and title.startswith(prefix):
            title = title[len(prefix):].lstrip(" .、")
        heading = document.add_heading(title, level=1 if not row["parent_section_id"] else 2)
        titles = {card["section_id"]: card["title"] for card in all_rows if card["active"]}
        text = render_outline_refs(row["body_text"] or "", numbers, titles)
        if export_mode == "formal":
            text = _strip_internal(text)
        if text.strip():
            for paragraph in text.split("\n"):
                document.add_paragraph(paragraph)
        if media and media_receipts is not None and conn is not None and paths is not None and scope is not None:
            from core.services.media_layout import add_image_with_caption
            from core.services.document.media import load_media_attachment_bytes
            from core.services.docx_layout import clean_document_runs

            heading.paragraph_format.page_break_before = True
            heading.paragraph_format.keep_with_next = True
            for media_row in media:
                data = load_media_attachment_bytes(conn, paths, scope, media_row)
                receipt = add_image_with_caption(
                    document, data, str(media_row["caption"] or ""),
                )
                receipt.update({
                    "attachment_id": media_row["attachment_id"],
                    "attachment_revision": int(media_row["revision"]),
                    "section_id": media_row["section_id"],
                })
                media_receipts.append(receipt)
            clean_document_runs(document)
