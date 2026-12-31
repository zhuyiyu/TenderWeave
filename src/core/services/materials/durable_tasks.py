"""Dispatch existing durable task payloads to lot operations."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from core.errors import InvalidStateError
from core.models import ActorContext, Scope
from core.contracts.lot_documents import (
    ExternalReviewBody,
    MediaRenderBody,
    OcrExtractBody,
    VendorBatchCreateBody,
    VendorFileAddBody,
    VendorReconcileBody,
    WholeBidQaBody,
)
from core.services.common import load_repo
from core.services.materials.state import _loads


class LotDurableTasks:
    def _task_payload(self, scope: Scope, task_id: str, actor: ActorContext) -> dict[str, Any]:
        _, conn, _ = load_repo(self.projects_root, scope, actor)
        try:
            row = conn.execute(
                "SELECT payload_json FROM phase2b_task_payloads WHERE project_id=? AND lot_id=? AND task_id=?",
                (scope.project_id, scope.lot_id, task_id),
            ).fetchone()
            return _loads(row["payload_json"]) if row else {}
        finally:
            conn.close()

    def execute_durable_task(
        self, task, actor: ActorContext, *, assert_lease: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Execute one persisted Phase 2b task from its stored payload."""
        from core.workflow.graph import _emit_progress
        from core.contracts.lot_documents import (
            ExternalReviewBody, MediaRenderBody, OcrExtractBody,
            VendorBatchCreateBody, VendorFileAddBody, VendorReconcileBody,
            WholeBidQaBody,
        )

        if task.kind == "ocr_extract":
            self.require_ocr_available()
        payload = self._task_payload(task.scope, task.task_id, actor)
        _emit_progress(2, "validate_inputs", f"开始 {task.kind}", 0)
        try:
            if task.kind == "phase2b_ingest":
                action = str(payload.get("action") or "")
                body = payload.get("body") or {}
                if action == "batch_create":
                    result = self.create_vendor_batch(
                        task.scope, VendorBatchCreateBody.model_validate(body), actor
                    )
                elif action == "file_add":
                    result = self.add_vendor_file(
                        task.scope, VendorFileAddBody.model_validate(body), actor
                    )
                else:
                    raise InvalidStateError("phase2b_ingest payload 动作非法", field="action")
            elif task.kind == "media_render":
                result = self.render_media_pages(
                    task.scope, MediaRenderBody.model_validate(payload.get("body") or {}), actor
                )
            elif task.kind == "ocr_extract":
                if assert_lease is None:
                    raise InvalidStateError("OCR 任务缺少有效的 Worker 租约", code="OCR_TASK_LEASE_LOST")
                result = self.extract_ocr_pages(
                    task.scope, OcrExtractBody.model_validate(payload.get("body") or {}), actor,
                    assert_lease=assert_lease,
                )
            elif task.kind == "vendor_reconciliation":
                result = self.reconcile_vendor(
                    task.scope, VendorReconcileBody.model_validate(payload.get("body") or {}), actor
                )
            elif task.kind == "external_technical_review":
                result = self.external_technical_review(
                    task.scope, ExternalReviewBody.model_validate(payload.get("body") or {}), actor
                )
            elif task.kind == "whole_bid_assembly_qa":
                result = self.whole_bid_assembly_qa(
                    task.scope, WholeBidQaBody.model_validate(payload.get("body") or {}), actor
                )
            else:
                raise InvalidStateError("未知 Phase 2b 任务类型", field="kind")
            _emit_progress(2, "commit", f"完成 {task.kind}", 0)
            result["_result_id"] = (
                result.get("review_run_id") or result.get("artifact_id")
                or result.get("batch_id") or result.get("source_doc_id")
                or result.get("attachment_id") or task.task_id
            )
            return result
        except Exception:
            _emit_progress(2, "commit", f"失败 {task.kind}", 0)
            raise
