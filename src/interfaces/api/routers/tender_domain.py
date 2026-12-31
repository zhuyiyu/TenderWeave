"""V1.2.1 tender chapter/requirement domain correction routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from core.contracts.workbench_documents import (
    TenderChapterExtractBody, TenderChapterPatchBody, TenderPatchView, TenderRequirementPatchBody,
    TenderResumeBody, TenderWarningResolveBody, TenderWarningsView,
)
from core.models import ActorContext
from interfaces.api.dependencies import _require_auth, _scope


def register(router: APIRouter, service) -> None:
    wb = service.workbench

    @router.patch(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/chapters",
        response_model=TenderPatchView,
    )
    def tender_chapters(project_id: str, lot_id: str, body: TenderChapterPatchBody,
                        actor: ActorContext = Depends(_require_auth)):
        return wb.patch_tender_chapters(_scope(project_id, lot_id), actor, body)

    @router.patch(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/requirements/{req_id}",
        response_model=TenderPatchView,
    )
    def tender_requirement(project_id: str, lot_id: str, req_id: str,
                           body: TenderRequirementPatchBody,
                           actor: ActorContext = Depends(_require_auth)):
        return wb.patch_tender_requirement(_scope(project_id, lot_id), actor, req_id, body)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/chapters/{chapter_id}/extract",
        status_code=202,
    )
    def tender_chapter_extract(project_id: str, lot_id: str, chapter_id: str,
                               body: TenderChapterExtractBody,
                               actor: ActorContext = Depends(_require_auth)):
        return wb.tender.extract_chapter(
            _scope(project_id, lot_id), actor, chapter_id,
            operation_key=body.operation_key, bypass_cache=body.bypass_cache,
        )

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/warnings",
                response_model=TenderWarningsView)
    def tender_warnings(project_id: str, lot_id: str,
                        state: str = Query(default="open", pattern="^(open|included|dismissed|all)$"),
                        importance_level: str | None = Query(default=None, max_length=40),
                        baseline_revision: int | None = Query(default=None, ge=0),
                        actor: ActorContext = Depends(_require_auth)):
        return wb.tender.list_warnings(
            _scope(project_id, lot_id), actor, state=state,
            importance_level=importance_level, baseline_revision=baseline_revision,
        )

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/warnings/{warning_id}/resolve",
                 response_model=TenderWarningsView)
    def tender_warning_resolve(project_id: str, lot_id: str, warning_id: str,
                               body: TenderWarningResolveBody,
                               actor: ActorContext = Depends(_require_auth)):
        from core.services.workbench.rag_sync import sync_workbench_rag_index

        scope = _scope(project_id, lot_id)
        wb.tender.resolve_warning(scope, actor, warning_id, body)
        if body.action == "include":
            sync_workbench_rag_index(
                wb.repo, scope, actor, settings=service.settings,
                operation_id=f"warning-resolve:{str(body.operation_key)[:32]}",
                units_only=False,
            )
        return wb.tender.list_warnings(scope, actor, state="all")

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/resume",
                 status_code=202)
    def tender_resume(project_id: str, lot_id: str, body: TenderResumeBody,
                      actor: ActorContext = Depends(_require_auth)):
        return wb.tender.resume_ingest(
            _scope(project_id, lot_id), actor, checkpoint_id=body.checkpoint_id,
            bypass_cache=body.bypass_cache, operation_key=body.operation_key,
        )


