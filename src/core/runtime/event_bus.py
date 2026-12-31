"""EventBus abstraction: in-process default and PostgreSQL LISTEN/NOTIFY."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

from core.models import Scope
from core.services.workbench.events import WorkspaceEventRecord, sanitize_summary


@runtime_checkable
class EventBus(Protocol):
    def publish(self, event: WorkspaceEventRecord) -> None: ...

    def subscribe(
        self, *, org_id: str, project_id: str, lot_id: str, last_revision: int = 0
    ) -> Iterator[WorkspaceEventRecord]: ...


def _matches(event: WorkspaceEventRecord, org_id: str, project_id: str, lot_id: str) -> bool:
    return (
        str(event.org_id or "default") == str(org_id or "default")
        and str(event.project_id) == str(project_id)
        and str(event.lot_id) == str(lot_id)
    )


class InProcessEventBus:
    """Thread-safe in-process event bus with Last-Event-ID replay."""

    def __init__(self) -> None:
        self._events: list[WorkspaceEventRecord] = []
        self._condition = threading.Condition()
        self._closed = False

    def publish(self, event: WorkspaceEventRecord) -> WorkspaceEventRecord:
        from dataclasses import replace as _replace

        safe_summary = sanitize_summary(dict(event.summary)) or {}
        event = _replace(event, summary=dict(safe_summary))
        with self._condition:
            self._events.append(event)
            self._condition.notify_all()
        return event

    def subscribe(
        self, *, org_id: str, project_id: str, lot_id: str, last_revision: int = 0, timeout: float = 1.0
    ) -> Iterator[WorkspaceEventRecord]:
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        seen: set[str] = set()
        cursor = int(last_revision)
        while True:
            with self._condition:
                batch = [
                    event
                    for event in self._events
                    if _matches(event, org_id, project_id, lot_id)
                    and int(event.revision) > cursor
                    and event.event_id not in seen
                ]
                if batch:
                    for event in batch:
                        seen.add(event.event_id)
                        cursor = max(cursor, int(event.revision))
                    # Drain all currently available events then return.
                    output = list(batch)
                else:
                    output = []
            for event in output:
                yield event
            if output:
                return
            if self._closed:
                return
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return
            wait_for = 0.1 if remaining is None else min(0.1, remaining)
            with self._condition:
                if not self._events:
                    self._condition.wait(timeout=wait_for)

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()


class PgNotifyEventBus:
    """PostgreSQL LISTEN/NOTIFY event bus with coordinates-only payloads."""

    def __init__(self, backend: object) -> None:
        if isinstance(backend, str):
            from core.storage.postgres.backend import PostgresBackend

            backend = PostgresBackend(backend)
        self.backend = backend

    @staticmethod
    def _scope(event: WorkspaceEventRecord) -> Scope:
        return Scope(project_id=event.project_id, lot_id=event.lot_id, org_id=str(event.org_id or "default"))

    @staticmethod
    def _coordinate_payload(*, org_id: str, project_id: str, lot_id: str, revision: int, event_id: str = "") -> str:
        return json.dumps(
            {
                "org_id": str(org_id or "default"),
                "project_id": str(project_id),
                "lot_id": str(lot_id),
                "revision": int(revision),
                "event_id": str(event_id),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def notify(self, conn: object, event: WorkspaceEventRecord) -> None:
        conn.execute(
            "SELECT pg_notify('gaw_ws_events', %s)",
            (
                self._coordinate_payload(
                    org_id=event.org_id,
                    project_id=event.project_id,
                    lot_id=event.lot_id,
                    revision=event.revision,
                    event_id=event.event_id,
                ),
            ),
        )

    def publish(self, event: WorkspaceEventRecord) -> WorkspaceEventRecord:
        scope = self._scope(event)
        with self.backend.scoped_transaction(scope, str(event.actor_id or "service")) as conn:
            row = conn.execute(
                """SELECT COALESCE(MAX(revision),0) AS r
                   FROM gaw_business.workspace_events
                   WHERE project_id=%s AND lot_id=%s""",
                (scope.project_id, scope.lot_id),
            ).fetchone()
            revision = int(event.revision) if int(event.revision) > 0 else int(row["r"]) + 1
            created = event.created_at or datetime.now(UTC).isoformat().replace("+00:00", "Z")
            conn.execute(
                """INSERT INTO gaw_business.workspace_events(
                       org_id,project_id,lot_id,revision,event_id,event_type,module,
                       target_ids_json,summary_json,actor_type,actor_id,delegated_by,created_at)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (project_id,lot_id,revision) DO NOTHING""",
                (
                    scope.org_id,
                    scope.project_id,
                    scope.lot_id,
                    revision,
                    event.event_id,
                    event.event_type,
                    event.module,
                    json.dumps(list(event.target_ids), ensure_ascii=False),
                    json.dumps(dict(sanitize_summary(dict(event.summary)) or {}), ensure_ascii=False),
                    event.actor_type,
                    event.actor_id,
                    event.delegated_by,
                    created,
                ),
            )
            conn.execute(
                "SELECT pg_notify('gaw_ws_events', %s)",
                (self._coordinate_payload(
                    org_id=scope.org_id, project_id=scope.project_id, lot_id=scope.lot_id,
                    revision=revision, event_id=event.event_id,
                ),),
            )
        from dataclasses import replace

        return replace(event, revision=revision, created_at=created)

    @staticmethod
    def _record(row: object) -> WorkspaceEventRecord:
        def get(key: str, default: object = None) -> object:
            if isinstance(row, dict):
                return row.get(key, default)
            try:
                return row[key]  # type: ignore[index]
            except (KeyError, TypeError, IndexError):
                return default

        try:
            targets = json.loads(str(get("target_ids_json", "[]") or "[]"))
        except ValueError:
            targets = []
        try:
            summary = json.loads(str(get("summary_json", "{}") or "{}"))
        except ValueError:
            summary = {}
        return WorkspaceEventRecord(
            org_id=str(get("org_id", "default") or "default"),
            project_id=str(get("project_id", "")),
            lot_id=str(get("lot_id", "")),
            revision=int(get("revision", 0) or 0),
            event_id=str(get("event_id", "")),
            event_type=str(get("event_type", "")),
            module=str(get("module", "")),
            target_ids=tuple(str(item) for item in targets) if isinstance(targets, list) else (),
            summary=dict(summary) if isinstance(summary, dict) else {},
            actor_type=str(get("actor_type", "human") or "human"),
            actor_id=str(get("actor_id", "local_user") or "local_user"),
            delegated_by=(str(get("delegated_by")) if get("delegated_by") else None),
            created_at=str(get("created_at", "") or ""),
        )

    def _fetch_after(
        self, org_id: str, project_id: str, lot_id: str, last_revision: int, limit: int = 100
    ) -> list[WorkspaceEventRecord]:
        scope = Scope(project_id=project_id, lot_id=lot_id, org_id=org_id)
        with self.backend.scoped_transaction(scope, "listener") as conn:
            rows = conn.execute(
                """SELECT * FROM gaw_business.workspace_events
                   WHERE org_id=%s AND project_id=%s AND lot_id=%s AND revision > %s
                   ORDER BY revision ASC LIMIT %s""",
                (scope.org_id, scope.project_id, scope.lot_id, int(last_revision), int(limit)),
            ).fetchall()
        return [self._record(row) for row in rows]

    def subscribe(
        self, *, org_id: str, project_id: str, lot_id: str, last_revision: int = 0, timeout: float = 2.0
    ) -> Iterator[WorkspaceEventRecord]:
        listen_conn = self.backend.connect()
        cursor = int(last_revision)
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        try:
            try:
                listen_conn.autocommit = True
                listen_conn.execute("LISTEN gaw_ws_events")
            except Exception:
                pass
            while True:
                events = self._fetch_after(org_id, project_id, lot_id, cursor)
                if events:
                    for event in events:
                        cursor = max(cursor, int(event.revision))
                        yield event
                    return
                if deadline is not None and time.monotonic() >= deadline:
                    return
                remaining = 0.2 if deadline is None else min(0.2, max(0.01, deadline - time.monotonic()))
                notified = False
                try:
                    notifies = listen_conn.notifies(timeout=remaining, stop_after=1)
                    for _ in notifies:
                        notified = True
                        break
                except Exception:
                    time.sleep(remaining)
                if not notified and deadline is None:
                    continue
        finally:
            try:
                listen_conn.close()
            except Exception:
                pass


def event_bus_from_env() -> EventBus:
    mode = (os.environ.get("GAW_RUNTIME_BUS") or "inproc").strip().lower()
    if mode == "pg_notify":
        return PgNotifyEventBus(os.environ.get("GAW_DATABASE_URL") or os.environ.get("GAW_POSTGRES_DSN", ""))
    return InProcessEventBus()


__all__ = ["EventBus", "InProcessEventBus", "PgNotifyEventBus", "event_bus_from_env"]
