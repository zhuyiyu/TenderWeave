"""Vendor batches, registered files and reconciliation."""

from __future__ import annotations

import json
from typing import Any

from core.errors import InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.contracts.lot_documents import VendorBatchCreateBody, VendorFileAddBody, VendorReconcileBody
from core.services.common import load_repo, request_digest
from core.storage.db import transaction, utc_now
from core.services.materials.state import RULES_VERSION, _new_id, _loads


class VendorIntake:
    def query_intakes(self, scope: Scope, actor: ActorContext) -> dict[str, Any]:
        _, conn, _ = load_repo(self.projects_root, scope, actor)
        try:
            batches = [dict(row) for row in conn.execute(
                """SELECT * FROM vendor_intake_batches WHERE project_id=? AND lot_id=?
                   ORDER BY created_at DESC, batch_id""",
                (scope.project_id, scope.lot_id),
            ).fetchall()]
            files = [dict(row) for row in conn.execute(
                """SELECT * FROM vendor_intake_files WHERE project_id=? AND lot_id=?
                   ORDER BY created_at DESC, file_id""",
                (scope.project_id, scope.lot_id),
            ).fetchall()]
            links = [dict(row) for row in conn.execute(
                """SELECT * FROM vendor_intake_requirement_links
                   WHERE project_id=? AND lot_id=? ORDER BY file_id, req_id""",
                (scope.project_id, scope.lot_id),
            ).fetchall()]
            state = conn.execute(
                "SELECT intake_revision FROM phase2b_lot_state WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id),
            ).fetchone()
            return {
                "batches": batches, "files": files, "links": links,
                "intake_revision": int(state["intake_revision"]) if state else 1,
            }
        finally:
            conn.close()

    def create_vendor_batch(
        self, scope: Scope, body: VendorBatchCreateBody, actor: ActorContext,
    ) -> dict[str, Any]:
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            batch_id = _new_id("VB")
            now = utc_now()
            audit_id = _new_id("AUD")
            with transaction(conn):
                self._ensure_state(conn, scope)
                conn.execute(
                    """INSERT INTO vendor_intake_batches(
                        project_id,lot_id,batch_id,revision,vendor_label,received_on,channel,note,
                        state,operator,audit_id,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, batch_id, 1, body.vendor_label,
                     body.received_on, body.channel, body.note, "open", actor.operator,
                     audit_id, now),
                )
                conn.execute(
                    """UPDATE phase2b_lot_state SET intake_revision=intake_revision+1,updated_at=?
                       WHERE project_id=? AND lot_id=?""",
                    (now, scope.project_id, scope.lot_id),
                )
                repo.append_audit(
                    scope=scope, event_type="vendor_batch_created", target_type="vendor_batch",
                    target_id=batch_id, operator=actor.operator, operation_key=body.operation_key,
                    details={"audit_id": audit_id, "vendor_label": body.vendor_label},
                )
            return {
                "batch_id": batch_id, "revision": 1, "vendor_label": body.vendor_label,
                "received_on": body.received_on, "state": "open", "audit_id": audit_id,
            }
        finally:
            conn.close()

    def add_vendor_file(
        self, scope: Scope, body: VendorFileAddBody, actor: ActorContext,
    ) -> dict[str, Any]:
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            batch = conn.execute(
                """SELECT * FROM vendor_intake_batches WHERE project_id=? AND lot_id=? AND batch_id=?
                   ORDER BY revision DESC LIMIT 1""",
                (scope.project_id, scope.lot_id, body.batch_id),
            ).fetchone()
            if batch is None:
                raise NotFoundError("收件批次不存在", field="batch_id")
            file_id = _new_id("VF")
            now = utc_now()
            audit_id = _new_id("AUD")
            with transaction(conn):
                conn.execute(
                    """INSERT INTO vendor_intake_files(
                        project_id,lot_id,file_id,batch_id,source_doc_id,source_sha256,media_type,
                        material_kind,state,replaces_file_ref,operator,audit_id,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, file_id, body.batch_id, body.source_doc_id,
                     body.source_sha256, body.media_type, body.material_kind, "received",
                     body.replaces_file_ref, actor.operator, audit_id, now),
                )
                for req_id in dict.fromkeys(body.req_ids):
                    conn.execute(
                        """INSERT INTO vendor_intake_requirement_links(
                            project_id,lot_id,file_id,req_id,item_revision,created_at)
                           VALUES(?,?,?,?,?,?)""",
                        (scope.project_id, scope.lot_id, file_id, req_id, 1, now),
                    )
                repo.append_audit(
                    scope=scope, event_type="vendor_file_received", target_type="vendor_file",
                    target_id=file_id, operator=actor.operator, operation_key=body.operation_key,
                    details={"audit_id": audit_id, "req_ids": body.req_ids},
                )
            return {"file_id": file_id, "batch_id": body.batch_id, "state": "received", "audit_id": audit_id}
        finally:
            conn.close()

    def reconcile_vendor(
        self, scope: Scope, body: VendorReconcileBody, actor: ActorContext,
    ) -> dict[str, Any]:
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            state = conn.execute(
                "SELECT * FROM phase2b_lot_state WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id),
            ).fetchone()
            current_revision = int(state["intake_revision"]) if state else 1
            if current_revision != body.expected_intake_revision:
                raise InvalidStateError("收件修订已变化，请刷新后重试", field="expected_intake_revision")
            rows = self._requirements(conn, scope)
            files = conn.execute(
                """SELECT f.*, l.req_id FROM vendor_intake_files f
                   LEFT JOIN vendor_intake_requirement_links l
                   ON l.project_id=f.project_id AND l.lot_id=f.lot_id AND l.file_id=f.file_id
                   WHERE f.project_id=? AND f.lot_id=? ORDER BY f.file_id""",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            received_req_ids = {str(row["req_id"]) for row in files if row["req_id"]}
            observations_rows = []
            expected = 0
            received = 0
            for row in rows:
                body_json = _loads(row["body_json"]) or {}
                state_value = self._review_state(conn, scope, row["item_id"], int(row["revision"]))
                if state_value != "confirmed":
                    continue
                expected += 1
                is_received = row["item_id"] in received_req_ids
                if is_received:
                    received += 1
                observations_rows.append({
                    "row_id": row["item_id"],
                    "baseline_source_quote": (body_json.get("anchor") or {}).get("source_quote", ""),
                    "tender_verbatim": (body_json.get("anchor") or {}).get("source_quote", ""),
                    "vendor_response_text": "received" if is_received else "",
                })
            findings = self._review_rules().reconcile_vendor({
                "rows": observations_rows,
                "previous_confirmed_req_ids": sorted(received_req_ids),
                "current_confirmed_req_ids": sorted(received_req_ids),
            })
            finding_payloads = []
            for index, finding in enumerate(findings):
                payload = finding.model_dump(mode="json")
                payload["finding_id"] = f"F-{index + 1:04d}"
                finding_payloads.append(payload)
            report = {
                "review_kind": "vendor_reconciliation",
                "expected": expected,
                "received": received,
                "missing": max(0, expected - received),
                "coverage_ratio": round(received / expected, 4) if expected else 1.0,
                "findings": finding_payloads,
            }
            review_run_id = _new_id("REV")
            now = utc_now()
            with transaction(conn):
                conn.execute(
                    """INSERT INTO phase2b_review_runs(
                        project_id,lot_id,review_run_id,review_kind,report_revision,ledger_revision,
                        pack_id,pack_version,rule_set_version,policy_revision,input_digest,
                        input_roles_json,state,report_json,operator,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, review_run_id, "vendor_reconciliation", 1, 1,
                     "bidding", "1.0.0", RULES_VERSION, 1,
                     request_digest(body.model_dump(mode="json")),
                     json.dumps([{"batch_ids": body.batch_ids}], ensure_ascii=False),
                     "completed", json.dumps(report, ensure_ascii=False), actor.operator, now, now),
                )
                for index, finding in enumerate(findings):
                    conn.execute(
                        """INSERT INTO phase2b_review_findings(
                            project_id,lot_id,review_run_id,finding_id,rule_id,finding_type,severity,
                            req_id,input_side,baseline_location_json,input_location_json,
                            redacted_excerpt,message,suggested_fix,checked,in_reference_or_case_section,created_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (scope.project_id, scope.lot_id, review_run_id, f"F-{index + 1:04d}",
                         finding.rule_id, finding.code, finding.severity, finding.target_id,
                         "vendor", "{}", "{}", str(finding.details.get("matched_excerpt_redacted", "")),
                         finding.message, str(finding.details.get("suggested_fix", "")), 1, 0, now),
                    )
                repo.append_audit(
                    scope=scope, event_type="vendor_reconciliation_completed",
                    target_type="review_run", target_id=review_run_id,
                    operator=actor.operator, operation_key=body.operation_key,
                    details={"report": report},
                )
            return {"review_run_id": review_run_id, "report_revision": 1, **report}
        finally:
            conn.close()
