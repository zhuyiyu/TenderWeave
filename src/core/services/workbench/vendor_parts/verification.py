"""Vendor verify_file orchestration across early branches, result mapping and commit."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from core.errors import NotFoundError
from core.models import ActorContext, Scope
from core.services.core import CoreService
from core.services.settings import DEFAULT_CONTEXT_WINDOW
from core.services.workbench.repository import StaleRevisionError, WorkbenchRepository, json_dump
from core.services.workbench.vendor_parts.ocr_budget import (
    _vendor_verify_deadline_seconds,
    _visual_ocr_evidence,
    _visual_ocr_evidence_long,
)


class VendorVerificationMixin:
    core: CoreService
    repo: WorkbenchRepository
    _checklist_metadata: Any
    _tender_page_for_requirement: Any
    _vendor_visual_review: Any
    _verify_rule_fallback: Any
    _verify_visual_manual_review: Any
    _finalize_verification_result: Any
    _commit_verification: Any

    def verify_file(
        self,
        scope: Scope,
        actor: ActorContext,
        file_id: str,
        *,
        expected_file_revision: int | None = None,
        operation_key: str,
        allow_rule_fallback: bool = False,
        task_id: str | None = None,
        visual_budget: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from core.services.workbench.llm_client import CallContext, ChatMessage
        from core.contracts.workbench_documents import VendorVerifyResult

        with self.repo.open(scope, actor) as (paths, conn, _repo):
            row = conn.execute(
                "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND file_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, file_id),
            ).fetchone()
            if row is None:
                raise NotFoundError("回稿文件不存在", field="file_id")
            if expected_file_revision is not None and int(row["revision"]) != expected_file_revision:
                raise StaleRevisionError("回稿文件已更新，请刷新后重试")
            source_doc_id = row["source_doc_id"]
            vendor_row = conn.execute(
                "SELECT display_name FROM vendor_parties WHERE project_id=? AND lot_id=? AND vendor_id=?",
                (scope.project_id, scope.lot_id, row["vendor_id"]),
            ).fetchone()
            preview_row = (
                conn.execute(
                    "SELECT page_count FROM document_previews WHERE project_id=? AND lot_id=? AND preview_id=?",
                    (scope.project_id, scope.lot_id, row["preview_id"]),
                ).fetchone()
                if row["preview_id"]
                else None
            )
            state = self.repo.state(conn, scope)
            letter_meta = self._checklist_metadata(
                conn, paths, scope, baseline_revision=int(state["baseline_revision"])
            )
            assignments = conn.execute(
                "SELECT req_id,requirement_revision,owner,vendor_id FROM vendor_assignments_v11 "
                "WHERE project_id=? AND lot_id=? AND vendor_id=?",
                (scope.project_id, scope.lot_id, row["vendor_id"]),
            ).fetchall()
            assigned_req_rows = conn.execute(
                "SELECT a.req_id,a.requirement_revision,r.title,r.clause_label,r.source_quote,r.source_doc_id,"
                "r.source_version,r.source_sha256,r.body_json FROM vendor_assignments_v11 a "
                "JOIN v11_requirements r ON r.project_id=a.project_id AND r.lot_id=a.lot_id "
                "AND r.req_id=a.req_id AND r.revision=a.requirement_revision AND r.is_current=1 "
                "WHERE a.project_id=? AND a.lot_id=? AND a.vendor_id=? ORDER BY a.req_id",
                (scope.project_id, scope.lot_id, row["vendor_id"]),
            ).fetchall()
            other_files = conn.execute(
                "SELECT display_name,material_kind,state,risk_summary FROM vendor_files_v11 "
                "WHERE project_id=? AND lot_id=? AND vendor_id=? AND state!='superseded' AND file_id!=? "
                "ORDER BY created_at DESC LIMIT 8",
                (scope.project_id, scope.lot_id, row["vendor_id"], file_id),
            ).fetchall()
            conn.execute(
                "SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=?",
                (scope.project_id, scope.lot_id, source_doc_id),
            ).fetchone()
        data = b""
        if source_doc_id:
            try:
                from core.services.document.outline_state import read_registered_source_bytes

                with self.repo.open(scope, actor) as (paths, conn, _repo):
                    data = read_registered_source_bytes(conn, paths, scope, source_doc_id)
            except Exception:
                data = b""
        parsed_units_count = 0
        page_texts: dict[int, str] = {}
        try:
            parsed = self.core.parser.parse(
                row["display_name"],
                data,
                isolate=True,
                sanitize_active_content=True,
                max_bytes=self.core.settings.hard_limits()["large_upload_bytes"],
            )
            parsed_units_count = len(parsed.units)
            text = "\n".join(unit.raw_text for unit in parsed.units)
            text_pages = "\n".join(
                f"[page={getattr(unit, 'page_or_section', index + 1)}] {unit.raw_text}"
                for index, unit in enumerate(parsed.units)
            )
            for index, unit in enumerate(parsed.units, start=1):
                section = str(getattr(unit, "page_or_section", "") or "")
                page_match = re.search(r"第\s*(\d+)\s*页|\bpage\s*[:=#]?\s*(\d+)\b", section, re.I)
                pno = int(page_match.group(1) or page_match.group(2)) if page_match else index
                page_texts[pno] = page_texts.get(pno, "") + str(unit.raw_text or "")
        except Exception:
            text = ""
            text_pages = ""
        req_payload = []
        for item in assigned_req_rows:
            req_payload.append(
                {
                    "req_id": item["req_id"],
                    "requirement_revision": int(item["requirement_revision"]),
                    "title": item["title"],
                    "clause_label": item["clause_label"],
                    "source_quote": (item["source_quote"] or "")[:1600],
                    "tender_page": self._tender_page_for_requirement(item["body_json"]),
                }
            )
        req_payload.sort(key=lambda item: str(item["req_id"]))
        req_text = json_dump(req_payload)
        vendor_name = vendor_row["display_name"] if vendor_row is not None else ""
        page_count = int(preview_row["page_count"]) if preview_row is not None else 0
        effective_scan_pages = page_count or (parsed_units_count if data.startswith(b"%PDF-") else 0)
        is_image_file = Path(str(row["display_name"] or "")).suffix.lower() in {
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
            ".bmp",
            ".tif",
            ".tiff",
        }
        if data.startswith(b"%PDF-"):
            total_pdf_pages = max(effective_scan_pages, max(page_texts.keys(), default=0), 1)
            scanned_pages = [
                p for p in range(1, total_pdf_pages + 1) if len(re.sub(r"\s+", "", page_texts.get(p, ""))) < 40
            ]
        elif is_image_file:
            scanned_pages = [1]
        else:
            scanned_pages = []
        tender_meta = {
            "project_name": letter_meta.project_name.value if letter_meta.project_name else None,
            "project_code": letter_meta.project_code.value if letter_meta.project_code else None,
            "bid_validity_days": letter_meta.validity.value if letter_meta.validity else None,
            "addressee": letter_meta.purchaser.value if letter_meta.purchaser else None,
            "conflicted_fields": sorted(letter_meta.conflicted_fields),
        }
        related_summary = [
            {"filename": item["display_name"], "material_kind": item["material_kind"], "state": item["state"]}
            for item in other_files
        ]
        if allow_rule_fallback:
            return self._verify_rule_fallback(
                scope,
                actor,
                row,
                file_id=file_id,
                effective_scan_pages=effective_scan_pages,
                operation_key=operation_key,
                state=state,
            )

        visual_state = self._vendor_visual_review(
            scope,
            actor,
            row,
            data,
            text=text,
            page_count=effective_scan_pages,
            scanned_pages=scanned_pages,
            operation_key=operation_key,
            task_id=task_id,
            visual_budget=visual_budget,
        )
        visual_evidence = _visual_ocr_evidence(visual_state)
        visual_page_count = len(((visual_state or {}).get("visual") or {}).get("scanned_pages") or [])
        if (
            visual_state is not None
            and not visual_state.get("needs_manual_review")
            and (len(scanned_pages) > 24 or (not visual_evidence and visual_page_count <= 24))
        ):
            visual_evidence = _visual_ocr_evidence_long(visual_state)
        if visual_state is not None and not visual_evidence:
            return self._verify_visual_manual_review(
                scope,
                actor,
                row,
                file_id=file_id,
                task_id=task_id,
                operation_key=operation_key,
                visual_state=visual_state,
                state=state,
            )

        from xml.sax.saxutils import escape

        prior_visual_logs: list[str] = list((visual_state or {}).get("invocation_log_ids") or [])
        try:
            verify_model = self.core.settings.resolve_workbench_model("vendor_verify", purpose="regular")
            verify_window = int(getattr(verify_model, "context_window", 0) or DEFAULT_CONTEXT_WINDOW)
        except Exception:
            verify_window = DEFAULT_CONTEXT_WINDOW
        # V1.4 REQ-03: no fixed 16K character cut.  Budget the evidence by the
        # real provider window (~1.8 chars/token) minus the assigned clauses.
        text_budget = max(16_000, int(verify_window * 1.8) - len(req_text))
        try:
            result = self.core.workbench.llm.chat_json_sync(
                "vendor_verify",
                [
                    ChatMessage(
                        "system",
                        "[SYSTEM_PREAMBLE_ICT_BIDDING] 仅依据回稿正文/视觉OCR页与分派招标条款核验；"
                        "彩页“支持”不等于BOM实配；评分表未写明“或承诺函”时，自出承诺函替代CNAS/CMA/官网截图一票否决。"
                        "必须按输入req_id输出mapped_requirements（含page_refs/coverage）、bom_mismatch_findings、"
                        "auth_check（采购人、项目编号、有效期、被授权人、签章落款）、commitment_substitute_blocked、"
                        "issues（含page_ref）及带招标条款号的纯中文rejection_message。"
                        "return_message 与 issues 只能描述 <CURRENT_FILE> 自身的问题，严禁把 <OTHER_VENDOR_FILES_SUMMARY> 中其他文件的问题写进当前文件；"
                        "引用招标页码必须以 tender_page 为准，tender_page 为 null 时不得编造页码。只输出严格 JSON。",
                    ),
                    ChatMessage(
                        "user",
                        f"<TENDER_META>{escape(json_dump(tender_meta))}</TENDER_META>\n"
                        f"<ASSIGNED_REQUIREMENTS>{escape(req_text)}</ASSIGNED_REQUIREMENTS>\n"
                        f"<VENDOR_NAME>{escape(vendor_name)}</VENDOR_NAME>\n"
                        f"<CURRENT_FILE filename='{escape(row['display_name'], {"'": '&apos;', '"': '&quot;'})}' page_count='{page_count}'>"
                        f"{escape(text_pages[:text_budget])}</CURRENT_FILE>\n"
                        f"<VISUAL_OCR_EVIDENCE>{escape(visual_evidence)}</VISUAL_OCR_EVIDENCE>\n"
                        f"<OTHER_VENDOR_FILES_SUMMARY>{escape(json_dump(related_summary))}</OTHER_VENDOR_FILES_SUMMARY>",
                    ),
                ],
                VendorVerifyResult,
                context=CallContext(
                    scope,
                    actor,
                    operation_key,
                    task_id=task_id,
                    purpose="regular",
                    thinking="none",
                    task_call_kind="vendor_verify",
                    file_id=file_id,
                    deadline_monotonic=time.monotonic() + _vendor_verify_deadline_seconds(),
                ),
                max_output_tokens=None,
            )
        except Exception as exc:
            from core.errors import DomainError
            from core.services.workbench.repository import valid_invocation_log_ids

            merged_logs = valid_invocation_log_ids(
                [
                    *prior_visual_logs,
                    *((getattr(exc, "details", None) or {}).get("invocation_log_ids") or []),
                ]
            )
            if isinstance(exc, DomainError) and merged_logs:
                exc.details = {**(exc.details or {}), "invocation_log_ids": merged_logs}
            raise

        final = self._finalize_verification_result(
            result=result,
            row=row,
            text=text,
            letter_meta=letter_meta,
            assigned_req_rows=assigned_req_rows,
            assignments=assignments,
            visual_state=visual_state,
            state=state,
            page_count=page_count,
        )
        return self._commit_verification(
            scope,
            actor,
            row,
            file_id=file_id,
            task_id=task_id,
            operation_key=operation_key,
            state=state,
            verification=final["verification"],
            mapped=final["mapped"],
            material_kind=final["material_kind"],
            state_file=final["state_file"],
            needs_manual_visual=final["needs_manual_visual"],
            visual_state=visual_state,
            visual_facts=final["visual_facts"],
            vendor_log_ids=final["vendor_log_ids"],
            payload=final["payload"],
            page_count=page_count,
        )
