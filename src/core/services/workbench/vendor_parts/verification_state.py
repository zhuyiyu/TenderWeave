"""Vendor verification failure persistence, rule results and task merge."""

from __future__ import annotations

from typing import Any

from core.contracts.workbench_documents import normalize_vendor_kind
from core.models import ActorContext, Scope
from core.services.workbench.repository import WorkbenchRepository, iso, json_dump, json_load


class VendorVerificationStateMixin:
    repo: WorkbenchRepository

    def _mark_verify_failed(
        self,
        scope: Scope,
        actor: ActorContext,
        file_id: str,
        public: dict[str, Any],
        *,
        expected_revision: int,
        expected_sha: str,
        expected_baseline: int,
        expected_assignment: int,
        invocation_log_ids: Any = (),
    ) -> None:
        """Persist a terminal failed revision so a batch never leaves files verifying."""
        from core.services.workbench.repository import valid_invocation_log_ids

        clean_logs = valid_invocation_log_ids(invocation_log_ids)
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            from core.storage.business import lock_workbench_state

            lock_workbench_state(conn, scope)
            current = conn.execute(
                "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND file_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, file_id),
            ).fetchone()
            state = self.repo.state(conn, scope)
            if (
                current is None
                or int(current["revision"]) != expected_revision
                or str(current["source_sha256"] or "") != expected_sha
                or int(state["baseline_revision"]) != expected_baseline
                or int(state["assignment_revision"]) != expected_assignment
            ):
                return
            revision = int(current["revision"]) + 1
            message = str(public.get("message") or "文件核验失败，请重新上传或联系管理员。")
            existing_ver = json_load(current["verification_json"], {}) if current["verification_json"] else {}
            ver_payload = dict(existing_ver) if isinstance(existing_ver, dict) else {}
            existing_block = ver_payload.get("verification")
            ver_block = (
                dict(existing_block)
                if isinstance(existing_block, dict)
                else {
                    "mode": "ai",
                    "result": None,
                    "baseline_revision": expected_baseline,
                    "assignment_revision": expected_assignment,
                    "coverage_refs": [],
                }
            )
            merged_logs = valid_invocation_log_ids([*(ver_block.get("invocation_log_ids") or []), *clean_logs])
            ver_block["invocation_log_ids"] = merged_logs
            ver_payload["verification"] = ver_block
            error_payload = {**public, "invocation_log_ids": merged_logs} if merged_logs else dict(public)
            conn.execute(
                """INSERT INTO vendor_files_v11(
                       project_id,lot_id,vendor_id,file_id,batch_id,revision,display_name,source_doc_id,
                       source_sha256,material_kind,requirement_ids_json,state,risks_json,risk_summary,
                       return_reason,replaces_file_id,preview_id,verification_json,error_json,
                       operator,approver,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    current["vendor_id"],
                    file_id,
                    current["batch_id"],
                    revision,
                    current["display_name"],
                    current["source_doc_id"],
                    current["source_sha256"],
                    normalize_vendor_kind(current["material_kind"], allow_none=False),
                    current["requirement_ids_json"],
                    "failed",
                    current["risks_json"],
                    message,
                    None,
                    current["replaces_file_id"],
                    current["preview_id"],
                    json_dump(ver_payload),
                    json_dump(error_payload),
                    actor.operator,
                    actor.approver,
                    iso(),
                ),
            )

    def _apply_rules_verification(self, scope: Scope, actor: ActorContext, file_id: str) -> None:
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            row = conn.execute(
                "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND file_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, file_id),
            ).fetchone()
            if row is None:
                return
            payload = json_load(row["verification_json"], {}) or {}
            payload["verification"] = {
                "mode": "rules",
                "result": None,
                "baseline_revision": 0,
                "assignment_revision": 0,
                "invocation_log_ids": [],
                "coverage_refs": [],
            }
            risks = json_load(row["risks_json"], [])
            risks.append({"code": "VENDOR_RULE_FALLBACK", "summary": "未调用模型，需人工核验材料"})
            conn.execute(
                "UPDATE vendor_files_v11 SET state='risk',verification_json=?,risks_json=?,"
                "risk_summary=?,return_reason=NULL WHERE project_id=? AND lot_id=? AND file_id=? AND revision=?",
                (
                    json_dump(payload),
                    json_dump(risks),
                    "隐式规则模式仅生成预览，材料待人工核验",
                    scope.project_id,
                    scope.lot_id,
                    file_id,
                    int(row["revision"]),
                ),
            )

    def _merge_task_result(self, scope: Scope, actor: ActorContext, task_id: str, update: dict[str, Any]) -> None:
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            row = conn.execute(
                "SELECT result_json FROM workbench_tasks WHERE project_id=? AND lot_id=? AND task_id=?",
                (scope.project_id, scope.lot_id, task_id),
            ).fetchone()
            if row is None:
                return
            result = json_load(row["result_json"], {}) or {}
            result.update(update)
            from core.services.workbench.repository import normalize_task_result

            result = normalize_task_result(result)
            conn.execute(
                "UPDATE workbench_tasks SET result_json=?,updated_at=? WHERE project_id=? AND lot_id=? AND task_id=?",
                (json_dump(result), iso(), scope.project_id, scope.lot_id, task_id),
            )
