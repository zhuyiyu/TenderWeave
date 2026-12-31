"""Confirmed requirement ownership and material inventory."""

from __future__ import annotations

import json
from typing import Any

from core.errors import InvalidInputError, InvalidStateError
from core.models import ActorContext, Scope
from core.contracts.lot_documents import MaterialReviewConfirmBody
from core.security.auth_policy import require_confirmation
from core.services.common import load_repo, request_digest
from core.storage.db import transaction, utc_now
from core.services.materials.state import ALLOWED_OWNERS, _new_id, _loads


class MaterialOwnership:
    def list_materials(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        vendor_label: str | None = None,
        unlabelled_only: bool = False,
    ) -> list[dict[str, Any]]:
        if vendor_label is not None and unlabelled_only:
            raise InvalidInputError("vendor_label 与 unlabelled_only 互斥", field="vendor_label")
        _, conn, _ = load_repo(self.projects_root, scope, actor)
        try:
            output: list[dict[str, Any]] = []
            for row in self._requirements(conn, scope):
                body = _loads(row["body_json"]) or {}
                review = conn.execute(
                    """SELECT * FROM requirement_material_reviews
                       WHERE project_id=? AND lot_id=? AND item_id=? AND item_revision=?""",
                    (scope.project_id, scope.lot_id, row["item_id"], int(row["revision"])),
                ).fetchone()
                state = str(review["state"]) if review else ""
                owner = (review["material_owner"] if review else None) or body.get("material_owner")
                deliverable_kind = (
                    (review["deliverable_kind"] if review else None)
                    or body.get("deliverable_kind")
                )
                label = (review["vendor_label"] if review else None) or body.get("vendor_label")
                quote_stage = (
                    bool(review["is_quote_stage_vendor_item"]) if review
                    else bool(body.get("is_quote_stage_vendor_item"))
                )
                if not state:
                    state = "proposed" if owner else "unassigned"
                included = state == "confirmed" and owner in {"vendor", "shared"}
                reason = None
                if not included:
                    reason = "ai_proposed_or_unconfirmed" if state != "confirmed" else "owner_not_vendor_or_shared"
                if vendor_label is not None and label != vendor_label:
                    included = False
                    reason = "vendor_label_filter"
                if unlabelled_only and label is not None:
                    included = False
                    reason = "labelled_excluded"
                output.append({
                    "item_id": row["item_id"],
                    "item_revision": int(row["revision"]),
                    "title": str(body.get("title") or ""),
                    "material_owner": owner,
                    "deliverable_kind": deliverable_kind,
                    "is_quote_stage_vendor_item": quote_stage,
                    "vendor_label": label,
                    "state": state,
                    "included": included,
                    "exclusion_reason": reason,
                })
            return output
        finally:
            conn.close()

    def confirm_material(
        self, scope: Scope, body: MaterialReviewConfirmBody, actor: ActorContext,
    ) -> dict[str, Any]:
        require_confirmation(actor, scope, "material.confirm", self.access)
        if body.material_owner not in ALLOWED_OWNERS:
            raise InvalidInputError("material_owner 非法", field="material_owner")
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            row = conn.execute(
                """SELECT * FROM ledger_items WHERE project_id=? AND lot_id=?
                   AND item_id=? AND item_kind='requirement' AND is_current=1""",
                (scope.project_id, scope.lot_id, body.item_id),
            ).fetchone()
            if row is None or int(row["revision"]) != body.item_revision:
                raise InvalidStateError("需求条目不存在或版本已变化", field="item_revision")
            item_body = _loads(row["body_json"]) or {}
            proposed = {
                **item_body,
                "req_id": body.item_id,
                "material_owner": body.material_owner,
                "deliverable_kind": body.deliverable_kind,
                "is_quote_stage_vendor_item": body.is_quote_stage_vendor_item,
                "vendor_label": body.vendor_label,
            }
            boundary_findings = self._review_rules().confirm_owner([proposed])
            blockers = [item for item in boundary_findings if item.blocking]
            if blockers:
                raise InvalidInputError(
                    "这项材料不能按当前分工确认，请根据招标原文调整归属",
                    field="material_owner",
                    details={"findings": [item.model_dump(mode="json") for item in blockers]},
                )
            now = utc_now()
            audit_id = _new_id("AUD")
            with transaction(conn):
                require_confirmation(actor, scope, "material.confirm", self.access)
                approver = actor.approver_id()
                self._ensure_state(conn, scope)
                conn.execute(
                    """INSERT INTO requirement_material_reviews(
                        project_id,lot_id,item_id,item_revision,material_owner,deliverable_kind,
                        is_quote_stage_vendor_item,vendor_label,state,anchor_json,context_digest,
                        reviewed_by,reviewed_at,reason,audit_id,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(project_id,lot_id,item_id,item_revision) DO UPDATE SET
                        material_owner=excluded.material_owner,
                        deliverable_kind=excluded.deliverable_kind,
                        is_quote_stage_vendor_item=excluded.is_quote_stage_vendor_item,
                        vendor_label=excluded.vendor_label,state='confirmed',
                        anchor_json=excluded.anchor_json,context_digest=excluded.context_digest,
                        reviewed_by=excluded.reviewed_by,reviewed_at=excluded.reviewed_at,
                        reason=excluded.reason,audit_id=excluded.audit_id,updated_at=excluded.updated_at""",
                    (
                        scope.project_id, scope.lot_id, body.item_id, body.item_revision,
                        body.material_owner, body.deliverable_kind,
                        1 if body.is_quote_stage_vendor_item else 0, body.vendor_label,
                        "confirmed", json.dumps(item_body.get("anchor") or {}, ensure_ascii=False),
                        request_digest({"body": body.model_dump(mode="json"), "body_json": item_body}),
                        approver, now, body.reason, audit_id, now, now,
                    ),
                )
                conn.execute(
                    """UPDATE phase2b_lot_state SET ledger_revision=ledger_revision+1,updated_at=?
                       WHERE project_id=? AND lot_id=?""",
                    (now, scope.project_id, scope.lot_id),
                )
                repo.append_audit(
                    scope=scope, event_type="material_review_confirmed",
                    target_type="requirement", target_id=body.item_id,
                    operator=actor.operator, operation_key=body.operation_key,
                    details={"audit_id": audit_id, "material_owner": body.material_owner,
                             "reviewed_by": approver},
                )
            return {
                "item_id": body.item_id, "item_revision": body.item_revision,
                "state": "confirmed", "reviewed_by": approver,
                "reviewed_at": now, "audit_id": audit_id,
            }
        finally:
            conn.close()
