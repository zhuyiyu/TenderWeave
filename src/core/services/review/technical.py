"""External review, whole-bid assembly and persisted review snapshots."""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

from core.errors import InvalidInputError, InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.contracts.lot_documents import ExternalReviewBody, WholeBidQaBody
from core.services.common import load_repo, request_digest
from core.services.context_assembly import assemble_context_bundle, bundle_to_prompt_payload
from core.storage.business import read_assembly_review_payload
from core.storage.db import ProjectPaths, transaction, utc_now
from core.storage.text import normalize_for_match
from core.services.materials.state import RULES_VERSION, _new_id, _loads


def _pending_ocr(conn, scope: Scope) -> list[Any]:
    return conn.execute(
        """SELECT u.source_doc_id,u.physical_page_no,u.ocr_unverified,u.review_state
           FROM phase2b_ocr_units u
           WHERE u.project_id=? AND u.lot_id=? AND u.review_state='pending'
             AND u.revision=(SELECT MAX(v.revision) FROM phase2b_ocr_units v
                             WHERE v.project_id=u.project_id AND v.lot_id=u.lot_id
                               AND v.ocr_unit_id=u.ocr_unit_id)
           ORDER BY u.source_doc_id,u.physical_page_no,u.reading_order,u.ocr_unit_id""",
        (scope.project_id, scope.lot_id),
    ).fetchall()


