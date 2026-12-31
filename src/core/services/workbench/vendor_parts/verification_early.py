"""Vendor verification early-return rule and manual visual review branches."""

from __future__ import annotations

from typing import Any

from core.contracts.workbench_documents import normalize_vendor_kind
from core.models import ActorContext, Scope
from core.services.workbench.repository import StaleRevisionError, WorkbenchRepository, iso, json_dump
from core.services.workbench.vendor_parts.segment_metrics import _persist_vendor_segments_metrics


class VendorVerificationEarlyMixin:
    repo: WorkbenchRepository

    def _verify_rule_fallback(
        self,
        scope: Scope,
        actor: ActorContext,
        row,
        *,
        file_id: str,
        effective_scan_pages: int,
        operation_key: str,
        state: dict[str, Any],
    ) -> dict[str, Any]:
        payload = {
            "verification": {
                "mode": "rules",
                "result": None,
                "baseline_revision": int(state["baseline_revision"]),
                "assignment_revision": int(state["assignment_revision"]),
                "invocation_log_ids": [],
                "coverage_refs": [],
            },
            "preview_error": None,
        }
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            revision = int(row["revision"]) + 1
            conn.execute(
                """INSERT INTO vendor_files_v11(project_id,lot_id,vendor_id,file_id,batch_id,revision,
                       display_name,source_doc_id,source_sha256,material_kind,requirement_ids_json,state,
                       risks_json,risk_summary,return_reason,replaces_file_id,preview_id,verification_json,
                       operator,approver,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    row["vendor_id"],
                    file_id,
                    row["batch_id"],
                    revision,
                    row["display_name"],
                    row["source_doc_id"],
                    row["source_sha256"],
                    normalize_vendor_kind(row["material_kind"], allow_none=False),
                    "[]",
                    "risk",
                    json_dump([{"code": "VENDOR_RULE_FALLBACK", "summary": "未调用模型，需人工核验材料"}]),
                    "隐式规则模式仅生成预览，材料待人工核验",
                    None,
                    row["replaces_file_id"],
                    row["preview_id"],
                    json_dump(payload),
                    actor.operator,
                    actor.approver,
                    iso(),
                ),
            )
            _persist_vendor_segments_metrics(
                conn,
                scope,
                vendor_id=str(row["vendor_id"]),
                file_id=file_id,
                file_revision=revision,
                source_sha256=str(row["source_sha256"] or ""),
                material_kind=str(row["material_kind"] or ""),
                page_count=int(effective_scan_pages or 0),
                visual_state=None,
                verified_facts=None,
            )
            return self.repo.create_task(
                conn,
                scope,
                actor,
                kind="vendor_verify",
                zone_id=f"vendors:{row['vendor_id']}",
                operation_key=operation_key,
                subject=("file", file_id),
                result={
                    "file_id": file_id,
                    "revision": revision,
                    "fallback_mode": "rule_only",
                    "fallback_label": "基础规则兜底模式（非 AI 生成）",
                },
            )

    def _verify_visual_manual_review(
        self,
        scope: Scope,
        actor: ActorContext,
        row,
        *,
        file_id: str,
        task_id: str | None,
        operation_key: str,
        visual_state: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        from core.services.workbench.repository import valid_invocation_log_ids
        from core.storage.business import lock_workbench_state

        visual_logs = valid_invocation_log_ids(visual_state.get("invocation_log_ids"))
        overflowed = not bool(visual_state.get("needs_manual_review"))
        reason = str(
            visual_state.get("reason_code")
            or ("VISUAL_EVIDENCE_OVERFLOW" if overflowed else "VISUAL_EVIDENCE_INCONCLUSIVE")
        )
        message = str(
            visual_state.get("message")
            or (
                "扫描页视觉摘要超出核验窗口，无法保留全部扫描页证据，请人工核对原件。"
                if overflowed
                else "未取得可核验证据，请人工核对原件。"
            )
        )
        visual_payload = dict(visual_state.get("visual") or {})
        visual_payload["state"] = "manual_review"
        visual_payload["reason_code"] = reason
        visual_payload["needs_manual_review"] = True
        visual_payload["message"] = message
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            lock_workbench_state(conn, scope)
            current = conn.execute(
                "SELECT revision,source_sha256,preview_id FROM vendor_files_v11 "
                "WHERE project_id=? AND lot_id=? AND file_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, file_id),
            ).fetchone()
            current_state = self.repo.state(conn, scope)
            if (
                current is None
                or int(current["revision"]) != int(row["revision"])
                or str(current["source_sha256"] or "") != str(row["source_sha256"] or "")
                or int(current_state["baseline_revision"]) != int(state["baseline_revision"])
                or int(current_state["assignment_revision"]) != int(state["assignment_revision"])
            ):
                raise StaleRevisionError("回稿文件、招标基线或原厂分工已更新，请刷新后重试", field="file_id")
            revision = int(row["revision"]) + 1
            conn.execute(
                "INSERT INTO vendor_files_v11(project_id,lot_id,vendor_id,file_id,batch_id,revision,"
                "display_name,source_doc_id,source_sha256,material_kind,requirement_ids_json,state,"
                "risks_json,risk_summary,return_reason,replaces_file_id,preview_id,verification_json,"
                "needs_manual_visual_review,verified_facts_json,visual_json,operator,approver,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    scope.project_id,
                    scope.lot_id,
                    row["vendor_id"],
                    file_id,
                    row["batch_id"],
                    revision,
                    row["display_name"],
                    row["source_doc_id"],
                    row["source_sha256"],
                    normalize_vendor_kind(row["material_kind"], allow_none=False),
                    row["requirement_ids_json"],
                    "risk",
                    json_dump([{"code": reason, "summary": message}]),
                    message,
                    None,
                    row["replaces_file_id"],
                    current["preview_id"],
                    json_dump({"verification": None, "preview_error": None}),
                    1,
                    "[]",
                    json_dump(visual_payload),
                    actor.operator,
                    actor.approver,
                    iso(),
                ),
            )
            result = {
                "file_id": file_id,
                "revision": revision,
                "invocation_log_ids": visual_logs,
                "needs_manual_visual_review": True,
                "visual_reason_code": reason,
            }
            if task_id:
                return {"task_id": task_id, "result": result}
            return self.repo.create_task(
                conn,
                scope,
                actor,
                kind="vendor_verify",
                zone_id=f"vendors:{row['vendor_id']}",
                operation_key=operation_key,
                subject=("file", file_id),
                result=result,
            )
