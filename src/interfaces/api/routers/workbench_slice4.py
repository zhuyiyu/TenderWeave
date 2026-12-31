"""V1.2 slice-4 workbench routes (review graph, model pill, copilot)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request

from core.contracts.workbench import ModelStatus
from core.contracts.workbench_documents import (
    ReviewChecklistExportBody, ReviewResumeBody, ReviewRunV12Body, ReviewRunView,
    ReviewSanitizeBody,
)
from core.contracts.workbench import TaskReceipt
from core.models import ActorContext
from core.services.core import CoreService
from interfaces.api.dependencies import _require_auth, _scope


def register(router: APIRouter, service: CoreService) -> None:
    wb = service.workbench

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/review-runs",
                 status_code=202, response_model=TaskReceipt)
    def review_run_v12(project_id: str, lot_id: str, request: Request, body: ReviewRunV12Body,
                       actor: ActorContext = Depends(_require_auth)):
        if not getattr(getattr(request.app.state, "config", None), "enable_worker", False):
            from core.errors import UpstreamUnavailableError
            raise UpstreamUnavailableError("体检队列未启用，请先启动后台 Worker",
                                           code="WORKER_UNAVAILABLE", retryable=True)
        return wb.create_review_v12(_scope(project_id, lot_id), actor, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/review-runs/{report_id}/resume",
                 status_code=202, response_model=TaskReceipt)
    def review_resume_v12(project_id: str, lot_id: str, report_id: str, request: Request,
                          body: ReviewResumeBody, actor: ActorContext = Depends(_require_auth)):
        if not getattr(getattr(request.app.state, "config", None), "enable_worker", False):
            from core.errors import UpstreamUnavailableError
            raise UpstreamUnavailableError("体检队列未启用，请先启动后台 Worker",
                                           code="WORKER_UNAVAILABLE", retryable=True)
        return wb.resume_review_v12(_scope(project_id, lot_id), actor, report_id, body)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/review-runs/{report_id}",
                response_model=ReviewRunView)
    def review_get_v12(project_id: str, lot_id: str, report_id: str, cursor: str | None = None,
                       limit: int = Query(default=50, ge=1, le=200),
                       group: str | None = None,
                       actor: ActorContext = Depends(_require_auth)):
        return wb.review_v12(_scope(project_id, lot_id), actor, report_id,
                             cursor=cursor, limit=limit, group=group)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/review-runs/{report_id}/exports",
                 status_code=202, response_model=TaskReceipt)
    def review_export_checklist(project_id: str, lot_id: str, report_id: str,
                                body: ReviewChecklistExportBody,
                                actor: ActorContext = Depends(_require_auth)):
        return wb.export_review_checklist(_scope(project_id, lot_id), actor, report_id, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/review-runs/{report_id}/sanitized-copies",
                 status_code=202, response_model=TaskReceipt)
    def review_sanitize_copy(project_id: str, lot_id: str, report_id: str,
                             body: ReviewSanitizeBody,
                             actor: ActorContext = Depends(_require_auth)):
        return wb.sanitize_review_docx(_scope(project_id, lot_id), actor, report_id, body)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/model-status",
                response_model=ModelStatus)
    def model_status(project_id: str, lot_id: str, slot: str = Query(...),
                     actor: ActorContext = Depends(_require_auth)):
        return wb.model_status(_scope(project_id, lot_id), actor, slot)
