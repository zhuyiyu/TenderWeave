"""Read-only working document, original source and artifact projections."""

from __future__ import annotations

import io
import re
from typing import Any

from core.errors import (
    ActiveContentBlockedError,
    InvalidInputError,
    InvalidStateError,
    StaleSourceVersionError,
)
from core.models import ActorContext, Scope
from core.contracts.working_document import WorkingBlock, WorkingDocumentIR
from core.services.artifacts.gates import _internal_artifact_ids
from core.services.common import load_repo
from core.services.document.outline_state import (
    read_registered_source_bytes,
    current_outline_cards,
    lot_state,
    loads,
    parse_outline_refs,
    section_numbers,
)
from core.services.document.docx_safety import _safe_docx
from core.services.document.state import _HIGH_RISK, _state_row, _mark_view


_INTERNAL = re.compile(r"\[EVID-[A-Z0-9_-]+\]|〔\d+〕|【审校[^】]*】")


_EVIDENCE = re.compile(r"\[(EVID-[A-Z0-9_-]+)\]")


_PLACEHOLDER = re.compile(r"【待填写：[^】]*】")


_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


_EDITABLE_REGISTER = {"technical": "technical_prose", "commercial": "bidder_response",
                      "technical_prose": "technical_prose", "bidder_response": "bidder_response"}


def _document_spans(text: str, numbers: dict[str, str], titles: dict[str, str]) -> list[dict[str, Any]]:
    spans = []
    offset = 0
    for ref in parse_outline_refs(text):
        start, end = ref["char_start"], ref["char_end"]
        if start > offset:
            spans.append({"kind": "text", "text": text[offset:start]})
        section = ref["target_section_id"]
        number, title = numbers.get(section), titles.get(section)
        value = {"number": number, "title": title, "full": f"{number} {title}"}[ref["mode"]]
        spans.append({"kind": "section_ref", "section_id": section, "token": ref["token"],
                      "display_text": value if number and title else ref["token"],
                      "status": "resolved" if number and title else "broken"})
        offset = end
    if offset < len(text):
        spans.append({"kind": "text", "text": text[offset:]})
    return spans


def _readonly_docx_blocks(data: bytes, document_id: str, prefix: str, locator: dict[str, Any]) -> list[WorkingBlock]:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    _safe_docx(data)
    try:
        document = Document(io.BytesIO(data))
    except (ValueError, KeyError, OSError) as exc:
        raise ActiveContentBlockedError("DOCX 部件无法读取") from exc
    permissions = {"can_mark": True, "can_edit": False, "can_assist": False, "readonly_reason": "登记文档只读"}
    blocks = []
    for index, node in enumerate(document.iter_inner_content()):
        block_id = f"{prefix}-{document_id}-{index}"
        position = {**locator, "node_index": index}
        if isinstance(node, Paragraph) and node.text.strip():
            blocks.append(WorkingBlock(block_id=block_id, block_kind="paragraph", paragraph_id=block_id,
                                       paragraph_index=index, content_revision=1, text=node.text,
                                       permissions=permissions, locator=position))
        elif isinstance(node, Table):
            cells = [{"row_index": y, "col_index": x, "text": cell.text, "is_protected_column": True}
                     for y, row in enumerate(node.rows) for x, cell in enumerate(row.cells)]
            blocks.append(WorkingBlock(block_id=block_id, block_kind="table", paragraph_index=index, content_revision=1,
                                       text=" | ".join(cell["text"] for cell in cells), cells=cells,
                                       permissions=permissions, locator=position))
    return blocks


