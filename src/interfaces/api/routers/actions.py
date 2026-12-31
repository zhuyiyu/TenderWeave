"""ActionRegistry read-only manifest route."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from core.actions import global_registry
from interfaces.api.dependencies import _require_auth, parse_screen_context


def register(router: APIRouter, service: Any) -> None:
    del service

    @router.get("/api/v1/actions/manifest")
    def action_manifest(request: Request, actor=Depends(_require_auth)) -> dict[str, Any]:
        del actor
        screen = parse_screen_context(request)
        registry = global_registry()
        return {
            "actions": registry.export_pi_tool_manifest(),
            "cli": registry.project_cli_metadata(),
            "openapi_extensions": registry.project_openapi_extensions(),
            "screen_context": screen.model_dump() if screen is not None else None,
        }
