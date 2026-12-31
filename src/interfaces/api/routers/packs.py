"""API routes for packs."""

from __future__ import annotations

from fastapi import Depends
from fastapi import APIRouter

from core.errors import DomainError
from core.models import ActorContext
from core.services.core import CoreService
from interfaces.api.dependencies import _require_auth
from interfaces.api.error_projection import _handle_domain


def register(router: APIRouter, service: CoreService) -> None:
    @router.get("/api/v1/packs")
    def list_packs(actor: ActorContext = Depends(_require_auth)):
        try:
            service.access.authorize_global(actor, "pack.read")
            return service.list_pack_catalog()
        except DomainError as exc:
            return _handle_domain(exc)

    @router.get("/api/v1/packs/{pack_id}/versions/{version}")
    def get_pack(pack_id: str, version: str, actor: ActorContext = Depends(_require_auth)):
        try:
            service.access.authorize_global(actor, "pack.read")
            return service.get_pack_catalog(pack_id, version)
        except DomainError as exc:
            return _handle_domain(exc)
