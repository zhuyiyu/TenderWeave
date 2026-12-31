"""Task-store port shared by SQLite and PostgreSQL Phase 2 backends."""

from __future__ import annotations

from typing import Protocol

from core.models import Scope
from core.contracts.workflow import TaskEvent, TaskView


class TaskStore(Protocol):
    def submit(
        self,
        *,
        scope: Scope,
        creator: str,
        task_id: str,
        kind: str,
        pack_id: str,
        pack_version: str,
        operation_key: str,
        request_digest: str,
        plan_id: str | None = None,
    ) -> tuple[TaskView, bool]: ...

    def get(self, scope: Scope, task_id: str) -> TaskView: ...

    def list_tasks(self, scope: Scope, state: str | None = None, limit: int = 50) -> list[TaskView]: ...

    def events(self, scope: Scope, task_id: str) -> list[TaskEvent]: ...

    def claim_next(self, scope: Scope, owner_epoch: int) -> TaskView | None: ...

    def update_task(
        self,
        scope: Scope,
        task_id: str,
        expected_revision: int,
        state: str,
        **fields: object,
    ) -> TaskView: ...
