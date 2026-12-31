"""Durable task write fences shared by worker and domain services."""

from contextlib import nullcontext
from pathlib import Path

from core.errors import InvalidStateError, StaleRevisionError
from core.models import Scope
from core.storage.business import dialect
from core.storage.contracts import ScopedConnection
from core.storage.db import open_project, utc_now


def advisory_lock_context(backend, scope: Scope):
    if backend is not None:
        return backend.advisory_lock(scope)
    return nullcontext()


def assert_task_epoch(backend, scope: Scope, task_id: str, epoch: int) -> None:
    if backend is not None:
        from core.storage.postgres.backend import EpochFencer

        EpochFencer(backend).assert_current(scope, task_id, epoch)


def execution_lease_context(backend, scope: Scope, task_id: str, epoch: int):
    if backend is not None:
        from core.storage.postgres.backend import execution_lease

        return execution_lease(scope, task_id, epoch)
    return nullcontext()


def assert_lease_current(backend) -> None:
    if backend is not None:
        backend.assert_lease_current()


def assert_ocr_lease(projects_root: Path, backend, scope: Scope, task_id: str, epoch: int) -> str:
    params = (scope.project_id, scope.lot_id, task_id)
    if backend is not None:
        try:
            with backend.scoped_transaction(scope, "task-worker") as conn:
                row = conn.execute(
                    "SELECT creator,state,owner_epoch FROM gaw_business.tasks "
                    "WHERE project_id=%s AND lot_id=%s AND task_id=%s", params,
                ).fetchone()
        except InvalidStateError as exc:
            if exc.field != "owner_epoch":
                raise
            raise _ocr_lease_lost() from None
    else:
        _, conn = open_project(projects_root, scope.project_id)
        try:
            row = conn.execute(
                "SELECT creator,state,owner_epoch FROM tasks WHERE project_id=? AND lot_id=? AND task_id=?",
                params,
            ).fetchone()
        finally:
            conn.close()
    if row is None or row["state"] != "running" or row["owner_epoch"] != epoch or not row["creator"]:
        raise _ocr_lease_lost()
    return str(row["creator"])


def _ocr_lease_lost() -> InvalidStateError:
    return InvalidStateError("OCR 任务的 Worker 租约已失效", code="OCR_TASK_LEASE_LOST")


def finish_paragraph_task(conn: ScopedConnection, scope: Scope, task_id: str, assist_id: str,
                          revision: int, owner_epoch: int | None, *, state: str,
                          error_code: str | None, error_message: str | None) -> None:
    updated = conn.execute(
        "UPDATE tasks SET state=?,revision=revision+1,updated_at=?,error_code=?,error_message=? "
        "WHERE project_id=? AND lot_id=? AND task_id=? AND result_id=? AND state='running' "
        "AND revision=? AND owner_epoch=?",
        (state, utc_now(), error_code, error_message,
         scope.project_id, scope.lot_id, task_id, assist_id, revision, owner_epoch),
    )
    if updated.rowcount != 1:
        raise StaleRevisionError("任务执行租约已变化", field="owner_epoch")
    dialect(conn).finish_work(conn, scope, task_id, failed=state == "failed")
