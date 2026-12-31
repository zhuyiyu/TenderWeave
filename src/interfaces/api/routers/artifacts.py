"""API routes for artifacts."""

from __future__ import annotations

from fastapi import Depends
from fastapi.responses import Response
from fastapi import APIRouter

from core.errors import DomainError
from core.models import ActorContext
from core.services.core import CoreService
from interfaces.api.dependencies import _require_auth, _scope
from interfaces.api.error_projection import _handle_domain


def register(router: APIRouter, service: CoreService) -> None:
    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/artifacts/{artifact_id}/preview")
    def preview_artifact(
        project_id: str,
        lot_id: str,
        artifact_id: str,
        actor: ActorContext = Depends(_require_auth),
    ):
        try:
            return service.preview_artifact_document(_scope(project_id, lot_id), artifact_id, actor)
        except DomainError as exc:
            return _handle_domain(exc)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/artifacts/{artifact_id}")
    def download_artifact(
        project_id: str,
        lot_id: str,
        artifact_id: str,
        actor: ActorContext = Depends(_require_auth),
    ):
        try:
            scope = _scope(project_id, lot_id)
            service.artifacts.authorize_read(scope, artifact_id, actor)
            artifact = service.get_artifact(scope, artifact_id, actor)
            data = service.read_artifact(scope, artifact_id, actor)
            if artifact.content_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
                suffix = ".xlsx" if artifact.artifact_role != "export_receipt" else ".json"
            elif artifact.content_type == "application/json":
                suffix = ".json"
            else:
                suffix = "-mapping.docx" if artifact.artifact_role == "source_mapping" else ".docx"
            return Response(
                content=data,
                media_type=artifact.content_type,
                headers={
                    "Content-Disposition": f'attachment; filename="{artifact.artifact_id}{suffix}"',
                    "X-Content-Type-Options": "nosniff",
                },
            )
        except DomainError as exc:
            return _handle_domain(exc)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/artifacts")
    def list_artifacts(
        project_id: str,
        lot_id: str,
        actor: ActorContext = Depends(_require_auth),
    ):
        try:
            return service.list_artifacts(_scope(project_id, lot_id), actor)
        except DomainError as exc:
            return _handle_domain(exc)
