"""Vendor verification locked compare-and-swap commit and receipt."""

from __future__ import annotations

from typing import Any

from core.models import ActorContext, Scope
from core.services.workbench.repository import StaleRevisionError, WorkbenchRepository, iso, json_dump
from core.services.workbench.vendor_parts.segment_metrics import _persist_vendor_segments_metrics


class VendorVerificationCommitMixin:
    repo: WorkbenchRepository

    def _commit_verification(
        self,
        scope: Scope,
        actor: ActorContext,
        row,
        *,
        file_id: str,
        task_id: str | None,
        operation_key: str,
        state: dict[str, Any],
        verification: Any,
        mapped: list[dict[str, Any]],
        material_kind: str,
        state_file: str,
        needs_manual_visual: bool,
        visual_state: dict[str, Any] | None,
        visual_facts: list[dict[str, Any]],
        vendor_log_ids: list[str],
        payload: dict[str, Any],
        page_count: int,
    ) -> dict[str, Any]:
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            from core.storage.business import lock_workbench_state

            lock_workbench_state(conn, scope)
            current_file = conn.execute(
                "SELECT revision,source_sha256,preview_id FROM vendor_files_v11 "
                "WHERE project_id=? AND lot_id=? AND file_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, file_id),
            ).fetchone()
            current_state = self.repo.state(conn, scope)
            if (
                current_file is None
                or int(current_file["revision"]) != int(row["revision"])
                or str(current_file["source_sha256"] or "") != str(row["source_sha256"] or "")
            ):
                raise StaleRevisionError("回稿文件已更新，请刷新后重试", field="file_id")
            if int(current_state["baseline_revision"]) != int(state["baseline_revision"]) or int(
                current_state["assignment_revision"]
            ) != int(state["assignment_revision"]):
                raise StaleRevisionError("招标基线或原厂分工已更新，请刷新后重试", field="file_id")
            revision = int(row["revision"]) + 1
            conn.execute(
                """INSERT INTO vendor_files_v11(project_id,lot_id,vendor_id,file_id,batch_id,revision,
                       display_name,source_doc_id,source_sha256,material_kind,requirement_ids_json,state,
                       risks_json,risk_summary,return_reason,replaces_file_id,preview_id,verification_json,
                       needs_manual_visual_review,verified_facts_json,visual_json,
                       operator,approver,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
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
                    material_kind,
                    json_dump([item["requirement_id"] for item in mapped]),
                    state_file,
                    json_dump(
                        [{"code": "VENDOR_VERIFY_RISK", "summary": verification.rejection_message}]
                        if verification.verdict != "qualified"
                        else []
                    ),
                    verification.rejection_message or "原厂材料核验通过",
                    verification.rejection_message if verification.verdict == "reject_rework" else None,
                    row["replaces_file_id"],
                    row["preview_id"],
                    json_dump(payload),
                    1 if needs_manual_visual else 0,
                    json_dump(visual_facts),
                    json_dump((visual_state or {}).get("visual")) if visual_state else None,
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
                material_kind=str(material_kind or ""),
                page_count=int(page_count or 0),
                visual_state=visual_state,
                verified_facts=visual_facts,
            )
            if task_id:
                receipt = {
                    "task_id": task_id,
                    "result": {
                        "file_id": file_id,
                        "revision": revision,
                        "invocation_log_ids": vendor_log_ids,
                        "needs_manual_visual_review": needs_manual_visual,
                        "visual_reason_code": (visual_state or {}).get("reason_code"),
                    },
                }
            else:
                receipt = self.repo.create_task(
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
                        "invocation_log_ids": vendor_log_ids,
                        "needs_manual_visual_review": needs_manual_visual,
                        "visual_reason_code": (visual_state or {}).get("reason_code"),
                    },
                )
        return receipt
