"""REQ-12 clean-context fresh review API routes."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from interfaces.api.dependencies import _require_auth, _scope


class FreshReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_scope: Literal["chapter", "full"]
    module_id: str | None = None
    file_path: str | None = None
    max_rounds: int = 2


class ApplyObjectiveFixesBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fix_ids: list[str] = Field(default_factory=list)
    expected_revision: int | None = None


class UndoObjectiveFixesBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    snapshot_id: str


def register(router: APIRouter, service: Any) -> None:
    wb = service.workbench

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/review/fresh-check")
    def fresh_check(project_id: str, lot_id: str, body: FreshReviewBody,
                    actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.run_fresh_check(_scope(project_id, lot_id), actor, **body.model_dump())

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/review/fresh-check/{run_id}")
    def fresh_check_get(project_id: str, lot_id: str, run_id: str,
                        actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.get_fresh_review(_scope(project_id, lot_id), actor, run_id)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/review/fresh-check/{run_id}/apply-objective-fixes")
    def fresh_apply_fixes(project_id: str, lot_id: str, run_id: str, body: ApplyObjectiveFixesBody,
                          actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.apply_review_objective_fixes(_scope(project_id, lot_id), actor, run_id, body.model_dump())

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/review/fresh-check/{run_id}/undo-objective-fixes")
    def fresh_undo_fixes(project_id: str, lot_id: str, run_id: str, body: UndoObjectiveFixesBody,
                         actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.undo_review_objective_fixes(_scope(project_id, lot_id), actor, run_id, body.model_dump())