class DocumentProjection:
    def build(self, scope: Scope, actor: ActorContext, *, mode: str = "review_draft") -> WorkingDocumentIR:
        if mode not in {"review_draft", "formal"}:
            raise InvalidInputError("mode 必须是 review_draft 或 formal", field="mode")
        self.access.authorize(actor, scope, "lot.read")
        can_read_artifacts = self.access.allowed(actor, scope, "artifact.read")
        can_mutate = self.access.allowed(actor, scope, "lot.mutate")
        can_mark = can_mutate or self.access.allowed(actor, scope, "workflow.review")
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            doc = self._build(conn, repo, scope, mode=mode)
            internal_ids = _internal_artifact_ids(conn, scope) if can_read_artifacts and not can_mutate else set()
            doc.marks = [mark for mark in doc.marks if mark.document_kind != "artifact"
                         or (can_read_artifacts and mark.document_id not in internal_ids)]
            if not can_mark:
                for mark in doc.marks:
                    mark.can_resolve = mark.can_dismiss = mark.can_edit_note = False
            for block in doc.blocks:
                permissions = [block.permissions, *(cell["permissions"] for cell in block.cells or () if "permissions" in cell)]
                for permission in permissions:
                    if not can_mark or mode == "formal":
                        permission["can_mark"] = False
                    if not can_mutate or mode == "formal":
                        permission.update(can_edit=False, can_assist=False)
            return doc
        finally:
            conn.close()

    def _build(self, conn, repo, scope: Scope, *, mode: str = "review_draft") -> WorkingDocumentIR:
        project = repo.get_project()
        lot = lot_state(conn, scope)
        cards = current_outline_cards(conn, scope)
        numbers = section_numbers(cards)
        titles = {card["section_id"]: card["title"] for card in cards if card["active"]}
        blocks: list[WorkingBlock] = []
        index = 0
        bound_reqs: set[str] = set()
        for card in cards:
            if not card["active"]:
                continue
            heading_id = f"HEAD-{card['section_id']}"
            blocks.append(WorkingBlock(
                block_id=heading_id, block_kind="heading", content_revision=max(1, int(card["revision"])),
                paragraph_index=index, text=f"{numbers.get(card['section_id'], '')} {card['title']}".strip(),
                depth=1 if not card["parent_section_id"] else 2,
                section_id=card["section_id"], section_no=numbers.get(card["section_id"]),
                target={"target_kind": "outline_card", "target_id": card["section_id"],
                        "target_revision": int(card["revision"]), "body_revision": int(card["body_revision"]),
                        "field": "body_text"},
                permissions={"can_mark": True, "can_edit": False, "can_assist": False,
                             "readonly_reason": "章节标题不可编辑或辅助"},
                locator={"section_id": card["section_id"]},
            ))
            index += 1
            body = str(card["body_text"] or "")
            if mode == "formal":
                body = _INTERNAL.sub("", body)
            if body.strip():
                pid = f"PARA-{card['section_id']}"
                blocks.append(WorkingBlock(
                    block_id=pid, block_kind="paragraph", content_revision=max(1, int(card["body_revision"])),
                    paragraph_id=pid, paragraph_index=index, text=body,
                    section_id=card["section_id"], section_no=numbers.get(card["section_id"]),
                    target={"target_kind": "outline_card", "target_id": card["section_id"],
                            "target_revision": int(card["revision"]), "body_revision": int(card["body_revision"]),
                            "field": "body_text", "writing_register": _EDITABLE_REGISTER.get(card["writing_register"])},
                    permissions={"can_mark": True, "can_edit": card["writing_register"] != "verbatim_source",
                                 "can_assist": card["writing_register"] != "verbatim_source"},
                    writing_register=_EDITABLE_REGISTER.get(card["writing_register"]),
                    spans=_document_spans(body, numbers, titles),
                    locator={"section_id": card["section_id"]},
                ))
                index += 1
            bound_reqs.update(str(item) for item in loads(card["ledger_bindings_json"], []))
        drafts = repo.current_items(scope, item_kind="draft")
        for draft in drafts:
            body = loads(draft["body_json"], {})
            req_id = str(body.get("req_id") or "")
            if req_id in bound_reqs:
                continue
            text = str(body.get("response_text") or "")
            if mode == "formal":
                text = _INTERNAL.sub("", text)
            if not text.strip():
                continue
            pid = f"PARA-{draft['item_id']}"
            register = _EDITABLE_REGISTER.get(body.get("writing_register", "technical_prose"))
            editable = draft["status"] != "approved" and register is not None
            blocks.append(WorkingBlock(
                block_id=pid, block_kind="paragraph", content_revision=max(1, int(draft["revision"])),
                paragraph_id=pid, paragraph_index=index, text=text,
                target={"target_kind": "draft", "target_id": draft["item_id"],
                        "target_revision": int(draft["revision"]), "field": "response_text",
                        "writing_register": register},
                permissions={"can_mark": True, "can_edit": editable, "can_assist": editable},
                writing_register=register, spans=_document_spans(text, numbers, titles),
                locator={"draft_id": draft["item_id"], "req_id": req_id},
            ))
            index += 1
        deviations = conn.execute(
            """SELECT * FROM deviation_rows WHERE project_id=? AND lot_id=? AND is_current=1
               ORDER BY template_id,template_revision,row_ordinal""",
            (scope.project_id, scope.lot_id),
        ).fetchall()
        for row in deviations:
            source = loads(row["source_json"], {})
            response = loads(row["response_json"], {})
            owner_revision = int(row["revision"])
            text = str(response.get("bidder_response_text") or "")
            if mode == "formal":
                text = _INTERNAL.sub("", text)
            editable = mode == "review_draft" and row["review_state"] != "disposed"
            target = {"target_kind": "deviation_row", "target_id": row["row_id"],
                      "target_revision": owner_revision, "field": "bidder_response_text", "writing_register": "bidder_response"}
            pid = f"PARA-{row['row_id']}"
            locator = {"row_id": row["row_id"], "req_id": row["req_id"], "paragraph_id": pid}
            cell = WorkingBlock(
                block_id=pid, block_kind="table_cell", paragraph_id=pid, paragraph_index=index + 1,
                content_revision=owner_revision, text=text, target=target, writing_register="bidder_response",
                permissions={"can_mark": True, "can_edit": editable, "can_assist": editable and bool(text.strip()),
                             "readonly_reason": "留白格仅可人工填写" if editable and not text.strip() else None},
                locator=locator, spans=_document_spans(text, numbers, titles),
            )
            cells = [
                {"col_index": 0, "text": str(source.get("clause_no") or row["req_id"]), "is_protected_column": True},
                {"col_index": 1, "text": str(source.get("requirement_text") or ""), "is_protected_column": True},
                {**cell.model_dump(mode="json"), "col_index": 2, "is_protected_column": False,
                 "intentionally_blank": not bool(text.strip())},
            ]
            blocks.append(WorkingBlock(
                block_id=f"TBL-{row['row_id']}", block_kind="table", content_revision=owner_revision,
                paragraph_index=index, text=" | ".join(str(c["text"]) for c in cells), target=target,
                permissions={"can_mark": True, "can_edit": False, "can_assist": False}, cells=cells, locator=locator,
            ))
            index += 2
        state = _state_row(conn, scope)
        document_revision = int(state["document_revision"]) if state else 1
        marks_revision = int(state["marks_revision"]) if state else 1
        current_by_para = {b.paragraph_id or b.block_id: b.content_revision for b in blocks}
        current_by_para.update({cell["block_id"]: cell["content_revision"] for block in blocks
                                for cell in block.cells or () if "block_id" in cell})
        mark_rows = conn.execute(
            "SELECT * FROM document_marks WHERE project_id=? AND lot_id=? ORDER BY created_at,mark_id",
            (scope.project_id, scope.lot_id),
        ).fetchall()
        marks = [
            _mark_view(row, current_by_para.get(row["paragraph_id"]) if row["document_kind"] == "working"
                       else int(row["content_revision"]))
            for row in mark_rows
        ]
        high = sum(1 for mark in marks if mark.effective_state in {"open", "needs_recheck"}
                   and mark.mark_type in _HIGH_RISK)
        assists = conn.execute(
            """SELECT * FROM document_assists WHERE project_id=? AND lot_id=?
               AND state='pending_review' ORDER BY updated_at DESC,assist_id""",
            (scope.project_id, scope.lot_id),
        ).fetchall()
        placeholders = sum(len(_PLACEHOLDER.findall(b.text)) for b in blocks)
        broken_refs = sum(span.get("status") == "broken" for block in blocks
                          for span in [*block.spans, *(span for cell in block.cells or () for span in cell.get("spans", []))])
        export_readiness = {
            "can_release": mode == "formal" and high == 0 and placeholders == 0 and broken_refs == 0,
            "blockers": ([{"code": "OPEN_HIGH_RISK_MARKS", "count": high}] if high else [])
                        + ([{"code": "UNRESOLVED_PLACEHOLDER", "count": placeholders}] if placeholders else [])
                        + ([{"code": "BROKEN_SECTION_CROSS_REF", "count": broken_refs}] if broken_refs else []),
            "warnings": [],
            "marks_review": {"open_high_risk": high, "marks_revision": marks_revision},
        }
        from core.services.document.media import latest_media_attachments

        media = [
            {
                "attachment_id": row["attachment_id"], "revision": int(row["revision"]),
                "section_id": row["section_id"], "source_doc_id": row["source_doc_id"],
                "physical_pages": loads(row["physical_pages_json"], []),
                "position": int(row["position"]), "caption": row["caption"],
                "state": row["state"],
            }
            for row in latest_media_attachments(conn, scope)
            if row["state"] != "rejected"
            and (mode == "review_draft" or row["state"] == "confirmed")
        ]
        return WorkingDocumentIR(
            scope=scope, document_kind="working", document_id="working",
            document_revision=document_revision, marks_revision=marks_revision,
            outline_revision=int(lot["outline_revision"]), mode=mode,
            pack_id=project["pack_id"], pack_version=project["pack_version"],
            blocks=blocks, marks=marks if mode == "review_draft" else [], media=media,
            pending_assists=[] if mode == "formal" else [
                {"assist_id": row["assist_id"], "task_id": row["task_id"], "state": row["state"],
                 "revision": int(row["revision"])} for row in assists
            ],
            open_high_risk_marks_count=high,
            checks={"current": True, "pending": False, "findings": []},
            export_readiness=export_readiness,
        )

    def build_source(self, scope: Scope, source_doc_id: str, actor: ActorContext, *,
                     source_version: str | None = None) -> WorkingDocumentIR:
        self.access.authorize(actor, scope, "lot.read")
        can_mark = self.access.allowed(actor, scope, "lot.mutate") or self.access.allowed(actor, scope, "workflow.review")
        paths, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            source = repo.get_source(scope, source_doc_id)
            if source_version is not None and source_version != source["version_label"]:
                raise StaleSourceVersionError("登记原件版本已变化", field="source_version")
            units = repo.get_units(scope, source_doc_id)
            locator = {"source_doc_id": source_doc_id, "source_version": source["version_label"], "sha256": source["sha256"]}
            lot = lot_state(conn, scope)
            blocks = []
            for index, unit in enumerate(units):
                pid = f"SRC-{source_doc_id}-{int(unit['unit_id'])}"
                blocks.append(WorkingBlock(
                    block_id=pid, block_kind="paragraph", content_revision=max(1, int(unit["ordinal"])),
                    paragraph_id=pid, paragraph_index=index, text=unit["raw_text"],
                    permissions={"can_mark": True, "can_edit": False, "can_assist": False,
                                 "readonly_reason": "登记原件只读"},
                    locator={**locator, "unit_id": int(unit["unit_id"]),
                             "page_or_section": unit["page_or_section"]},
                ))
            if str(source["relative_path"]).lower().endswith(".docx"):
                blocks = _readonly_docx_blocks(read_registered_source_bytes(conn, paths, scope, source_doc_id),
                                               source_doc_id, "DOCX", locator)
            if not can_mark:
                for block in blocks:
                    block.permissions["can_mark"] = False
            return WorkingDocumentIR(
                scope=scope, document_kind="source", document_id=source_doc_id,
                source_version=source["version_label"], sha256=source["sha256"], readonly_reason="登记原件只读",
                document_revision=1, marks_revision=1, outline_revision=int(lot["outline_revision"]),
                mode="review_draft", pack_id=repo.get_project()["pack_id"],
                pack_version=repo.get_project()["pack_version"], blocks=blocks,
                checks={"current": True, "pending": False, "findings": []},
                export_readiness={"can_release": False, "blockers": [{"code": "READONLY_SOURCE"}], "warnings": []},
            )
        finally:
            conn.close()

    def build_artifact(self, scope: Scope, artifact_id: str, actor: ActorContext) -> WorkingDocumentIR:
        if self.artifacts is None:
            raise InvalidStateError("产物预览服务未配置")
        self.access.authorize(actor, scope, "lot.read")
        self.artifacts.authorize_read(scope, artifact_id, actor)
        can_mark = self.access.allowed(actor, scope, "lot.mutate") or self.access.allowed(actor, scope, "workflow.review")
        artifact = self.artifacts.get_artifact(scope, artifact_id, actor)
        if artifact.content_type != _DOCX_MIME:
            raise InvalidInputError("仅支持 DOCX 产物预览", field="artifact_id")
        data = self.artifacts.read_artifact(scope, artifact_id, actor)
        blocks = _readonly_docx_blocks(data, artifact_id, "ART", {"artifact_id": artifact_id, "sha256": artifact.sha256})
        if not can_mark:
            for block in blocks:
                block.permissions["can_mark"] = False
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            lot = lot_state(conn, scope)
            project = repo.get_project()
        finally:
            conn.close()
        return WorkingDocumentIR(
            scope=scope, document_kind="artifact", document_id=artifact_id,
            source_run_id=artifact.source_run_id, sha256=artifact.sha256, readonly_reason="已发布产物只读",
            document_revision=1, marks_revision=1, outline_revision=int(lot["outline_revision"]),
            mode="review_draft", pack_id=project["pack_id"], pack_version=project["pack_version"],
            blocks=blocks, checks={"current": True, "pending": False, "findings": []},
            export_readiness={"can_release": False, "blockers": [{"code": "READONLY_ARTIFACT"}], "warnings": []},
        )
