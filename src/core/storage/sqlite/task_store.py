"""SQLite TaskStore for Phase 2 persistent tasks."""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

from core.errors import IdempotencyConflictError, InvalidStateError, NotFoundError
from core.models import Scope
from core.contracts.workflow import ApprovalRef, TaskEvent, TaskView
from core.storage.db import (
    ProjectPaths,
    open_project,
    parse_utc,
    transaction,
    utc_now,
)
from core.storage.repository import dumps, loads


def _task_id() -> str:
    return f"TASK-{uuid.uuid4().hex[:20]}"


def _event_id() -> str:
    return f"EVT-{uuid.uuid4().hex[:20]}"


class SqliteTaskStore:
    def __init__(self, projects_root: Path) -> None:
        self.projects_root = projects_root.resolve()

    def _open(self, scope: Scope):
        return open_project(self.projects_root, scope.project_id)

    def _row_to_view(self, scope: Scope, row: sqlite3.Row) -> TaskView:
        approval = None
        if row["state"] == "waiting_review" and row["checkpoint_id"]:
            approval = ApprovalRef(
                checkpoint_id=row["checkpoint_id"],
                revision=int(row["checkpoint_revision"] or 1),
                stage_num=int(row["stage_num"] or 1),
                gate_type="checkpoint",
                can_approve=bool(row["can_approve"]),
            )
        return TaskView(
            scope=scope,
            task_id=row["task_id"],
            kind=row["kind"],
            state=row["state"],
            revision=int(row["revision"]),
            pack_id=row["pack_id"],
            pack_version=row["pack_version"],
            operation_key=row["operation_key"],
            run_id=row["run_id"],
            plan_id=row["plan_id"],
            stage_num=row["stage_num"],
            approval=approval,
            result_id=row["result_id"],
            export_profile_id=row["export_profile_id"],
            source_run_id=row["source_run_id"],
            source_revision=row["source_revision"],
            error_code=row["error_code"],
            error_message=row["error_message"],
            updated_at=parse_utc(row["updated_at"]),
        )

    def _get_on(self, conn: sqlite3.Connection, scope: Scope, task_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM tasks WHERE project_id=? AND lot_id=? AND task_id=?",
            (scope.project_id, scope.lot_id, task_id),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"任务不存在: {task_id}", field="task_id")
        return row

    def submit(
        self,
        *,
        scope: Scope,
        creator: str,
        task_id: str | None,
        kind: str,
        pack_id: str,
        pack_version: str,
        operation_key: str,
        request_digest: str,
        plan_id: str | None = None,
        export_profile_id: str | None = None,
        source_run_id: str | None = None,
        source_revision: int | None = None,
    ) -> tuple[TaskView, bool]:
        paths, conn = self._open(scope)
        try:
            with transaction(conn):
                existing = conn.execute(
                    """SELECT * FROM tasks WHERE project_id=? AND lot_id=? AND creator=?
                       AND kind=? AND operation_key=?""",
                    (scope.project_id, scope.lot_id, creator, kind, operation_key),
                ).fetchone()
                if existing is not None:
                    if existing["request_digest"] != request_digest:
                        raise IdempotencyConflictError(
                            "同一 operation_key 提交了不同任务请求"
                        )
                    return self._row_to_view(scope, existing), False
                if kind in {"start", "rerun"}:
                    states = (
                        ("queued", "running", "waiting_review")
                        if kind == "start"
                        else ("queued", "running")
                    )
                    placeholders = ",".join("?" for _ in states)
                    active = conn.execute(
                        f"""SELECT 1 FROM tasks WHERE project_id=? AND lot_id=?
                            AND kind IN ('start','rerun') AND state IN ({placeholders}) LIMIT 1""",
                        (scope.project_id, scope.lot_id, *states),
                    ).fetchone()
                    if active is not None:
                        raise InvalidStateError(
                            "该标包已有运行中的工作流任务，请等待完成或人工审批后再试",
                            field="operation_key",
                        )
                    if kind == "start":
                        active_run = conn.execute(
                            """SELECT 1 FROM workflow_runs WHERE project_id=? AND lot_id=?
                               AND status IN ('queued','running','waiting_review') LIMIT 1""",
                            (scope.project_id, scope.lot_id),
                        ).fetchone()
                        if active_run is not None:
                            raise InvalidStateError(
                                "该标包已有运行中的工作流，请勿重复启动",
                                field="operation_key",
                            )
                task_id = task_id or _task_id()
                now = utc_now()
                conn.execute(
                    """INSERT INTO tasks(project_id,lot_id,task_id,kind,creator,run_id,plan_id,
                           pack_id,pack_version,state,revision,operation_key,request_digest,
                           next_attempt_at,owner_epoch,error_code,error_message,checkpoint_id,
                           checkpoint_revision,stage_num,result_id,export_profile_id,source_run_id,
                           source_revision,can_approve,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        scope.project_id,
                        scope.lot_id,
                        task_id,
                        kind,
                        creator,
                        None,
                        plan_id,
                        pack_id,
                        pack_version,
                        "queued",
                        1,
                        operation_key,
                        request_digest,
                        now,
                        0,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        export_profile_id,
                        source_run_id,
                        source_revision,
                        0,
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """INSERT INTO task_work(project_id,lot_id,task_id,work_id,kind,target_id,
                           state,attempt,not_before,last_error,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        scope.project_id,
                        scope.lot_id,
                        task_id,
                        f"WORK-{uuid.uuid4().hex[:20]}",
                        kind,
                        None,
                        "pending",
                        0,
                        now,
                        None,
                        now,
                        now,
                    ),
                )
                self._append_event_on(
                    conn, scope, task_id, "task_submitted", "queued", 1, {"kind": kind}
                )
                from core.security.audit_envelope import build_audit_envelope
                from core.models import ActorContext

                audit_env = build_audit_envelope(
                    ActorContext(operator=creator, org_id=scope.org_id), scope=scope,
                    request_id=operation_key,
                )
                conn.execute(
                    """INSERT INTO audit_logs(project_id,lot_id,audit_id,event_type,target_type,
                           target_id,operator,operation_key,request_digest,details_json,occurred_at,
                           org_id,actor_id,actor_type,trace_id,delegated_by)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        scope.project_id,
                        scope.lot_id,
                        f"AUD-{uuid.uuid4().hex[:20]}",
                        "task_submitted",
                        "task",
                        task_id,
                        creator,
                        operation_key,
                        request_digest,
                        dumps({"kind": kind, "pack_id": pack_id}),
                        now,
                        audit_env["org_id"], audit_env["actor_id"], audit_env["actor_type"],
                        audit_env["trace_id"], audit_env["delegated_by"],
                    ),
                )
            row = self._get_on(conn, scope, task_id)
            return self._row_to_view(scope, row), True
        finally:
            conn.close()

    def _append_event_on(
        self,
        conn: sqlite3.Connection,
        scope: Scope,
        task_id: str,
        event_type: str,
        state: str,
        revision: int,
        details: dict | None = None,
        *,
        event_id: str | None = None,
    ) -> None:
        conn.execute(
            """INSERT INTO task_events(project_id,lot_id,task_id,event_id,revision,
                   event_type,state,occurred_at,details_json) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                scope.project_id,
                scope.lot_id,
                task_id,
                event_id or _event_id(),
                revision,
                event_type,
                state,
                utc_now(),
                dumps(details or {}),
            ),
        )

    def open_event_connection(self, scope: Scope):
        paths, conn = self._open(scope)
        # Progress is best effort while a graph transaction is active; never
        # block the graph waiting for the write lock.
        conn.execute("PRAGMA busy_timeout=0")
        return conn

    def append_event_on(
        self, conn, scope: Scope, task_id: str, event_type: str, state: str,
        details: dict | None = None, *, expected_epoch: int | None = None,
        event_id: str | None = None,
    ) -> TaskEvent:
        with transaction(conn):
            task_row = self._get_on(conn, scope, task_id)
            if expected_epoch is not None and int(task_row["owner_epoch"]) != int(expected_epoch):
                raise InvalidStateError("任务 owner_epoch 已失效，拒绝旧进度写入", field="owner_epoch")
            row = conn.execute(
                "SELECT COALESCE(MAX(revision),0)+1 AS next_revision FROM task_events "
                "WHERE project_id=? AND lot_id=? AND task_id=?",
                (scope.project_id, scope.lot_id, task_id),
            ).fetchone()
            revision = int(row["next_revision"])
            event_id = event_id or _event_id()
            self._append_event_on(
                conn, scope, task_id, event_type, state, revision, details,
                event_id=event_id,
            )
            conn.execute(
                "UPDATE tasks SET updated_at=? WHERE project_id=? AND lot_id=? AND task_id=?",
                (utc_now(), scope.project_id, scope.lot_id, task_id),
            )
            return TaskEvent(
                scope=scope, task_id=task_id, event_id=event_id, revision=revision,
                event_type=event_type, state=state,
                occurred_at=parse_utc(utc_now()), details=details or {},
            )

    def append_event(
        self, scope: Scope, task_id: str, event_type: str, state: str,
        details: dict | None = None,
        *,
        expected_epoch: int | None = None,
        event_id: str | None = None,
        busy_timeout_ms: int | None = None,
    ) -> TaskEvent:
        paths, conn = self._open(scope)
        try:
            if busy_timeout_ms is not None:
                conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
            with transaction(conn):
                task_row = self._get_on(conn, scope, task_id)
                if expected_epoch is not None and int(task_row["owner_epoch"]) != int(expected_epoch):
                    raise InvalidStateError("任务 owner_epoch 已失效，拒绝旧进度写入", field="owner_epoch")
                row = conn.execute(
                    "SELECT COALESCE(MAX(revision),0)+1 AS next_revision FROM task_events "
                    "WHERE project_id=? AND lot_id=? AND task_id=?",
                    (scope.project_id, scope.lot_id, task_id),
                ).fetchone()
                revision = int(row["next_revision"])
                event_id = event_id or _event_id()
                self._append_event_on(
                    conn, scope, task_id, event_type, state, revision, details,
                    event_id=event_id,
                )
                conn.execute(
                    "UPDATE tasks SET updated_at=? WHERE project_id=? AND lot_id=? AND task_id=?",
                    (utc_now(), scope.project_id, scope.lot_id, task_id),
                )
                return TaskEvent(
                    scope=scope, task_id=task_id, event_id=event_id, revision=revision,
                    event_type=event_type, state=state,
                    occurred_at=parse_utc(utc_now()), details=details or {},
                )
        finally:
            conn.close()

    def prepare_resume(
        self, scope: Scope, task_id: str, expected_revision: int, owner_epoch: int,
    ) -> TaskView:
        paths, conn = self._open(scope)
        try:
            with transaction(conn):
                now = utc_now()
                cur = conn.execute(
                    """UPDATE tasks SET state='running', revision=revision+1, owner_epoch=?,
                       next_attempt_at=NULL, updated_at=?
                       WHERE project_id=? AND lot_id=? AND task_id=? AND revision=?
                       AND state='waiting_review'""",
                    (owner_epoch, now, scope.project_id, scope.lot_id, task_id, expected_revision),
                )
                if cur.rowcount != 1:
                    raise InvalidStateError("任务状态或 revision 冲突，无法推进续跑", field="expected_revision")
                conn.execute(
                    "DELETE FROM task_work WHERE project_id=? AND lot_id=? AND task_id=? AND kind='resume'",
                    (scope.project_id, scope.lot_id, task_id),
                )
                conn.execute(
                    """INSERT INTO task_work(project_id,lot_id,task_id,work_id,kind,target_id,
                       state,attempt,not_before,last_error,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, task_id, f"WORK-{uuid.uuid4().hex[:20]}",
                     "resume", None, "running", 1, now, None, now, now),
                )
                row = self._get_on(conn, scope, task_id)
                event_row = conn.execute(
                    "SELECT COALESCE(MAX(revision),0)+1 AS next_revision FROM task_events "
                    "WHERE project_id=? AND lot_id=? AND task_id=?",
                    (scope.project_id, scope.lot_id, task_id),
                ).fetchone()
                self._append_event_on(
                    conn, scope, task_id, "task_resume_started", "running",
                    int(event_row["next_revision"]), {"owner_epoch": owner_epoch},
                )
            return self._row_to_view(scope, self._get_on(conn, scope, task_id))
        finally:
            conn.close()

    def claim_next_resume(
        self, scope: Scope, owner_epoch: int, older_than_seconds: int = 15,
    ) -> TaskView | None:
        from datetime import UTC, datetime, timedelta

        paths, conn = self._open(scope)
        try:
            with transaction(conn):
                cutoff = (datetime.now(UTC) - timedelta(seconds=older_than_seconds)).replace(
                    microsecond=0
                ).isoformat().replace("+00:00", "Z")
                row = conn.execute(
                    """SELECT t.*, w.work_id AS resume_work_id
                       FROM tasks t
                       JOIN workflow_runs r ON r.project_id=t.project_id
                       AND r.lot_id=t.lot_id AND r.run_id=t.run_id
                       LEFT JOIN task_work w ON w.project_id=t.project_id
                       AND w.lot_id=t.lot_id AND w.task_id=t.task_id
                       AND w.kind='resume' AND w.state='running'
                       WHERE t.project_id=? AND t.lot_id=? AND t.updated_at < ?
                       AND (
                         (
                           t.state='running' AND w.work_id IS NOT NULL
                           AND (
                             r.status IN ('queued','running')
                             OR (
                               r.status='waiting_review'
                               AND EXISTS (
                                 SELECT 1 FROM checkpoints c WHERE c.project_id=r.project_id
                                 AND c.lot_id=r.lot_id AND c.run_id=r.run_id
                                 AND c.status='decision_recorded'
                               )
                               AND NOT EXISTS (
                                 SELECT 1 FROM checkpoints c2 WHERE c2.project_id=r.project_id
                                 AND c2.lot_id=r.lot_id AND c2.run_id=r.run_id
                                 AND c2.status IN ('awaiting_interrupt','pending')
                               )
                             )
                           )
                         )
                         OR (
                           t.state='waiting_review' AND w.work_id IS NULL
                           AND r.status='waiting_review'
                           AND EXISTS (
                             SELECT 1 FROM checkpoints c3 WHERE c3.project_id=r.project_id
                             AND c3.lot_id=r.lot_id AND c3.run_id=r.run_id
                             AND c3.status='decision_recorded'
                             AND c3.decided_at IS NOT NULL AND c3.decided_at < ?
                           )
                           AND NOT EXISTS (
                             SELECT 1 FROM checkpoints c4 WHERE c4.project_id=r.project_id
                             AND c4.lot_id=r.lot_id AND c4.run_id=r.run_id
                             AND c4.status IN ('awaiting_interrupt','pending')
                           )
                           AND NOT EXISTS (
                             SELECT 1 FROM task_work w2 WHERE w2.project_id=t.project_id
                             AND w2.lot_id=t.lot_id AND w2.task_id=t.task_id
                             AND w2.kind='resume' AND w2.state='running'
                           )
                         )
                       )
                       ORDER BY t.updated_at LIMIT 1""",
                    (scope.project_id, scope.lot_id, cutoff, cutoff),
                ).fetchone()
                if row is None:
                    return None
                now = utc_now()
                if row["state"] == "waiting_review":
                    cur = conn.execute(
                        """UPDATE tasks SET state='running', revision=revision+1,
                           owner_epoch=?, updated_at=?
                           WHERE project_id=? AND lot_id=? AND task_id=? AND revision=?
                           AND state='waiting_review'""",
                        (owner_epoch, now, scope.project_id, scope.lot_id,
                         row["task_id"], int(row["revision"])),
                    )
                    if cur.rowcount != 1:
                        return None
                    work_id = f"WORK-{uuid.uuid4().hex[:20]}"
                    conn.execute(
                        """INSERT INTO task_work(project_id,lot_id,task_id,work_id,kind,target_id,
                           state,attempt,not_before,last_error,created_at,updated_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (scope.project_id, scope.lot_id, row["task_id"], work_id,
                         "resume", None, "running", 1, now, None, now, now),
                    )
                else:
                    cur = conn.execute(
                        """UPDATE tasks SET owner_epoch=?, revision=revision+1, updated_at=?
                           WHERE project_id=? AND lot_id=? AND task_id=? AND revision=?""",
                        (owner_epoch, now, scope.project_id, scope.lot_id,
                         row["task_id"], int(row["revision"])),
                    )
                    if cur.rowcount != 1:
                        return None
                    work_id = row["resume_work_id"]
                    conn.execute(
                        """UPDATE task_work SET attempt=attempt+1, updated_at=?
                           WHERE project_id=? AND lot_id=? AND task_id=? AND work_id=?""",
                        (now, scope.project_id, scope.lot_id, row["task_id"], work_id),
                    )
                event_row = conn.execute(
                    "SELECT COALESCE(MAX(revision),0)+1 AS next_revision FROM task_events "
                    "WHERE project_id=? AND lot_id=? AND task_id=?",
                    (scope.project_id, scope.lot_id, row["task_id"]),
                ).fetchone()
                self._append_event_on(
                    conn, scope, row["task_id"], "task_resume_recovered_claim", "running",
                    int(event_row["next_revision"]),
                    {"owner_epoch": owner_epoch, "previous_epoch": int(row["owner_epoch"])},
                )
            return self._row_to_view(scope, self._get_on(conn, scope, row["task_id"]))
        finally:
            conn.close()

    def recover_resume(
        self, scope: Scope, older_than_seconds: int = 30,
        *, expected_epoch: int | None = None, owner_epoch: int | None = None,
    ) -> int:
        from datetime import UTC, datetime, timedelta

        paths, conn = self._open(scope)
        recovered = 0
        try:
            with transaction(conn):
                cutoff = (datetime.now(UTC) - timedelta(seconds=older_than_seconds)).replace(
                    microsecond=0
                ).isoformat().replace("+00:00", "Z")
                if expected_epoch is not None or owner_epoch is not None:
                    current = conn.execute(
                        "SELECT MAX(owner_epoch) AS max_epoch FROM tasks "
                        "WHERE project_id=? AND lot_id=?",
                        (scope.project_id, scope.lot_id),
                    ).fetchone()
                    max_epoch = int(current["max_epoch"] or 0)
                    if expected_epoch is not None and max_epoch > int(expected_epoch):
                        raise InvalidStateError(
                            "任务 owner_epoch 已失效，拒绝旧 worker 写入", field="owner_epoch"
                        )
                    if expected_epoch is None and owner_epoch is not None and max_epoch > int(owner_epoch):
                        raise InvalidStateError(
                            "任务 owner_epoch 已失效，拒绝旧 worker 写入", field="owner_epoch"
                        )
                rows = conn.execute(
                    """SELECT t.task_id, t.run_id, t.revision, t.owner_epoch, t.state, w.work_id
                       FROM tasks t JOIN task_work w
                       ON w.project_id=t.project_id AND w.lot_id=t.lot_id AND w.task_id=t.task_id
                       WHERE t.project_id=? AND t.lot_id=?
                       AND w.kind='resume' AND w.state='running' AND t.updated_at < ?""",
                    (scope.project_id, scope.lot_id, cutoff),
                ).fetchall()
                for row in rows:
                    old_epoch = int(row["owner_epoch"])
                    if expected_epoch is not None and old_epoch != int(expected_epoch):
                        raise InvalidStateError(
                            "任务 owner_epoch 已失效，拒绝旧 worker 写入", field="owner_epoch"
                        )
                    if expected_epoch is None and owner_epoch is not None and int(owner_epoch) < old_epoch:
                        raise InvalidStateError(
                            "任务 owner_epoch 已失效，拒绝旧 worker 写入", field="owner_epoch"
                        )
                    new_epoch = (
                        int(expected_epoch) if expected_epoch is not None
                        else int(owner_epoch) if owner_epoch is not None else old_epoch
                    )
                    run = conn.execute(
                        "SELECT status FROM workflow_runs WHERE project_id=? AND lot_id=? AND run_id=?",
                        (scope.project_id, scope.lot_id, row["run_id"]),
                    ).fetchone()
                    if run is None or run["status"] in {"queued", "running"}:
                        continue
                    state = run["status"]
                    checkpoint = conn.execute(
                        """SELECT * FROM checkpoints WHERE project_id=? AND lot_id=? AND run_id=?
                           AND status IN ('awaiting_interrupt','pending') ORDER BY stage DESC LIMIT 1""",
                        (scope.project_id, scope.lot_id, row["run_id"]),
                    ).fetchone()
                    if state == "waiting_review" and checkpoint is None:
                        state = "running"
                    if state == "running":
                        continue
                    now = utc_now()
                    cur = conn.execute(
                        """UPDATE tasks SET state=?, revision=revision+1, owner_epoch=?,
                           updated_at=?, checkpoint_id=?, checkpoint_revision=?, stage_num=?,
                           can_approve=?
                           WHERE project_id=? AND lot_id=? AND task_id=? AND revision=?
                           AND owner_epoch=?""",
                        (
                            state, new_epoch, now,
                            checkpoint["checkpoint_id"] if checkpoint else None,
                            int(checkpoint["revision"]) if checkpoint else None,
                            int(checkpoint["stage"]) if checkpoint else None,
                            1 if checkpoint else 0,
                            scope.project_id, scope.lot_id, row["task_id"],
                            int(row["revision"]), old_epoch,
                        ),
                    )
                    if cur.rowcount != 1:
                        continue
                    conn.execute(
                        "UPDATE task_work SET state='done', updated_at=? WHERE project_id=? AND lot_id=? AND task_id=? AND work_id=?",
                        (now, scope.project_id, scope.lot_id, row["task_id"], row["work_id"]),
                    )
                    event_row = conn.execute(
                        "SELECT COALESCE(MAX(revision),0)+1 AS next_revision FROM task_events WHERE project_id=? AND lot_id=? AND task_id=?",
                        (scope.project_id, scope.lot_id, row["task_id"]),
                    ).fetchone()
                    self._append_event_on(
                        conn, scope, row["task_id"], "task_resume_recovered", state,
                        int(event_row["next_revision"]),
                        {"run_id": row["run_id"], "owner_epoch": new_epoch},
                    )
                    recovered += 1
            return recovered
        finally:
            conn.close()

    def finish_resume_work(
        self, scope: Scope, task_id: str, state: str, error: str | None = None,
        *, expected_epoch: int | None = None,
    ) -> None:
        paths, conn = self._open(scope)
        try:
            with transaction(conn):
                if expected_epoch is not None:
                    current = self._get_on(conn, scope, task_id)
                    if int(current["owner_epoch"]) != int(expected_epoch):
                        raise InvalidStateError(
                            "任务 owner_epoch 已失效，拒绝旧 worker 写入", field="owner_epoch"
                        )
                conn.execute(
                    """UPDATE task_work SET state=?, last_error=?, updated_at=?
                       WHERE project_id=? AND lot_id=? AND task_id=? AND kind='resume'
                       AND state='running'""",
                    (state, error, utc_now(), scope.project_id, scope.lot_id, task_id),
                )
        finally:
            conn.close()

    def get(self, scope: Scope, task_id: str) -> TaskView:
        paths, conn = self._open(scope)
        try:
            return self._row_to_view(scope, self._get_on(conn, scope, task_id))
        finally:
            conn.close()

    def list_tasks(self, scope: Scope, state: str | None = None, limit: int = 50) -> list[TaskView]:
        paths, conn = self._open(scope)
        try:
            if state:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE project_id=? AND lot_id=? AND state=? ORDER BY created_at LIMIT ?",
                    (scope.project_id, scope.lot_id, state, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE project_id=? AND lot_id=? ORDER BY created_at DESC LIMIT ?",
                    (scope.project_id, scope.lot_id, limit),
                ).fetchall()
            return [self._row_to_view(scope, row) for row in rows]
        finally:
            conn.close()

    def events(self, scope: Scope, task_id: str) -> list[TaskEvent]:
        paths, conn = self._open(scope)
        try:
            self._get_on(conn, scope, task_id)
            rows = conn.execute(
                """SELECT * FROM task_events WHERE project_id=? AND lot_id=? AND task_id=?
                   ORDER BY revision, rowid""",
                (scope.project_id, scope.lot_id, task_id),
            ).fetchall()
            return [
                TaskEvent(
                    scope=scope,
                    task_id=row["task_id"],
                    event_id=row["event_id"],
                    revision=int(row["revision"]),
                    event_type=row["event_type"],
                    state=row["state"],
                    occurred_at=parse_utc(row["occurred_at"]),
                    details=loads(row["details_json"], {}),
                )
                for row in rows
            ]
        finally:
            conn.close()

    def ready_scopes(self, limit: int = 200) -> list[Scope]:
        scopes: list[Scope] = []
        root = self.projects_root
        if not root.is_dir():
            return scopes
        for child in sorted(root.iterdir()):
            if not child.is_dir() or not (child / "project.db").is_file():
                continue
            try:
                paths, conn = self._open(Scope(project_id=child.name, lot_id="LOT-01"))
            except Exception:
                continue
            try:
                if conn.execute("SELECT 1 FROM projects LIMIT 1").fetchone() is None:
                    continue
                rows = conn.execute(
                    "SELECT lot_id FROM lots WHERE project_id=? ORDER BY lot_id",
                    (child.name,),
                ).fetchall()
                scopes.extend(Scope(project_id=child.name, lot_id=row["lot_id"]) for row in rows)
            finally:
                conn.close()
            if len(scopes) >= limit:
                break
        return scopes[:limit]

    def peek_next(self, scope: Scope) -> dict[str, Any] | None:
        paths, conn = self._open(scope)
        try:
            row = conn.execute(
                """SELECT kind, export_profile_id FROM tasks WHERE project_id=? AND lot_id=?
                   AND state='queued' AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                   ORDER BY created_at, rowid LIMIT 1""",
                (scope.project_id, scope.lot_id, utc_now()),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def claim_next_light(self, scope: Scope, owner_epoch: int) -> TaskView | None:
        heavy = (
            "phase2b_ingest", "media_render", "ocr_extract",
            "vendor_reconciliation", "external_technical_review", "whole_bid_assembly_qa",
        )
        placeholders = ",".join("?" for _ in heavy)
        paths, conn = self._open(scope)
        try:
            with transaction(conn):
                row = conn.execute(
                    f"""SELECT * FROM tasks WHERE project_id=? AND lot_id=? AND state='queued'
                       AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                       AND kind NOT IN ({placeholders})
                       AND NOT (kind='export' AND COALESCE(export_profile_id, '')='vendor_materials_checklist_docx')
                       ORDER BY created_at, rowid LIMIT 1""",
                    (scope.project_id, scope.lot_id, utc_now(), *heavy),
                ).fetchone()
                if row is None:
                    return None
                conn.execute(
                    """UPDATE tasks SET state='running', revision=revision+1, owner_epoch=?,
                           next_attempt_at=NULL, updated_at=? WHERE project_id=? AND lot_id=?
                           AND task_id=? AND revision=?""",
                    (owner_epoch, utc_now(), scope.project_id, scope.lot_id,
                     row["task_id"], row["revision"]),
                )
                self._append_event_on(
                    conn, scope, row["task_id"], "task_claimed", "running",
                    int(row["revision"]) + 1, {"owner_epoch": owner_epoch},
                )
            return self._row_to_view(scope, self._get_on(conn, scope, row["task_id"]))
        finally:
            conn.close()

    def claim_next(self, scope: Scope, owner_epoch: int) -> TaskView | None:
        paths, conn = self._open(scope)
        try:
            with transaction(conn):
                row = conn.execute(
                    """SELECT * FROM tasks WHERE project_id=? AND lot_id=? AND state='queued'
                       AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                       ORDER BY created_at, rowid LIMIT 1""",
                    (scope.project_id, scope.lot_id, utc_now()),
                ).fetchone()
                if row is None:
                    return None
                conn.execute(
                    """UPDATE tasks SET state='running', revision=revision+1, owner_epoch=?,
                           next_attempt_at=NULL, updated_at=? WHERE project_id=? AND lot_id=?
                           AND task_id=? AND revision=?""",
                    (
                        owner_epoch,
                        utc_now(),
                        scope.project_id,
                        scope.lot_id,
                        row["task_id"],
                        row["revision"],
                    ),
                )
                self._append_event_on(
                    conn,
                    scope,
                    row["task_id"],
                    "task_claimed",
                    "running",
                    int(row["revision"]) + 1,
                    {"owner_epoch": owner_epoch},
                )
            return self._row_to_view(scope, self._get_on(conn, scope, row["task_id"]))
        finally:
            conn.close()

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
        **fields: object,
    ) -> TaskView:
        allowed = {
            "run_id",
            "plan_id",
            "next_attempt_at",
            "owner_epoch",
            "error_code",
            "error_message",
            "checkpoint_id",
            "checkpoint_revision",
            "stage_num",
            "result_id",
            "export_profile_id",
            "source_run_id",
            "source_revision",
            "can_approve",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise InvalidStateError(f"不支持的任务字段: {sorted(unknown)}")
        paths, conn = self._open(scope)
        try:
            with transaction(conn):
                epoch_to_check = expected_epoch if expected_epoch is not None else fields.get("owner_epoch")
                if epoch_to_check is not None:
                    current = self._get_on(conn, scope, task_id)
                    if int(current["owner_epoch"]) != int(epoch_to_check):
                        raise InvalidStateError(
                            "任务 owner_epoch 已失效，拒绝旧 worker 写入", field="owner_epoch"
                        )
                assignments = ["state=?", "revision=revision+1", "updated_at=?"]
                params: list[object] = [state, utc_now()]
                for key, value in fields.items():
                    assignments.append(f"{key}=?")
                    params.append(value)
                params.extend([scope.project_id, scope.lot_id, task_id, expected_revision])
                where = " WHERE project_id=? AND lot_id=? AND task_id=? AND revision=?"
                if expected_epoch is not None:
                    where += " AND owner_epoch=?"
                    params.append(int(expected_epoch))
                cur = conn.execute(
                    "UPDATE tasks SET " + ", ".join(assignments) + where,
                    params,
                )
                if cur.rowcount != 1:
                    raise InvalidStateError("任务 revision 或状态冲突", field="expected_revision")
                row = self._get_on(conn, scope, task_id)
                event_row = conn.execute(
                    "SELECT COALESCE(MAX(revision),0)+1 AS next_revision FROM task_events "
                    "WHERE project_id=? AND lot_id=? AND task_id=?",
                    (scope.project_id, scope.lot_id, task_id),
                ).fetchone()
                self._append_event_on(
                    conn, scope, task_id, "task_state", state,
                    int(event_row["next_revision"]), {}
                )
                if finish_work_state is not None:
                    conn.execute(
                        """UPDATE task_work SET state=?, last_error=?, updated_at=?
                           WHERE project_id=? AND lot_id=? AND task_id=? AND kind='resume'
                           AND state='running'""",
                        (finish_work_state, finish_work_error, utc_now(),
                         scope.project_id, scope.lot_id, task_id),
                    )
            return self._row_to_view(scope, row)
        finally:
            conn.close()