class TechnicalReview:
    def _auxiliary_review_context(
        self,
        conn,
        scope: Scope,
        actor: ActorContext,
        *,
        query: str,
        operation_id: str | None,
        source_doc_id: str | None = None,
    ) -> dict[str, Any]:
        """Auxiliary review context via ContextAssembler (never grants pass/evidence authority)."""
        try:
            bundle = assemble_context_bundle(
                conn,
                scope,
                actor,
                purpose="review_qa",
                query=query[:600] or "外部直检 全本总检 质保 交付 偏离",
                source_roles=("addendum", "procurement", "response"),
                settings=getattr(self, "settings", None),
                active_version_only=True,
                max_chars=12000,
                include_reference=False,
                include_unverified_ocr=False,
                source_doc_id=source_doc_id,
                operation_id=operation_id,
            )
            payload = bundle_to_prompt_payload(bundle, strip_reference=True)
            return {
                "retrieval_receipt": payload["receipt"],
                "review_context_anchors": payload["anchors"],
            }
        except Exception:
            return {
                "retrieval_receipt": {"mode": "unavailable", "grants_evidence_authority": False},
                "review_context_anchors": [],
            }

    def external_technical_review(
        self, scope: Scope, body: ExternalReviewBody, actor: ActorContext,
    ) -> dict[str, Any]:
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            try:
                source = repo.get_source(scope, body.source_doc_id)
                units = repo.get_units(scope, body.source_doc_id)
            except Exception:
                source, units = None, []
            text = "\n".join(str(unit["raw_text"]) for unit in units)
            normalized_text = normalize_for_match(text)
            requirements = self._requirements(conn, scope)
            ledger_ready = bool(requirements) and source is not None
            coverage_rows = []
            gates = []
            category_counts: dict[str, dict[str, int]] = {}
            heading_only = 0
            for row in requirements:
                item = _loads(row["body_json"]) or {}
                quote = str((item.get("anchor") or {}).get("source_quote") or "")
                matched = bool(quote) and normalize_for_match(quote) in normalized_text
                category = str((item.get("categories") or ["technical"])[0])
                bucket = category_counts.setdefault(
                    category, {"eligible": 0, "covered": 0, "missing": 0, "undetermined": 0}
                )
                bucket["eligible"] += 1
                bucket["covered" if matched else "missing"] += 1
                coverage_rows.append({"category": category, "covered": matched, "heading_only_count": 0})
                if category in {"mandatory_star", "disqualifying"}:
                    gates.append({
                        "req_id": row["item_id"],
                        "response_present": matched,
                        "evidence_location": bool((item.get("anchor") or {}).get("page_or_section")) if matched else None,
                    })
            if not units:
                heading_only = 0
            ocr_rows = _pending_ocr(conn, scope)
            embedded_scan_unverified = (not units) or bool(ocr_rows)
            observations = {
                "review_kind": "external_technical_review",
                "ledger_ready": ledger_ready,
                "coverage": coverage_rows,
                "coverage_counts": category_counts,
                "heading_only_count": heading_only,
                "threshold_gates": gates,
                "embedded_scans_ocr_disabled": embedded_scan_unverified,
                "unverified_pages": [
                    {"source_doc_id": row["source_doc_id"], "page_no": int(row["physical_page_no"]),
                     "ocr_unverified": bool(row["ocr_unverified"]), "review_state": row["review_state"]}
                    for row in ocr_rows
                ],
                "report_text": "",
            }
            findings = self._review_rules().review_technical(observations)
            aux_ctx = self._auxiliary_review_context(
                conn,
                scope,
                actor,
                query=" ".join(
                    str(_loads(r["body_json"]).get("title") or r["item_id"])
                    for r in requirements[:12]
                    if _loads(r["body_json"])
                ) or "外部技术标直检 偏离 资质 质保",
                operation_id=body.operation_key,
                source_doc_id=body.source_doc_id,
            )
            report = self._persist_review(
                conn, repo, scope, actor, "external_technical_review", body.operation_key,
                observations, findings,
                extra={"source_doc_id": body.source_doc_id, "source_sha256": body.source_sha256,
                       "coverage_counts": category_counts, **aux_ctx},
            )
            return report
        finally:
            conn.close()

    def whole_bid_assembly_qa(
        self, scope: Scope, body: WholeBidQaBody, actor: ActorContext,
    ) -> dict[str, Any]:
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            cleanliness: list[dict[str, Any]] = []
            cross_doc_conflicts: list[dict[str, Any]] = []
            checked_artifact: dict[str, Any] = {}
            if body.artifact_id:
                if self.artifacts is None:
                    raise InvalidStateError("产物读取服务未配置", field="artifact_id")
                artifact_row = conn.execute(
                    """SELECT * FROM artifacts WHERE project_id=? AND lot_id=? AND artifact_id=?""",
                    (scope.project_id, scope.lot_id, body.artifact_id),
                ).fetchone()
                if artifact_row is None:
                    raise NotFoundError("产物不存在", field="artifact_id")
                if artifact_row["content_type"] != "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
                    raise InvalidInputError("全本总检仅支持 DOCX 产物", field="artifact_id")
                paths = ProjectPaths.for_project(self.projects_root, scope.project_id)
                storage_key = str(artifact_row["storage_key"])
                data = read_assembly_review_payload(
                    self.artifacts.payloads, paths, scope, actor.operator, body.artifact_id, storage_key,
                )
                if __import__("hashlib").sha256(data).hexdigest() != str(artifact_row["sha256"]):
                    raise InvalidStateError("产物摘要不一致", field="artifact_id")
                artifact = artifact_row
                from core.services.artifacts.readback import _readback_docx
                observations_raw = _readback_docx(data, formal=False)
                import io
                import zipfile
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    document_xml = archive.read("word/document.xml").decode("utf-8", errors="replace")
                    plain = "".join(node for node in re.findall(r"<w:t[^>]*>([^<]*)</w:t>", document_xml))
                    if re.search(r"【待填写|\bTBD\b|\bTODO\b|Update field", plain, re.IGNORECASE):
                        cleanliness.append({"kind": "placeholder_or_field", "location": body.artifact_id})
                    if "<w:ins " in document_xml or "<w:del " in document_xml:
                        cleanliness.append({"kind": "tracked_revision", "location": body.artifact_id})
                    if "<w:commentReference" in document_xml or "word/comments.xml" in archive.namelist():
                        cleanliness.append({"kind": "comment", "location": body.artifact_id})
                checked_artifact = {
                    "artifact_id": body.artifact_id, "sha256": artifact["sha256"],
                    "page_sections": observations_raw.get("page_sections", []),
                }
            source_texts: dict[str, str] = {}
            for source in body.source_docs:
                doc_id = str(source.get("source_doc_id") or "")
                if not doc_id:
                    continue
                try:
                    units = repo.get_units(scope, doc_id)
                    source_texts[doc_id] = "\n".join(str(unit["raw_text"]) for unit in units)
                except Exception:
                    continue
            field_patterns = {
                "warranty": r"(?:质保|维保)(?:期|年限)?[为:]?\s*(\d+)\s*(?:年|个月)",
                "duration": r"(?:工期|交付期)[为:]?\s*(\d+)\s*(?:天|日|个月)",
                "amount": r"(?:金额|报价|总价)[为:]?\s*([0-9][0-9,.]*)\s*(?:元|万元)",
            }
            extracted: dict[str, dict[str, str]] = {}
            for doc_id, text in source_texts.items():
                for field, pattern in field_patterns.items():
                    match = re.search(pattern, text)
                    if match:
                        extracted.setdefault(field, {})[doc_id] = match.group(1)
                match = re.search(r"(?:供应商|厂商|投标人)[为:：]\s*([^\n，。；]{2,40})", text)
                if match:
                    extracted.setdefault("vendor", {})[doc_id] = match.group(1).strip()
            for field, values in extracted.items():
                if len(set(values.values())) > 1:
                    cross_doc_conflicts.append({
                        "field": field,
                        "values": values,
                        "message": f"{field} 在不同来源不一致",
                    })
            ocr_rows = _pending_ocr(conn, scope)
            ignored_rows = conn.execute(
                """SELECT f.*, d.state AS disposition_state, d.reason AS disposition_reason,
                          d.reviewed_by AS disposition_by, d.reviewed_at AS disposition_at
                   FROM phase2b_review_findings f
                   LEFT JOIN phase2b_finding_dispositions d
                     ON d.project_id=f.project_id AND d.lot_id=f.lot_id
                    AND d.review_run_id=f.review_run_id AND d.finding_id=f.finding_id
                    AND d.revision=(SELECT MAX(d2.revision) FROM phase2b_finding_dispositions d2
                                    WHERE d2.project_id=f.project_id AND d2.lot_id=f.lot_id
                                    AND d2.review_run_id=f.review_run_id AND d2.finding_id=f.finding_id)
                   WHERE f.project_id=? AND f.lot_id=? AND f.severity='blocker'""",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            ignored_blockers = [
                {
                    "finding_id": row["finding_id"],
                    "reason": row["disposition_reason"] or "",
                    "decided_by": row["disposition_by"],
                    "decided_at": row["disposition_at"],
                }
                for row in ignored_rows
                if row["disposition_state"] == "ignored_with_reason"
            ]
            embedded = bool(ocr_rows) or bool(not source_texts and not body.artifact_id)
            observations = {
                "review_kind": "whole_bid_assembly_qa",
                "ledger_ready": bool(self._requirements(conn, scope)),
                "report_text": body.report_text,
                "cross_doc_conflicts": cross_doc_conflicts,
                "cleanliness_defects": cleanliness,
                "embedded_scans_ocr_disabled": bool(ocr_rows),
                "unverified_pages": [
                    {"source_doc_id": row["source_doc_id"], "page_no": int(row["physical_page_no"])}
                    for row in ocr_rows
                ],
                "ignored_blockers": ignored_blockers,
            }
            findings = self._review_rules().review_technical(observations)
            aux_ctx = self._auxiliary_review_context(
                conn,
                scope,
                actor,
                query=" ".join(
                    [*(str(c.get("field") or "") for c in cross_doc_conflicts), body.report_text or ""]
                ) or "全本总检 质保 工期 报价 供应商",
                operation_id=body.operation_key,
            )
            report = self._persist_review(
                conn, repo, scope, actor, "whole_bid_assembly_qa", body.operation_key,
                observations, findings,
                extra={"source_docs": body.source_docs, "artifact_id": body.artifact_id,
                       "checked_artifact": checked_artifact, **aux_ctx},
            )
            return report
        finally:
            conn.close()

    def _persist_review(
        self, conn, repo, scope: Scope, actor: ActorContext, kind: str, operation_key: str,
        observations: dict[str, Any], findings: list[Any], *, extra: dict[str, Any],
    ) -> dict[str, Any]:
        review_run_id = _new_id("REV")
        now = utc_now()
        counts = Counter(finding.severity for finding in findings)
        finding_payloads = []
        for index, finding in enumerate(findings):
            payload = finding.model_dump(mode="json")
            payload["finding_id"] = f"F-{index + 1:04d}"
            finding_payloads.append(payload)
        report = {
            "review_kind": kind,
            "review_run_id": review_run_id,
            "report_revision": 1,
            "state": "completed",
            "findings": finding_payloads,
            "counts": {
                "blocker": counts.get("blocker", 0),
                "human_decision_required": counts.get("human_decision_required", 0),
                "improvement": counts.get("improvement", 0),
            },
            "unverified_scopes": ["embedded_scans"] if observations.get("embedded_scans_ocr_disabled") else [],
            "receipt": {**extra, "rules_version": RULES_VERSION},
        }
        with transaction(conn):
            conn.execute(
                """INSERT INTO phase2b_review_runs(
                    project_id,lot_id,review_run_id,review_kind,report_revision,ledger_revision,
                    pack_id,pack_version,rule_set_version,policy_revision,input_digest,
                    input_roles_json,state,report_json,unverified_scopes_json,operator,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, review_run_id, kind, 1, 1,
                 "bidding", "1.0.0", RULES_VERSION, 1,
                 request_digest({"kind": kind, "extra": extra, "observations": observations}),
                 json.dumps(extra, ensure_ascii=False), "completed",
                 json.dumps(report, ensure_ascii=False),
                 json.dumps(report["unverified_scopes"], ensure_ascii=False),
                 actor.operator, now, now),
            )
            for index, finding in enumerate(findings):
                conn.execute(
                    """INSERT INTO phase2b_review_findings(
                        project_id,lot_id,review_run_id,finding_id,rule_id,finding_type,severity,
                        req_id,input_side,baseline_location_json,input_location_json,
                        redacted_excerpt,message,suggested_fix,checked,in_reference_or_case_section,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, review_run_id, finding_payloads[index]["finding_id"],
                     finding.rule_id, finding.code, finding.severity, finding.target_id,
                     "input", "{}", "{}",
                     str(finding.details.get("matched_excerpt_redacted", "")),
                     finding.message, str(finding.details.get("suggested_fix", "")), 1, 0, now),
                )
            repo.append_audit(
                scope=scope, event_type=f"{kind}_completed", target_type="review_run",
                target_id=review_run_id, operator=actor.operator, operation_key=operation_key,
                details={"counts": report["counts"]},
            )
        return report
