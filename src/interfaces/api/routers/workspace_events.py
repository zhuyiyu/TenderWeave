"""Read-only workspace_events SSE endpoint."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

from core.errors import ScopeDeniedError
from interfaces.api.dependencies import _authenticate, _require_auth, _scope


def register(router: APIRouter, service: Any) -> None:
    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/events")
    async def workspace_events(
        request: Request,
        project_id: str,
        lot_id: str,
        after_revision: int = Query(default=0, ge=0),
        heartbeat_secs: float = Query(default=15.0, ge=1.0, le=60.0),
        max_seconds: int = Query(default=300, ge=5, le=600),
        actor: Any = Depends(_require_auth),
    ) -> StreamingResponse:
        del actor
        authenticated = _authenticate(request)
        actor_ctx = authenticated.actor()
        scope = _scope(project_id, lot_id)
        service.access.authorize(actor_ctx, scope, "lot.read")
        raw_last = request.headers.get("last-event-id")
        cursor = after_revision
        invalid_cursor = False
        explicit_cursor = False
        if raw_last is not None and raw_last.strip() != "":
            explicit_cursor = True
            text = raw_last.strip()
            if text.isdigit():
                cursor = int(text)
            else:
                invalid_cursor = True

        async def event_stream():
            nonlocal cursor, invalid_cursor, explicit_cursor
            deadline = time.monotonic() + float(max_seconds)
            last_heartbeat = time.monotonic()
            bus = service.workbench.events
            resynced = False
            while True:
                if await request.is_disconnected():
                    return
                principal = request.app.state.auth.resolve(authenticated.token)
                if principal is None:
                    return
                try:
                    service.access.authorize(actor_ctx, scope, "lot.read")
                except ScopeDeniedError:
                    return
                if invalid_cursor or (
                    explicit_cursor and cursor < bus.min_retained_revision(scope, actor_ctx)
                ):
                    page = bus.list_after(scope, actor_ctx, after_revision=0, limit=1)
                    yield "event: resync\n" + "data: " + json.dumps(
                        {"reason": "cursor_out_of_window",
                         "latest_revision": page.latest_revision}, ensure_ascii=False) + "\n\n"
                    cursor = page.latest_revision
                    explicit_cursor = False
                    invalid_cursor = False
                    resynced = True
                page = bus.list_after(scope, actor_ctx, after_revision=cursor, limit=100)
                if page.items:
                    for record in page.items:
                        payload = {
                            "revision": record.revision,
                            "event_id": record.event_id,
                            "event_type": record.event_type,
                            "module": record.module,
                            "target_ids": list(record.target_ids),
                            "summary": record.summary,
                            "actor_type": record.actor_type,
                            "actor_id": record.actor_id,
                            "created_at": record.created_at,
                        }
                        yield (f"id: {record.revision}\n"
                               f"event: workspace\n"
                               f"data: {json.dumps(payload, ensure_ascii=False)}\n\n")
                        cursor = record.revision
                    last_heartbeat = time.monotonic()
                else:
                    now = time.monotonic()
                    if now - last_heartbeat >= float(heartbeat_secs):
                        yield ": heartbeat\n\n"
                        last_heartbeat = now
                    await asyncio.sleep(0.2)
                if time.monotonic() >= deadline:
                    return
                if resynced and page.items:
                    resynced = False
        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)
