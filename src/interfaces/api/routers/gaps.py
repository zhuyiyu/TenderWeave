"""Wave 3.5 HITL gap-question REST adapter."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from core.contracts.workbench_gaps import (
    GapApplyBody, GapBatchAnswerBody, GapDecisionBody, GapSyncBody,
)
from core.models import ActorContext
from interfaces.api.dependencies import _require_auth, _scope


def register(router: APIRouter, service) -> None:
    wb = service.workbench

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/gaps")
    def list_gaps(project_id: str, lot_id: str,
                  status: str | None = Query(default=None),
                  category: str | None = Query(default=None),
                  module_id: str | None = Query(default=None),
                  req_id: str | None = Query(default=None),
                  actor: ActorContext = Depends(_require_auth)):
        return wb.list_gaps(_scope(project_id, lot_id), actor, status=status,
                            category=category, module_id=module_id, req_id=req_id)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/gaps/sync")
    def sync_gaps(project_id: str, lot_id: str, body: GapSyncBody,
                  actor: ActorContext = Depends(_require_auth)):
        return wb.sync_gaps(_scope(project_id, lot_id), actor, body)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/gaps/export")
    def export_gaps(project_id: str, lot_id: str,
                    format: str = Query(default="json"),
                    status: str = Query(default="open,deferred_placeholder"),
                    actor: ActorContext = Depends(_require_auth)):
        return wb.export_gaps(_scope(project_id, lot_id), actor,
                              format=format, status=status)

    @router.patch("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/gaps/{gap_id}")
    def answer_gap(project_id: str, lot_id: str, gap_id: str, body: GapDecisionBody,
                   actor: ActorContext = Depends(_require_auth)):
        return wb.answer_gap(_scope(project_id, lot_id), actor, gap_id, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/gaps/batch-answer")
    def batch_answer(project_id: str, lot_id: str, body: GapBatchAnswerBody,
                     actor: ActorContext = Depends(_require_auth)):
        return wb.batch_answer_gaps(_scope(project_id, lot_id), actor, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/gaps/apply")
    def apply_gaps(project_id: str, lot_id: str, body: GapApplyBody,
                   actor: ActorContext = Depends(_require_auth)):
        return wb.apply_gap_decisions(_scope(project_id, lot_id), actor, body)
