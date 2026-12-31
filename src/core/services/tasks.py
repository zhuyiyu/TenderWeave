"""Persistent task service (Phase 2a).

Task submission is durable and idempotent; execution is intentionally driven by
a worker/CLI adapter through `claim_next` and the existing Phase 1 workflow
services.  This keeps HTTP/MCP from owning business state.
"""

from __future__ import annotations

import functools
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from core.errors import InvalidInputError, InvalidStateError, NotFoundError
from core.models import ActorContext, Scope, WorkflowQuery
from core.contracts.workflow import (
    DecisionRequest,
    SubmitTask,
    TaskDecisionReceipt,
    TaskEventPage,
    TaskListQuery,
    TaskQuery,
    TaskView,
    ApprovalRef,
)
from core.packs.loader import PackRegistry
from core.services.common import load_repo, request_digest
from core.services.task_decisions import decide_task
from core.storage.business import task_store


def _serialized(fn):
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)

    return wrapper


class TaskService:
    def __init__(
        self,
        projects_root: Path,
        packs: PackRegistry,
        *,
        store: Any | None = None,
        core: Any | None = None,
    ) -> None:
        self.projects_root = projects_root.resolve()
        self.packs = packs
        self._lock = threading.RLock()
        self.store = store or task_store(self.projects_root)
        self.core = core
        self._view_cache: dict[tuple[str, str, str], Any] = {}
        self._event_cache: dict[tuple[str, str, str], list[Any]] = {}
        self._executing: set[tuple[str, str]] = set()
        self._deciding: set[tuple[str, str, str]] = set()
        # Graph callbacks can run with SQLite open while worker reads hold _lock.
        self._progress_lock = threading.Lock()
        self._progress_buffers: dict[tuple[str, str, str], list[tuple[dict[str, Any], str]]] = {}
        self._flush_locks: dict[tuple[str, str, str], threading.RLock] = {}

    def progress_reporter(self, scope: Scope, task_id: str, owner_epoch: int):
        key = (scope.project_id, scope.lot_id, task_id)
        lock = self._flush_lock(scope, task_id)
        with lock, self._progress_lock:
            current = self._progress_buffers.setdefault(key, [])
            current[:] = [
                item for item in current
                if int(item[0].get("owner_epoch", -1)) == int(owner_epoch)
            ]

        def report(stage: int, step: str, detail: str, elapsed_ms: int) -> None:
            payload = {
                "stage": int(stage),
                "step": str(step)[:32],
                "detail": " ".join(str(detail).split())[:160],
                "elapsed_ms": int(elapsed_ms),
                "task_id": task_id,
                "owner_epoch": int(owner_epoch),
            }
            with lock, self._progress_lock:
                self._progress_buffers.setdefault(key, []).append((payload, ""))

        return report

    def _flush_lock(self, scope: Scope, task_id: str) -> threading.RLock:
        key = (scope.project_id, scope.lot_id, task_id)
        with self._progress_lock:
            return self._flush_locks.setdefault(key, threading.RLock())

    def flush_progress(self, scope: Scope, task_id: str) -> bool:
        key = (scope.project_id, scope.lot_id, task_id)
        lock = self._flush_lock(scope, task_id)
        with lock:
            while True:
                with self._progress_lock:
                    buffer = self._progress_buffers.pop(key, [])
                if not buffer:
                    try:
                        self._event_cache[key] = list(self.store.events(scope, task_id))
                    except Exception:
                        pass
                    return True
                for index, (payload, _event_id) in enumerate(buffer):
                    written = False
                    for attempt in range(5):
                        try:
                            kwargs = {}
                            if getattr(self.store, "backend", None) is None:
                                kwargs["busy_timeout_ms"] = 0
                            self.store.append_event(
                                scope, task_id, "task_progress", "running", payload,
                                expected_epoch=int(payload.get("owner_epoch", 0)), **kwargs,
                            )
                            written = True
                            break
                        except InvalidStateError:
                            with self._progress_lock:
                                self._progress_buffers[key] = (
                                    buffer[index:] + self._progress_buffers.get(key, [])
                                )
                            raise
                        except Exception:
                            if attempt < 4:
                                time.sleep(0.02)
                    if not written:
                        with self._progress_lock:
                            self._progress_buffers[key] = (
                                buffer[index:] + self._progress_buffers.get(key, [])
                            )
                        return False

    def is_executing(self, scope: Scope) -> bool:
        return (scope.project_id, scope.lot_id) in self._executing

    def mark_executing(self, scope: Scope, executing: bool) -> None:
        key = (scope.project_id, scope.lot_id)
        if executing:
            self._executing.add(key)
        else:
            self._executing.discard(key)

    def _cache_task(self, task: Any) -> Any:
        self._view_cache[(task.scope.project_id, task.scope.lot_id, task.task_id)] = task
        return task

    def _cached_tasks(self, scope: Scope) -> list[Any]:
        key = (scope.project_id, scope.lot_id)
        return [item for (project, lot, _), item in self._view_cache.items()
                if (project, lot) == key]

    def _project_for_actor(self, task: TaskView, actor: ActorContext) -> TaskView:
        if task.approval is None or not task.approval.can_approve:
            return task
        allowed = bool(actor.can_approve)
        if allowed and self.core is not None:
            allowed = self.core.access.allowed(actor, task.scope, "workflow.review")
        if allowed:
            return task
        return task.model_copy(update={
            "approval": task.approval.model_copy(update={"can_approve": False}),
        })

    @_serialized
    def submit_task(self, scope: Scope, req: SubmitTask, actor: ActorContext) -> TaskView:
        paths, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            project = repo.get_project()
            pack = self.packs.load(project["pack_id"])
            if req.kind == "rerun":
                if not req.plan_id:
                    raise InvalidInputError("rerun 必须提供 plan_id", field="plan_id")
                repo.get_plan(scope, req.plan_id)
            if req.kind == "export":
                if not (req.export_profile_id and req.source_run_id and req.source_revision):
                    raise InvalidInputError(
                        "export 必须提供 export_profile_id/source_run_id/source_revision",
                        field="export_profile_id",
                    )
                repo.get_run(scope, req.source_run_id)
        finally:
            conn.close()
        digest = request_digest(
            {"scope": scope.model_dump(mode="json"), **req.model_dump(mode="json")}
        )
        task, _created = self.store.submit(
            scope=scope,
            creator=actor.operator,
            task_id=None,
            kind=req.kind,
            pack_id=pack.pack_id,
            pack_version=pack.version,
            operation_key=req.operation_key,
            request_digest=digest,
            plan_id=req.plan_id,
            export_profile_id=req.export_profile_id,
            source_run_id=req.source_run_id,
            source_revision=req.source_revision,
        )
        if req.payload is not None:
            from core.storage.db import transaction

            paths, conn, _ = load_repo(self.projects_root, scope, actor)
            try:
                with transaction(conn):
                    conn.execute(
                        """INSERT INTO phase2b_task_payloads(project_id,lot_id,task_id,payload_json,created_at)
                           VALUES(?,?,?,?,?)
                           ON CONFLICT(project_id,lot_id,task_id) DO UPDATE SET
                             payload_json=excluded.payload_json,created_at=excluded.created_at""",
                        (scope.project_id, scope.lot_id, task.task_id,
                         json.dumps(req.payload, ensure_ascii=False),
                         __import__("core.storage.db", fromlist=["utc_now"]).utc_now()),
                    )
            finally:
                conn.close()
        return self._cache_task(self._enrich(task, actor))

    def _enrich(self, task: TaskView, actor: ActorContext) -> TaskView:
        # A stored gate projection alone cannot authorize the current caller.
        if task.approval is not None and task.approval.can_approve:
            task = task.model_copy(update={
                "approval": task.approval.model_copy(update={"can_approve": False}),
            })
        if self.core is None or task.state != "waiting_review" or not task.run_id:
            return task
        try:
            view = self.core.get_workflow(
                WorkflowQuery(scope=task.scope, run_id=task.run_id), actor
            )
        except Exception:
            return task
        if view.pending is None:
            return task
        approval = ApprovalRef(
            checkpoint_id=view.pending.checkpoint_id,
            revision=view.pending.revision,
            stage_num=view.pending.stage,
            gate_type="checkpoint",
            can_approve=(
                view.pending.can_approve
                and actor.can_approve
                and self.core.access.allowed(actor, task.scope, "workflow.review")
            ),
            blocking_findings=[finding.model_dump(mode="json") for finding in view.blocking_findings],
        )
        return task.model_copy(
            update={"approval": approval, "stage_num": view.pending.stage}
        )

    @staticmethod
    def _actor_for() -> ActorContext:
        return ActorContext(operator="task-worker", approver=None, actor_type="worker")

    @_serialized
    def get_task(self, req: TaskQuery, actor: ActorContext) -> TaskView:
        cache_key = (req.scope.project_id, req.scope.lot_id)
        cached = self._view_cache.get((*cache_key, req.task_id))
        if cached is not None and cache_key in self._executing:
            return self._project_for_actor(cached, actor)
        return self._cache_task(
            self._enrich(self.store.get(req.scope, req.task_id), actor)
        )

    @_serialized
    def list_tasks(self, req: TaskListQuery, actor: ActorContext) -> list[TaskView]:
        cache_key = (req.scope.project_id, req.scope.lot_id)
        if cache_key in self._executing:
            items = self._cached_tasks(req.scope)
            if req.state:
                items = [item for item in items if item.state == req.state]
            items = [self._project_for_actor(item, actor) for item in items]
            return sorted(items, key=lambda item: item.updated_at, reverse=True)[: req.limit]
        items = [
            self._enrich(task, actor)
            for task in self.store.list_tasks(req.scope, state=req.state, limit=req.limit)
        ]
        for item in items:
            self._cache_task(item)
        return items

    @_serialized
    def events(self, req: TaskQuery, actor: ActorContext) -> TaskEventPage:
        key = (req.scope.project_id, req.scope.lot_id)
        if key in self._executing and (key[0], key[1], req.task_id) in self._event_cache:
            return TaskEventPage(items=list(self._event_cache[(key[0], key[1], req.task_id)]))
        page = TaskEventPage(items=self.store.events(req.scope, req.task_id))
        self._event_cache[(key[0], key[1], req.task_id)] = list(page.items)
        return page

    def append_event(
        self, scope: Scope, task_id: str, event_type: str, state: str,
        details: dict[str, Any] | None = None,
        *,
        expected_epoch: int | None = None,
        event_id: str | None = None,
    ):
        flush_lock = self._flush_lock(scope, task_id)
        with flush_lock:
            if not self.flush_progress(scope, task_id):
                raise InvalidStateError(
                    "进度事件尚未落库，禁止越序提交后续事件", field="task_progress"
                )
            event = self.store.append_event(
                scope, task_id, event_type, state, details,
                expected_epoch=expected_epoch, event_id=event_id,
            )
        key = (scope.project_id, scope.lot_id)
        if key in self._executing:
            self._event_cache[(scope.project_id, scope.lot_id, task_id)] = list(
                self.store.events(scope, task_id)
            )
        return event

    @_serialized
    def peek_next(self, scope: Scope) -> dict[str, Any] | None:
        peek = getattr(self.store, "peek_next", None)
        return peek(scope) if callable(peek) else None

    def claim_next_light(self, scope: Scope, owner_epoch: int) -> TaskView | None:
        claim = getattr(self.store, "claim_next_light", None)
        if not callable(claim):
            return None
        task = claim(scope, owner_epoch)
        if task is not None:
            self._cache_task(task)
            self._event_cache[(scope.project_id, scope.lot_id, task.task_id)] = list(
                self.store.events(scope, task.task_id)
            )
        return task

    def claim_next(self, scope: Scope, owner_epoch: int) -> TaskView | None:
        task = self.store.claim_next(scope, owner_epoch)
        if task is not None:
            self._cache_task(task)
            self._event_cache[(scope.project_id, scope.lot_id, task.task_id)] = list(
                self.store.events(scope, task.task_id)
            )
        return task

    def update_task(
        self,
        scope: Scope,
        task_id: str,
        expected_revision: int,
        state: str,
        *,
        expected_epoch: int | None = None,
        finish_work_state: str | None = None,
        finish_work_error: str | None = None,
        **fields: Any,
    ) -> TaskView:
        flush_lock = self._flush_lock(scope, task_id)
        with flush_lock:
            if not self.flush_progress(scope, task_id):
                raise InvalidStateError(
                    "进度事件尚未落库，禁止越序提交任务状态", field="task_progress"
                )
            return self._cache_task(self.store.update_task(
                scope,
                task_id,
                expected_revision,
                state,
                expected_epoch=expected_epoch,
                finish_work_state=finish_work_state,
                finish_work_error=finish_work_error,
                **fields,
            ))

    def process_next(self, *, owner_epoch: int | None = None) -> TaskView | None:
        from core.services.worker import TaskWorker

        return TaskWorker(self).process_next(owner_epoch=owner_epoch)

    def prepare_resume(
        self, scope: Scope, task_id: str, expected_revision: int, owner_epoch: int,
    ) -> TaskView:
        return self._cache_task(
            self.store.prepare_resume(scope, task_id, expected_revision, owner_epoch)
        )

    def finish_resume_work(
        self, scope: Scope, task_id: str, state: str, error: str | None = None,
        *, expected_epoch: int | None = None,
    ) -> None:
        self.store.finish_resume_work(
            scope, task_id, state, error, expected_epoch=expected_epoch
        )

    def claim_next_resume(
        self, scope: Scope, owner_epoch: int, older_than_seconds: int = 15,
    ) -> TaskView | None:
        task = self.store.claim_next_resume(scope, owner_epoch, older_than_seconds)
        if task is not None:
            self._cache_task(task)
            self._event_cache[(scope.project_id, scope.lot_id, task.task_id)] = list(
                self.store.events(scope, task.task_id)
            )
        return task

    def recover_resume(
        self, scope: Scope, older_than_seconds: int = 30,
        *, expected_epoch: int | None = None, owner_epoch: int | None = None,
    ) -> int:
        recover = getattr(self.store, "recover_resume", None)
        return (
            int(recover(
                scope, older_than_seconds,
                expected_epoch=expected_epoch, owner_epoch=owner_epoch,
            ))
            if callable(recover) else 0
        )

    def decide(
        self, scope: Scope, task_id: str, req: DecisionRequest, actor: ActorContext
    ) -> TaskDecisionReceipt:
        return decide_task(self, scope, task_id, req, actor)
