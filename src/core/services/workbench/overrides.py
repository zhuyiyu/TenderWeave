"""Human-only high-risk confirmation gate and append-only audit chain (R-10)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from core.errors import DomainError, InvalidInputError, NotFoundError, ScopeDeniedError
from core.models import ActorContext, Scope
from core.services.workbench.repository import (
    WorkbenchRepository, digest, iso, iso_add_seconds, json_dump, new_id,
)

STATEMENTS = {
    "replace_ai_text": "我确认用 AI 改写内容覆盖当前正文，并知悉可能改变原文意思、数值或责任主体。",
    "replace_existing_version": "我确认覆盖已有合稿版本或既有偏离应答，并知悉历史记录仍保留。",
    "qualify_risky_vendor_material": "我确认在存在风险提示的情况下将原厂材料标记为合格，并知悉后续审核责任。",
    "export_deviation_with_pending": "我确认在仍有红字待核偏离行的情况下导出正式偏离表，并知悉需继续补齐证据。",
}

WARNING_STATEMENTS = {
    "tender_warning.dismiss": "我确认在填写原因后放行拆标告警，知悉该条款不会被自动纳入本次基线。",
}


class OverrideRequired(DomainError):
    code = "OVERRIDE_CONFIRMATION_REQUIRED"
    http_status = 409


class OverrideExpired(DomainError):
    code = "OVERRIDE_EXPIRED"
    http_status = 409


class OverrideService:
    def __init__(self, projects_root: Path) -> None:
        self.repo = WorkbenchRepository(projects_root)

    def challenge(self, scope: Scope, actor: ActorContext, *, action: str, target_type: str,
                  target_id: str, target_revision: int, risk_summary: str,
                  risks: list[dict[str, Any]], operation_key: str, request: Any,
                  confirmation=None) -> dict[str, Any] | None:
        if actor.actor_type != "human":
            raise ScopeDeniedError("该操作必须由具名自然人确认", field="confirmation")
        normalized = dict(request) if isinstance(request, dict) else {"request": request}
        normalized.pop("confirmation", None)
        command_digest = digest(normalized)
        risk_digest = digest(risks)
        with self.repo.open(scope, actor) as (_, conn, _repo):
            if confirmation is not None:
                row = conn.execute(
                    "SELECT * FROM override_challenges WHERE project_id=? AND lot_id=? AND challenge_id=?",
                    (scope.project_id, scope.lot_id, confirmation.challenge_id),
                ).fetchone()
                if row is None:
                    raise NotFoundError("确认卡片不存在", field="confirmation")
                if row["consumed_at"]:
                    raise InvalidInputError("该确认已经使用", field="confirmation")
                if datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00")) < datetime.now().astimezone():
                    raise OverrideExpired("确认已过期，请重新发起操作")
                if (row["operator"] != actor.operator or row["action"] != action
                        or row["target_type"] != target_type or row["target_id"] != target_id
                        or int(row["target_revision"]) != int(target_revision)
                        or row["command_digest"] != command_digest
                        or row["risk_digest"] != risk_digest
                        or row["operation_key"] != operation_key):
                    raise InvalidInputError("确认内容与当前操作不一致，请重新生成确认卡片", field="confirmation")
                # Validation only.  The audit entry is committed by
                # commit() after the business mutation succeeds, so a failed
                # domain command can never leave a false "approved" record.
                return {
                    "prepared": True, "challenge_id": row["challenge_id"], "action": action,
                    "target_type": target_type, "target_id": target_id,
                    "target_revision": target_revision, "risk_summary": row["risk_summary"],
                    "statement_text": row["statement_text"], "command_digest": command_digest,
                    "note": confirmation.note or "",
                }
            challenge_id = new_id("CHG")
            expires = iso_add_seconds(600)
            statement = STATEMENTS[action]
            conn.execute(
                """INSERT INTO override_challenges(
                       project_id,lot_id,challenge_id,action,target_type,target_id,target_revision,
                       risk_summary,risks_json,statement_text,statement_version,command_digest,
                       risk_digest,operation_key,operator,expires_at,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, challenge_id, action, target_type, target_id,
                 target_revision, risk_summary, json_dump(risks), statement, "v1.1",
                 command_digest, risk_digest, operation_key, actor.operator, expires, iso()),
            )
            challenge = {
                "challenge_id": challenge_id, "action": action, "target_type": target_type,
                "target_id": target_id, "target_revision": target_revision,
                "risk_summary": risk_summary, "risks": risks, "statement_text": statement,
                "statement_version": "v1.1",
                "expires_at": expires,
            }
            raise OverrideRequired("需要你确认后继续", details={"challenge": challenge,
                                                              "user_title": "需要你确认后继续",
                                                              "user_reason": risk_summary,
                                                              "user_next_step": "请核对风险说明并勾选确认，或取消本次操作。"})

    def commit(self, prepared: dict[str, Any] | None, scope: Scope, actor: ActorContext,
               *, conn=None) -> dict[str, Any] | None:
        if not prepared:
            return None
        if conn is not None:
            return self._commit_on(conn, prepared, scope, actor)
        with self.repo.open(scope, actor) as (_, existing_conn, _repo):
            return self._commit_on(existing_conn, prepared, scope, actor)

    def _commit_on(self, conn, prepared: dict[str, Any], scope: Scope, actor: ActorContext) -> dict[str, Any]:
        row = conn.execute(
            "SELECT consumed_at FROM override_challenges WHERE project_id=? AND lot_id=? AND challenge_id=?",
            (scope.project_id, scope.lot_id, prepared["challenge_id"]),
        ).fetchone()
        if row is None or row["consumed_at"]:
            raise InvalidInputError("该确认已经使用", field="confirmation")
        receipt = self.repo.audit_append(
            conn, scope, actor, challenge_id=prepared["challenge_id"], action=prepared["action"],
            target_type=prepared["target_type"], target_id=prepared["target_id"],
            target_revision=int(prepared["target_revision"]),
            risk_summary=prepared["risk_summary"], statement_text=prepared["statement_text"],
            request_digest=prepared["command_digest"], note=prepared.get("note", ""),
        )
        conn.execute(
            "UPDATE override_challenges SET consumed_at=? WHERE project_id=? AND lot_id=? AND challenge_id=?",
            (iso(), scope.project_id, scope.lot_id, prepared["challenge_id"]),
        )
        return receipt

    def append_override_audit(
        self,
        conn,
        scope: Scope,
        actor: ActorContext,
        *,
        warning_id: str,
        target_revision: int,
        risk_summary: str,
        note: str,
        request: Any,
        operation_key: str | None = None,
        occurred_at: str | None = None,
    ) -> dict[str, Any]:
        """Write tamper-evident ``override_audit_log`` + ``audit_logs`` in one tx.

        Used by ★ tender-warning dismissal (B-03/H-1).  The action is the
        existing ``replace_existing_version`` human override because the
        published ``OverrideAction`` contract is frozen for Wave 1; the
        target type/id and statement text make the dismissal unambiguous.
        """
        action = "tender_warning.dismiss"
        occurred = occurred_at or iso()
        audit = self.repo.audit_append(
            conn, scope, actor,
            challenge_id=f"WARN:{warning_id}",
            action="replace_existing_version",
            target_type="tender_warning",
            target_id=warning_id,
            target_revision=max(1, int(target_revision)),
            risk_summary=risk_summary,
            statement_text=WARNING_STATEMENTS[action],
            request_digest=digest(request),
            note=note,
        )
        from core.security.audit_envelope import build_audit_envelope

        audit_env = build_audit_envelope(actor, scope=scope)
        conn.execute(
            "INSERT INTO audit_logs(project_id,lot_id,audit_id,event_type,target_type,"
            "target_id,operator,operation_key,request_digest,details_json,occurred_at,"
            "org_id,actor_id,actor_type,trace_id,delegated_by) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (scope.project_id, scope.lot_id, new_id("AUD"), action, "tender_warning",
             warning_id, actor.operator, operation_key, digest(request),
             json_dump({"note": note, "action": action, "entry_hash": audit["entry_hash"],
                        "target_revision": int(audit["target_revision"])}),
             occurred, audit_env["org_id"], audit_env["actor_id"], audit_env["actor_type"],
             audit_env["trace_id"], audit_env["delegated_by"]),
        )
        return audit

    def audit(self, scope: Scope, actor: ActorContext, *, target_type: str | None = None,
              target_id: str | None = None, limit: int = 50, cursor: str | None = None) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            sql = "SELECT * FROM override_audit_log WHERE project_id=? AND lot_id=?"
            params: list[Any] = [scope.project_id, scope.lot_id]
            if target_type:
                sql += " AND target_type=?"
                params.append(target_type)
            if target_id:
                sql += " AND target_id=?"
                params.append(target_id)
            sql += " ORDER BY sequence DESC"
            items = []
            for row in conn.execute(sql, tuple(params)):
                items.append({
                    "audit_id": row["audit_id"], "scope": {"project_id": scope.project_id, "lot_id": scope.lot_id},
                    "occurred_at": datetime.fromisoformat(row["occurred_at"].replace("Z", "+00:00")),
                    "operator": row["operator"], "approver": row["approver"], "action": row["action"],
                    "target_type": row["target_type"], "target_id": row["target_id"],
                    "target_revision": int(row["target_revision"]), "risk_summary": row["risk_summary"],
                    "statement_text": row["statement_text"], "statement_version": row["statement_version"],
                    "acknowledged": True, "note": row["note"], "sequence": int(row["sequence"]),
                    "prev_hash": row["prev_hash"], "entry_hash": row["entry_hash"],
                })
            from core.services.workbench.pagination import paginate
            page, next_cursor = paginate(items, cursor, limit,
                                        lambda item: f"{item['sequence']:020d}:{item['audit_id']}")
            return {"items": page, "next_cursor": next_cursor}

    @staticmethod
    def verify_chain(rows: list[Any]) -> bool:
        prev = "0" * 64
        for row in sorted(rows, key=lambda item: int(item["sequence"])):
            canonical = {
                "project_id": row["project_id"], "lot_id": row["lot_id"],
                "sequence": int(row["sequence"]), "audit_id": row["audit_id"],
                "challenge_id": row["challenge_id"], "occurred_at": row["occurred_at"],
                "operator": row["operator"], "approver": row["approver"], "action": row["action"],
                "target_type": row["target_type"], "target_id": row["target_id"],
                "target_revision": int(row["target_revision"]), "risk_summary": row["risk_summary"],
                "statement_text": row["statement_text"], "statement_version": row["statement_version"],
                "acknowledged": True, "note": row["note"],
                "request_digest": row["request_digest"], "prev_hash": prev,
            }
            hash_version = int(row["hash_version"] or 1)
            if hash_version >= 2:
                canonical.update({
                    "hash_version": hash_version,
                    "trace_id": row["trace_id"],
                    "span_id": row["span_id"],
                })
            if row["prev_hash"] != prev or digest(canonical) != row["entry_hash"]:
                return False
            prev = row["entry_hash"]
        return True
