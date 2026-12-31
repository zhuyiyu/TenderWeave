"""Workbench dashboard, task queue and event stream methods (S2.02)."""

from __future__ import annotations

import json
import time
from typing import Any, cast

from core.models import ActorContext, Scope


class TaskEventsMixin:
    dashboard: Any
    repo: Any
    events: Any

    def list_dashboard(
        self, actor: ActorContext, *, query: str | None = None, limit: int = 20, cursor: str | None = None
    ) -> dict[str, Any]:
        return self.dashboard.list_dashboard(actor, query=query, limit=limit, cursor=cursor)

    def view(self, scope: Scope, actor: ActorContext) -> dict[str, Any]:
        return self.dashboard.workbench(scope, actor)

    def set_deadline(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        return self.dashboard.set_deadline(scope, actor, body)

    def save_resume(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        return self.dashboard.save_resume(scope, actor, body)

    def create_quick(self, actor: ActorContext, body) -> dict[str, Any]:
        return self.dashboard.create_quick(actor, body)

    def promote(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        return self.dashboard.promote(scope, actor, body)

    def get_task(self, scope: Scope, actor: ActorContext, task_id: str) -> dict[str, Any]:
        return self.repo.task(scope, actor, task_id)

    def list_tasks(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        zone_id: str | None = None,
        state: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            sql = "SELECT * FROM workbench_tasks WHERE project_id=? AND lot_id=?"
            params: list[Any] = [scope.project_id, scope.lot_id]
            if zone_id:
                sql += " AND zone_id=?"
                params.append(zone_id)
            if state:
                sql += " AND state=?"
                params.append(state)
            sql += " ORDER BY updated_at DESC"
            items = [self.repo._task_row(row) for row in conn.execute(sql, tuple(params))]
            from core.services.workbench.pagination import paginate

            page, next_cursor = paginate(items, cursor, limit, lambda item: item["task_id"])
            return {"items": page, "next_cursor": next_cursor}

    def task_events(
        self, scope: Scope, actor: ActorContext, task_id: str, last_event_id: str | None
    ) -> list[dict[str, Any]]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            return self.repo.task_events(conn, scope, task_id, last_event_id)

    def task_event_stream(self, scope: Scope, actor: ActorContext, task_id: str, last_event_id: str | None):
        if last_event_id:
            with self.repo.open(scope, actor) as (_paths, conn, _repo):
                known = {
                    row[0]
                    for row in conn.execute(
                        "SELECT event_id FROM workbench_task_events WHERE project_id=? AND lot_id=? AND task_id=?",
                        (scope.project_id, scope.lot_id, task_id),
                    ).fetchall()
                }
            if last_event_id not in known:
                yield "event: resync\ndata: {}\n\n"
                return
        cursor = last_event_id
        deadline = time.monotonic() + 30.0
        last_heartbeat = time.monotonic()
        while time.monotonic() < deadline:
            events = self.task_events(scope, actor, task_id, cursor)
            for event in events:
                cursor = event["event_id"]
                payload = {
                    "event_id": event["event_id"],
                    "task_id": event["task_id"],
                    "scope": event["scope"],
                    "zone_id": event["zone_id"],
                    "revision": event["revision"],
                    "occurred_at": event["occurred_at"].isoformat().replace("+00:00", "Z"),
                    "type": event["type"],
                    "state": event["state"],
                    "progress": event.get("progress"),
                    "notice": event.get("notice"),
                    "error": event.get("error"),
                }
                yield f"id: {event['event_id']}\nevent: task\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            state = self.get_task(scope, actor, task_id)["state"]
            if state in {"completed", "failed", "superseded", "cancelled"}:
                return
            if time.monotonic() - last_heartbeat >= 10.0:
                last_heartbeat = time.monotonic()
                yield ": heartbeat\n\n"
            time.sleep(0.5)
        yield "event: resync\ndata: {}\n\n"

    def simple_task(
        self,
        scope: Scope,
        actor: ActorContext,
        kind: str,
        zone_id: str,
        operation_key: str,
        *,
        subject: tuple[str, str] | None = None,
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            return self.repo.create_task(
                conn,
                scope,
                actor,
                kind=kind,
                zone_id=zone_id,
                operation_key=operation_key,
                subject=subject,
                result=result,
            )

    def _emit_workspace_event(
        self,
        scope: Scope,
        actor: ActorContext,
        event_type: str,
        module: str,
        target_ids: list[str],
        summary: dict[str, Any],
    ) -> None:
        try:
            with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
                self.events.emit(
                    conn,
                    scope,
                    actor,
                    event_type=cast(Any, event_type),
                    module=cast(Any, module),
                    target_ids=target_ids,
                    summary=summary,
                )
        except Exception:
            pass
