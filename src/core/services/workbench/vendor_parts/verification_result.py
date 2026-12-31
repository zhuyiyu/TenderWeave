"""Vendor verification result normalization, commitment checks and receipt mapping."""

from __future__ import annotations

import re
from typing import Any

from core.contracts.workbench_documents import VendorVerifyResult, normalize_vendor_kind
from core.services.workbench.repository import WorkbenchRepository


class VendorVerificationResultMixin:
    repo: WorkbenchRepository
    _tender_page_for_requirement: Any

    def _finalize_verification_result(
        self,
        *,
        result: Any,
        row,
        text: str,
        letter_meta: Any,
        assigned_req_rows: list[Any],
        assignments: list[Any],
        visual_state: dict[str, Any] | None,
        state: dict[str, Any],
        page_count: int,
    ) -> dict[str, Any]:
        from core.contracts.workbench_documents import VendorIssue

        verification = (
            result.value
            if isinstance(result.value, VendorVerifyResult)
            else VendorVerifyResult.model_validate(result.value)
        )
        if verification.doc_kind == "authorization":
            unverified_meta = []
            if letter_meta.purchaser is None:
                verification.auth_check.addressee_ok = None
                unverified_meta.append("采购人")
            if letter_meta.project_name is None or letter_meta.project_code is None:
                verification.auth_check.project_ref_ok = None
                unverified_meta.append("项目名称或编号")
            if letter_meta.validity is None:
                verification.auth_check.validity_ok = None
                unverified_meta.append("投标有效期")
            if unverified_meta:
                verification.issues.append(
                    VendorIssue(
                        issue_type="tender_metadata_unverified",
                        page_ref=None,
                        detail="招标原件的" + "、".join(unverified_meta) + "未能证实，请人工核对。",
                    )
                )
                if verification.verdict == "qualified":
                    verification.verdict = "conditional"
        inspection_requirements = [
            item
            for item in assigned_req_rows
            if any(
                token in f"{item['title']} {item['source_quote']} {item['body_json']}".upper()
                for token in ("CNAS", "CMA", "检测报告", "官网截图")
            )
            and "或承诺函" not in f"{item['title']} {item['source_quote']}"
        ]
        commitment_file = (
            str(verification.doc_kind) == "service_commitment" or "承诺函" in f"{row['display_name']} {text[:4000]}"
        )
        if inspection_requirements and commitment_file:
            verification.commitment_substitute_blocked = True
            verification.verdict = "reject_rework"
            clauses = []
            for item in inspection_requirements:
                label = item["clause_label"] or item["title"] or "评分项"
                tender_page = self._tender_page_for_requirement(item["body_json"])
                reference = f"招标文件第{tender_page}页「{label}」" if tender_page else f"招标条款「{label}」"
                clauses.append(reference)
                detail = (
                    f"{reference}要求CNAS/CMA检测报告或官网截图，且未允许承诺函替代；"
                    "当前文件为自出承诺函，请补交可回查的原厂官网截图或检测机构报告。"
                )
                if not any(
                    issue.issue_type == "commitment_substitute" and issue.detail == detail
                    for issue in verification.issues
                ):
                    verification.issues.append(
                        VendorIssue(issue_type="commitment_substitute", page_ref=None, detail=detail)
                    )
            verification.rejection_message = (
                verification.rejection_message.strip()
                + "\n"
                + "；".join(clauses)
                + "：请补交CNAS/CMA检测报告或原厂官网截图，不得以自出承诺函替代。"
            ).strip()
        if page_count:
            for issue in verification.issues:
                if issue.page_ref is not None and int(issue.page_ref) > page_count:
                    issue.page_ref = None
            for mapped_item in verification.mapped_requirements:
                mapped_item.page_refs = [page for page in mapped_item.page_refs if 1 <= page <= page_count]
        if verification.commitment_substitute_blocked:
            verification.verdict = "reject_rework"
        if verification.auth_check.seal_ok is None and verification.auth_check.seal_and_date_ok is not None:
            verification.auth_check.seal_ok = verification.auth_check.seal_and_date_ok
        if verification.rejection_message:
            verification.rejection_message = re.sub(
                r"\b(?:REQ|DET|CP|SHA|FILE|VEN|BAT|DOC)[-_]?[A-Za-z0-9]+\b",
                "对应条款",
                verification.rejection_message,
            )
        if verification.verdict != "qualified" and not verification.rejection_message.strip():
            verification.rejection_message = (
                "请按招标条款补齐缺失页、有效签章与授权要素后重新提交；检测报告与官网截图不得以自出承诺函替代。"
            )
        visual_facts: list[dict[str, Any]] = []
        visual_log_ids: list[str] = list((visual_state or {}).get("invocation_log_ids") or [])
        assigned_requirement_ids = {str(item["req_id"]) for item in assigned_req_rows}
        for fact in getattr(verification, "verified_facts", []) or []:
            if not isinstance(fact, dict):
                continue
            req_id = str(fact.get("requirement_id") or "")
            if req_id and req_id not in assigned_requirement_ids:
                continue
            page = fact.get("page_ref")
            if (
                page is not None
                and visual_state
                and page not in set((visual_state.get("visual") or {}).get("page_refs", []))
            ):
                continue
            visual_facts.append(fact)
        if visual_state:
            visual_facts.extend(visual_state.get("verified_facts") or [])
            if visual_state.get("needs_manual_review"):
                reason = str(visual_state.get("reason_code") or "VISUAL_EVIDENCE_INCONCLUSIVE")
                message = str(visual_state.get("message") or "扫描件需人工核对页图后确认")
                if not any(issue.issue_type == "visual_review" for issue in verification.issues):
                    verification.issues.append(
                        VendorIssue(issue_type="visual_review", page_ref=None, detail=f"{reason}:{message}")
                    )
                if verification.verdict == "qualified":
                    verification.verdict = "conditional"
                if not verification.rejection_message.strip():
                    verification.rejection_message = message
        mapped = [
            {"requirement_id": item.requirement_id, "page_refs": item.page_refs, "coverage": item.coverage}
            for item in verification.mapped_requirements
        ]
        doc_kind_map = {
            "brochure": "brochure",
            "test_report": "test_report",
            "qualification": "qualification_cert",
            "authorization": "manufacturer_auth",
            "service_commitment": "vendor_service_commitment",
            "bom": "bom_config",
            "vendor_deviation": "deviation_table",
            "scoring_response": "other",
            "case_contract": "other",
            "other": "other",
        }
        material_kind = normalize_vendor_kind(doc_kind_map.get(str(verification.doc_kind), "other"), allow_none=False)
        state_file = {"qualified": "qualified", "conditional": "risk", "reject_rework": "returned"}[
            verification.verdict
        ]
        needs_manual_visual = bool((visual_state or {}).get("needs_manual_review"))
        if needs_manual_visual:
            state_file = "risk"
        from core.services.workbench.repository import valid_invocation_log_ids

        text_log_ids = list(getattr(result, "attempt_log_ids", ()) or [result.invocation.log_id])
        vendor_log_ids = valid_invocation_log_ids([*text_log_ids, *visual_log_ids])
        payload = {
            "verification": {
                "mode": "llm",
                "result": verification.model_dump(mode="json"),
                "baseline_revision": int(state["baseline_revision"]),
                "assignment_revision": int(state["assignment_revision"]),
                "invocation_log_ids": vendor_log_ids,
                "coverage_refs": [
                    {
                        "requirement": {
                            "req_id": item["requirement_id"],
                            "revision": next(
                                (
                                    int(assigned["requirement_revision"])
                                    for assigned in assignments
                                    if assigned["req_id"] == item["requirement_id"]
                                ),
                                1,
                            ),
                        },
                        "page_refs": item["page_refs"],
                        "anchors": [],
                        "coverage": item["coverage"],
                    }
                    for item in mapped
                ],
                "visual": (visual_state or {}).get("visual"),
                "verified_facts": visual_facts,
            },
            "preview_error": None,
        }

        return {
            "verification": verification,
            "mapped": mapped,
            "material_kind": material_kind,
            "state_file": state_file,
            "needs_manual_visual": needs_manual_visual,
            "visual_facts": visual_facts,
            "vendor_log_ids": vendor_log_ids,
            "payload": payload,
        }
