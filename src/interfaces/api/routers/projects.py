"""API routes for projects."""

from __future__ import annotations

from fastapi import Depends, Query
from fastapi import APIRouter

from core.errors import DomainError
from core.models import ActorContext, CreateLot, CreateProject, ListLots, ListProjects, Scope
from core.services.core import CoreService
from interfaces.api.dependencies import _require_auth
from interfaces.api.error_projection import _handle_domain
from interfaces.api.request_models import LotCreateBody


def register(router: APIRouter, service: CoreService) -> None:
    @router.get("/api/v1/projects")
    def list_projects(
        limit: int = Query(default=100, ge=1, le=500),
        actor: ActorContext = Depends(_require_auth),
    ):
        page = service.list_projects(ListProjects(limit=limit), actor)
        if service.access.enforce:
            page = page.model_copy(
                update={
                    "items": [
                        project
                        for project in page.items
                        if service.access.visible_project(actor, project.project_id)
                    ]
                }
            )
        return page

    @router.post("/api/v1/projects", status_code=201)
    def create_project(body: CreateProject, actor: ActorContext = Depends(_require_auth)):
        try:
            service.access.authorize_global(actor, "project.create")
            return service.create_project(body, actor)
        except DomainError as exc:
            return _handle_domain(exc)

    @router.get("/api/v1/projects/{project_id}/lots")
    def list_lots(project_id: str, actor: ActorContext = Depends(_require_auth)):
        try:
            page = service.list_lots(ListLots(project_id=project_id), actor)
            if service.access.enforce:
                page = page.model_copy(
                    update={
                        "items": [
                            lot
                            for lot in page.items
                            if service.access.allowed(
                                actor,
                                Scope(project_id=project_id, lot_id=lot.lot_id),
                                "lot.read",
                            )
                        ]
                    }
                )
            return page
        except DomainError as exc:
            return _handle_domain(exc)

    @router.post("/api/v1/projects/{project_id}/lots", status_code=201)
    def create_lot(
        project_id: str,
        body: LotCreateBody,
        actor: ActorContext = Depends(_require_auth),
    ):
        try:
            service.access.authorize_global(actor, "project.manage")
            return service.create_lot(
                CreateLot(project_id=project_id, lot_id=body.lot_id, name=body.name), actor
            )
        except DomainError as exc:
            return _handle_domain(exc)
