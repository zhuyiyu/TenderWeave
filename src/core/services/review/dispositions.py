"""Review snapshots, finding dispositions and lot policy."""

from __future__ import annotations

from typing import Any

from core.errors import InvalidInputError, NotFoundError
from core.models import ActorContext, Scope
from core.contracts.lot_documents import FindingDispositionBody, LotPolicyBody
from core.security.action_policy import DISPOSE_FINDING, SET_LOT_POLICY, require_review_confirmation
from core.services.common import load_repo
from core.storage.db import transaction, utc_now
from core.services.materials.state import _new_id, _loads


class ReviewDispositions:
    def get_review(self, scope: Scope, review_run_id: str, actor: ActorContext) -> dict[str, Any]:
        _, conn, _ = load_repo(self.projects_root, scope, actor)
        try:
            row = conn.execute(
                "SELECT * FROM phase2b_review_runs WHERE project_id=? AND lot_id=? AND review_run_id=?",
                (scope.project_id, scope.lot_id, review_run_id),
            ).fetchone()
            if row is None:
                raise NotFoundError("审查报告不存在", field="review_run_id")
            return _loads(row["report_json"]) or {}
        finally:
            conn.close()

    def dispose_finding(
        self, scope: Scope, review_run_id: str, finding_id: str,
        body: FindingDispositionBody, actor: ActorContext,
    ) -> dict[str, Any]:
        require_review_confirmation(actor, scope, DISPOSE_FINDING, self.access)
        reason = body.reason.strip()
        if body.state == "ignored_with_reason" and len(reason) < 4:
            raise InvalidInputError("忽略 blocker 必须写至少 4 个字符的理由", field="reason")
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            with transaction(conn):
                approver = require_review_confirmation(actor, scope, DISPOSE_FINDING, self.access)
                finding = conn.execute(
                    """SELECT 1 FROM phase2b_review_findings
                       WHERE project_id=? AND lot_id=? AND review_run_id=? AND finding_id=?""",
                    (scope.project_id, scope.lot_id, review_run_id, finding_id),
                ).fetchone()
                if finding is None:
                    raise NotFoundError("审查发现不存在", field="finding_id")
                latest = conn.execute(
                    """SELECT COALESCE(MAX(revision),0) AS rev FROM phase2b_finding_dispositions
                       WHERE project_id=? AND lot_id=? AND review_run_id=? AND finding_id=?""",
                    (scope.project_id, scope.lot_id, review_run_id, finding_id),
                ).fetchone()
                revision = int(latest["rev"]) + 1
                audit_id = _new_id("AUD")
                now = utc_now()
                conn.execute(
                    """INSERT INTO phase2b_finding_dispositions(
                        project_id,lot_id,review_run_id,finding_id,revision,report_revision,state,
                        reason,reviewed_by,reviewed_at,audit_id)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, review_run_id, finding_id, revision,
                     body.report_revision, body.state, reason, approver, now, audit_id),
                )
                repo.append_audit(
                    scope=scope, event_type="finding_disposition",
                    target_type="review_finding", target_id=finding_id,
                    operator=actor.operator, operation_key=body.operation_key,
                    details={"review_run_id": review_run_id, "state": body.state,
                             "reason": reason, "audit_id": audit_id, "reviewed_by": approver},
                )
            return {"review_run_id": review_run_id, "finding_id": finding_id,
                    "revision": revision, "state": body.state, "audit_id": audit_id}
        finally:
            conn.close()

    def set_lot_policy(
        self, scope: Scope, body: LotPolicyBody, actor: ActorContext,
    ) -> dict[str, Any]:
        require_review_confirmation(actor, scope, SET_LOT_POLICY, self.access)
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            now = utc_now()
            with transaction(conn):
                approver = require_review_confirmation(actor, scope, SET_LOT_POLICY, self.access)
                self._ensure_state(conn, scope)
                conn.execute(
                    """UPDATE phase2b_lot_state SET require_assembly_review=?,policy_revision=policy_revision+1,
                       updated_at=? WHERE project_id=? AND lot_id=?""",
                    (1 if body.require_assembly_review else 0, now,
                     scope.project_id, scope.lot_id),
                )
                repo.append_audit(
                    scope=scope, event_type="phase2b_policy_updated",
                    target_type="lot", target_id=scope.lot_id, operator=actor.operator,
                    operation_key=body.operation_key,
                    details={"require_assembly_review": body.require_assembly_review, "reviewed_by": approver},
                )
            return {"require_assembly_review": body.require_assembly_review}
        finally:
            conn.close()
