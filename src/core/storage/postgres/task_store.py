"""PostgreSQL TaskStore using RLS-scoped transactions and epoch fencing."""

from __future__ import annotations

import json
import uuid

from core.errors import IdempotencyConflictError, InvalidStateError, NotFoundError
from core.models import Scope
from core.contracts.workflow import ApprovalRef, TaskEvent, TaskView
from core.storage.postgres.backend import PostgresBackend


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:20]}"


def _view(scope: Scope, row: dict, approval: ApprovalRef | None = None) -> TaskView:
    if approval is None and row.get("state") == "waiting_review" and row.get("checkpoint_id"):
        approval = ApprovalRef(
            checkpoint_id=row["checkpoint_id"],
            revision=int(row.get("checkpoint_revision") or 1),
            stage_num=int(row.get("stage_num") or 1),
            gate_type="checkpoint",
            can_approve=bool(row.get("can_approve") or False),
        )
    return TaskView(
        scope=scope,
        task_id=row["task_id"],
        kind=row["kind"],
        state=row["state"],
        revision=int(row["revision"]),
        pack_id=row["pack_id"],
        pack_version=row["pack_version"],
        operation_key=row.get("operation_key"),
        run_id=row.get("run_id"),
        plan_id=row.get("plan_id"),
        stage_num=row.get("stage_num"),
        approval=approval,
        result_id=row.get("result_id"),
        export_profile_id=row.get("export_profile_id"),
        source_run_id=row.get("source_run_id"),
        source_revision=row.get("source_revision"),
        error_code=row.get("error_code"),
        error_message=row.get("error_message"),
        updated_at=row["updated_at"],
    )


def enqueue_work(conn, scope: Scope, task_id: str, kind: str) -> None:
    conn.execute(
        """INSERT INTO gaw_business.task_work(project_id,lot_id,task_id,work_id,kind,
           state,attempt,not_before,created_at,updated_at)
           VALUES(%s,%s,%s,%s,%s,'pending',0,now(),now(),now())""",
        (scope.project_id, scope.lot_id, task_id, _id("WORK"), kind),
    )
    conn.execute(
        """INSERT INTO gaw_business.worker_scopes(project_id,lot_id,next_attempt_at)
           VALUES(%s,%s,now()) ON CONFLICT (project_id,lot_id) DO NOTHING""",
        (scope.project_id, scope.lot_id),
    )


class PostgresTaskStore:
    def __init__(self, backend: PostgresBackend | None = None) -> None:
        self.backend = backend or PostgresBackend()
        self.backend.assert_runtime_role()

    def _get_on(self, conn, scope: Scope, task_id: str) -> dict:
        row = conn.execute(
            "SELECT * FROM gaw_business.tasks WHERE project_id=%s AND lot_id=%s AND task_id=%s",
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
        with self.backend.scoped_transaction(scope, creator) as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)",
                (f"{scope.project_id}:{scope.lot_id}",),
            )
            existing = conn.execute(
                "SELECT * FROM gaw_business.tasks WHERE project_id=%s AND lot_id=%s "
                "AND creator=%s AND kind=%s AND operation_key=%s",
                (scope.project_id, scope.lot_id, creator, kind, operation_key),
            ).fetchone()
            if existing is not None:
                if existing["request_digest"] != request_digest:
                    raise IdempotencyConflictError("同一 operation_key 提交了不同任务请求")
                return _view(scope, existing), False
            if kind in {"start", "rerun"}:
                states = (
                    ("queued", "running", "waiting_review")
                    if kind == "start"
                    else ("queued", "running")
                )
                active = conn.execute(
                    "SELECT 1 FROM gaw_business.tasks WHERE project_id=%s AND lot_id=%s "
                    "AND kind IN ('start','rerun') AND state = ANY(%s) LIMIT 1",
                    (scope.project_id, scope.lot_id, list(states)),
                ).fetchone()
                if active is not None:
                    raise InvalidStateError(
                        "该标包已有运行中的工作流任务，请等待完成或人工审批后再试",
                        field="operation_key",
                    )
                if kind == "start":
                    active_run = conn.execute(
                        "SELECT 1 FROM gaw_business.workflow_runs WHERE project_id=%s AND lot_id=%s "
                        "AND status IN ('queued','running','waiting_review') LIMIT 1",
                        (scope.project_id, scope.lot_id),
                    ).fetchone()
                    if active_run is not None:
                        raise InvalidStateError(
                            "该标包已有运行中的工作流，请勿重复启动",
                            field="operation_key",
                        )
            task_id = task_id or _id("TASK")
            conn.execute(
                """INSERT INTO gaw_business.tasks(project_id,lot_id,task_id,kind,creator,run_id,
                   plan_id,pack_id,pack_version,state,revision,operation_key,request_digest,
                   next_attempt_at,owner_epoch,export_profile_id,source_run_id,
                   source_revision,created_at,updated_at)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,'queued',1,%s,%s,now(),0,%s,%s,%s,now(),now())""",
                (
                    scope.project_id, scope.lot_id, task_id, kind, creator, None, plan_id,
                    pack_id, pack_version, operation_key, request_digest,
                    export_profile_id, source_run_id, source_revision,
                ),
            )
            enqueue_work(conn, scope, task_id, kind)
            conn.execute(
                """INSERT INTO gaw_business.task_events(project_id,lot_id,task_id,event_id,
                   revision,event_type,state,occurred_at,details_json)
                   VALUES(%s,%s,%s,%s,1,'task_submitted','queued',now(),%s)""",
                (scope.project_id, scope.lot_id, task_id, _id("EVT"), json.dumps({"kind": kind})),
            )
            row = self._get_on(conn, scope, task_id)
            return _view(scope, row), True

    def append_event(
        self, scope: Scope, task_id: str, event_type: str, state: str,
        details: dict | None = None,
        *,
        expected_epoch: int | None = None,
        event_id: str | None = None,
    ) -> TaskEvent:
        from datetime import datetime, timezone

        with self.backend.scoped_transaction(scope, "worker") as conn:
            task_row = self._get_on(conn, scope, task_id)
            if expected_epoch is not None and int(task_row["owner_epoch"]) != int(expected_epoch):
                raise InvalidStateError("任务 owner_epoch 已失效，拒绝旧进度写入", field="owner_epoch")
            row = conn.execute(
                "SELECT COALESCE(MAX(revision),0)+1 AS next_revision "
                "FROM gaw_business.task_events WHERE project_id=%s AND lot_id=%s AND task_id=%s",
                (scope.project_id, scope.lot_id, task_id),
            ).fetchone()
            revision = int(row["next_revision"])
            event_id = event_id or _id("EVT")
            conn.execute(
                """INSERT INTO gaw_business.task_events(project_id,lot_id,task_id,event_id,
                   revision,event_type,state,occurred_at,details_json)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,now(),%s)""",
                (
                    scope.project_id, scope.lot_id, task_id, event_id, revision,
                    event_type, state, json.dumps(details or {}),
                ),
            )
            conn.execute(
                "UPDATE gaw_business.tasks SET updated_at=now() "
                "WHERE project_id=%s AND lot_id=%s AND task_id=%s",
                (scope.project_id, scope.lot_id, task_id),
            )
            return TaskEvent(
                scope=scope, task_id=task_id, event_id=event_id, revision=revision,
                event_type=event_type, state=state,
                occurred_at=datetime.now(timezone.utc), details=details or {},
            )

    def prepare_resume(
        self, scope: Scope, task_id: str, expected_revision: int, owner_epoch: int,
    ) -> TaskView:
        with self.backend.scoped_transaction(scope, "worker") as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)",
                (f"{scope.project_id}:{scope.lot_id}:resume",),
            )
            cur = conn.execute(
                """UPDATE gaw_business.tasks SET state='running', revision=revision+1,
                   owner_epoch=%s, next_attempt_at=NULL, updated_at=now()
                   WHERE project_id=%s AND lot_id=%s AND task_id=%s AND revision=%s
                   AND state='waiting_review'""",
                (owner_epoch, scope.project_id, scope.lot_id, task_id, expected_revision),
            )
            if cur.rowcount != 1:
                raise InvalidStateError("任务状态或 revision 冲突，无法推进续跑", field="expected_revision")
            conn.execute(
                "DELETE FROM gaw_business.task_work WHERE project_id=%s AND lot_id=%s "
                "AND task_id=%s AND kind='resume'",
                (scope.project_id, scope.lot_id, task_id),
            )
            conn.execute(
                """INSERT INTO gaw_business.task_work(project_id,lot_id,task_id,work_id,kind,
                   target_id,state,attempt,not_before,last_error,created_at,updated_at)
                   VALUES(%s,%s,%s,%s,'resume',NULL,'running',1,now(),NULL,now(),now())""",
                (scope.project_id, scope.lot_id, task_id, _id("WORK")),
            )
            row = conn.execute(
                "SELECT COALESCE(MAX(revision),0)+1 AS next_revision FROM gaw_business.task_events "
                "WHERE project_id=%s AND lot_id=%s AND task_id=%s",
                (scope.project_id, scope.lot_id, task_id),
            ).fetchone()
            conn.execute(
                """INSERT INTO gaw_business.task_events(project_id,lot_id,task_id,event_id,revision,
                   event_type,state,occurred_at,details_json)
                   VALUES(%s,%s,%s,%s,%s,'task_resume_started','running',now(),%s)""",
                (scope.project_id, scope.lot_id, task_id, _id("EVT"),
                 int(row["next_revision"]), json.dumps({"owner_epoch": owner_epoch})),
            )
            return _view(scope, self._get_on(conn, scope, task_id))

    def claim_next_resume(
        self, scope: Scope, owner_epoch: int, older_than_seconds: int = 15,
    ) -> TaskView | None:
        with self.backend.scoped_transaction(scope, "worker") as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)",
                (f"{scope.project_id}:{scope.lot_id}:resume-claim",),
            )
            row = conn.execute(
                """SELECT t.*, w.work_id AS resume_work_id
                   FROM gaw_business.tasks t
                   JOIN gaw_business.workflow_runs r ON r.project_id=t.project_id
                   AND r.lot_id=t.lot_id AND r.run_id=t.run_id
                   LEFT JOIN gaw_business.task_work w ON w.project_id=t.project_id
                   AND w.lot_id=t.lot_id AND w.task_id=t.task_id
                   AND w.kind='resume' AND w.state='running'
                   WHERE t.project_id=%s AND t.lot_id=%s
                   AND t.updated_at::timestamptz < now() - make_interval(secs => %s)
                   AND (
                     (
                       t.state='running' AND w.work_id IS NOT NULL
                       AND (
                         r.status IN ('queued','running')
                         OR (
                           r.status='waiting_review'
                           AND EXISTS (
                             SELECT 1 FROM gaw_business.checkpoints c
                             WHERE c.project_id=r.project_id AND c.lot_id=r.lot_id
                             AND c.run_id=r.run_id AND c.status='decision_recorded'
                           )
                           AND NOT EXISTS (
                             SELECT 1 FROM gaw_business.checkpoints c2
                             WHERE c2.project_id=r.project_id AND c2.lot_id=r.lot_id
                             AND c2.run_id=r.run_id AND c2.status IN ('awaiting_interrupt','pending')
                           )
                         )
                       )
                     )
                     OR (
                       t.state='waiting_review' AND w.work_id IS NULL
                       AND r.status='waiting_review'
                       AND EXISTS (
                         SELECT 1 FROM gaw_business.checkpoints c3
                         WHERE c3.project_id=r.project_id AND c3.lot_id=r.lot_id
                         AND c3.run_id=r.run_id AND c3.status='decision_recorded'
                         AND c3.decided_at IS NOT NULL
                         AND c3.decided_at::timestamptz < now() - make_interval(secs => %s)
                       )
                       AND NOT EXISTS (
                         SELECT 1 FROM gaw_business.checkpoints c4
                         WHERE c4.project_id=r.project_id AND c4.lot_id=r.lot_id
                         AND c4.run_id=r.run_id AND c4.status IN ('awaiting_interrupt','pending')
                       )
                       AND NOT EXISTS (
                         SELECT 1 FROM gaw_business.task_work w2
                         WHERE w2.project_id=t.project_id AND w2.lot_id=t.lot_id
                         AND w2.task_id=t.task_id AND w2.kind='resume' AND w2.state='running'
                       )
                     )
                   )
                   ORDER BY t.updated_at LIMIT 1""",
                (scope.project_id, scope.lot_id, older_than_seconds, older_than_seconds),
            ).fetchone()
            if row is None:
                return None
            if row["state"] == "waiting_review":
                cur = conn.execute(
                    """UPDATE gaw_business.tasks SET state='running', revision=revision+1,
                       owner_epoch=%s, updated_at=now()
                       WHERE project_id=%s AND lot_id=%s AND task_id=%s AND revision=%s
                       AND state='waiting_review'""",
                    (owner_epoch, scope.project_id, scope.lot_id,
                     row["task_id"], int(row["revision"])),
                )
                if cur.rowcount != 1:
                    return None
                work_id = _id("WORK")
                conn.execute(
                    """INSERT INTO gaw_business.task_work(project_id,lot_id,task_id,work_id,
                       kind,target_id,state,attempt,not_before,last_error,created_at,updated_at)
                       VALUES(%s,%s,%s,%s,'resume',NULL,'running',1,now(),NULL,now(),now())""",
                    (scope.project_id, scope.lot_id, row["task_id"], work_id),
                )
            else:
                cur = conn.execute(
                    """UPDATE gaw_business.tasks SET owner_epoch=%s, revision=revision+1,
                       updated_at=now() WHERE project_id=%s AND lot_id=%s AND task_id=%s
                       AND revision=%s""",
                    (owner_epoch, scope.project_id, scope.lot_id,
                     row["task_id"], int(row["revision"])),
                )
                if cur.rowcount != 1:
                    return None
                work_id = row["resume_work_id"]
                conn.execute(
                    """UPDATE gaw_business.task_work SET attempt=attempt+1, updated_at=now()
                       WHERE project_id=%s AND lot_id=%s AND task_id=%s AND work_id=%s""",
                    (scope.project_id, scope.lot_id, row["task_id"], work_id),
                )
            event_row = conn.execute(
                "SELECT COALESCE(MAX(revision),0)+1 AS next_revision FROM gaw_business.task_events "
                "WHERE project_id=%s AND lot_id=%s AND task_id=%s",
                (scope.project_id, scope.lot_id, row["task_id"]),
            ).fetchone()
            conn.execute(
                """INSERT INTO gaw_business.task_events(project_id,lot_id,task_id,event_id,revision,
                   event_type,state,occurred_at,details_json)
                   VALUES(%s,%s,%s,%s,%s,'task_resume_recovered_claim','running',now(),%s)""",
                (scope.project_id, scope.lot_id, row["task_id"], _id("EVT"),
                 int(event_row["next_revision"]),
                 json.dumps({"owner_epoch": owner_epoch, "previous_epoch": int(row["owner_epoch"])})),
            )
            return _view(scope, self._get_on(conn, scope, row["task_id"]))

    def recover_resume(
        self, scope: Scope, older_than_seconds: int = 30,
        *, expected_epoch: int | None = None, owner_epoch: int | None = None,
    ) -> int:
        recovered = 0
        with self.backend.scoped_transaction(scope, "worker") as conn:
            if expected_epoch is not None or owner_epoch is not None:
                current = conn.execute(
                    "SELECT MAX(owner_epoch) AS max_epoch FROM gaw_business.tasks "
                    "WHERE project_id=%s AND lot_id=%s",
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
                   FROM gaw_business.tasks t JOIN gaw_business.task_work w
                   ON w.project_id=t.project_id AND w.lot_id=t.lot_id AND w.task_id=t.task_id
                   WHERE t.project_id=%s AND t.lot_id=%s
                   AND w.kind='resume' AND w.state='running'
                   AND t.updated_at < now() - (%s * interval '1 second')""",
                (scope.project_id, scope.lot_id, older_than_seconds),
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
                    "SELECT status FROM gaw_business.workflow_runs "
                    "WHERE project_id=%s AND lot_id=%s AND run_id=%s",
                    (scope.project_id, scope.lot_id, row["run_id"]),
                ).fetchone()
                if run is None or run["status"] in {"queued", "running"}:
                    continue
                state = run["status"]
                checkpoint = conn.execute(
                    """SELECT * FROM gaw_business.checkpoints WHERE project_id=%s AND lot_id=%s
                       AND run_id=%s AND status IN ('awaiting_interrupt','pending')
                       ORDER BY stage DESC LIMIT 1""",
                    (scope.project_id, scope.lot_id, row["run_id"]),
                ).fetchone()
                if state == "waiting_review" and checkpoint is None:
                    state = "running"
                if state == "running":
                    continue
                cur = conn.execute(
                    """UPDATE gaw_business.tasks SET state=%s, revision=revision+1,
                       owner_epoch=%s, updated_at=now(), checkpoint_id=%s,
                       checkpoint_revision=%s, stage_num=%s, can_approve=%s
                       WHERE project_id=%s AND lot_id=%s AND task_id=%s AND revision=%s
                       AND owner_epoch=%s""",
                    (
                        state, new_epoch,
                        checkpoint["checkpoint_id"] if checkpoint else None,
                        int(checkpoint["revision"]) if checkpoint else None,
                        int(checkpoint["stage"]) if checkpoint else None,
                        bool(checkpoint),
                        scope.project_id, scope.lot_id, row["task_id"],
                        int(row["revision"]), old_epoch,
                    ),
                )
                if cur.rowcount != 1:
                    continue
                conn.execute(
                    "UPDATE gaw_business.task_work SET state='done', updated_at=now() "
                    "WHERE project_id=%s AND lot_id=%s AND task_id=%s AND work_id=%s",
                    (scope.project_id, scope.lot_id, row["task_id"], row["work_id"]),
                )
                event_row = conn.execute(
                    "SELECT COALESCE(MAX(revision),0)+1 AS next_revision FROM gaw_business.task_events "
                    "WHERE project_id=%s AND lot_id=%s AND task_id=%s",
                    (scope.project_id, scope.lot_id, row["task_id"]),
                ).fetchone()
                conn.execute(
                    """INSERT INTO gaw_business.task_events(project_id,lot_id,task_id,event_id,revision,
                       event_type,state,occurred_at,details_json)
                       VALUES(%s,%s,%s,%s,%s,'task_resume_recovered',%s,now(),%s)""",
                    (scope.project_id, scope.lot_id, row["task_id"], _id("EVT"),
                     int(event_row["next_revision"]), state,
                     json.dumps({"run_id": row["run_id"], "owner_epoch": new_epoch})),
                )
                recovered += 1
        return recovered

    def finish_resume_work(
        self, scope: Scope, task_id: str, state: str, error: str | None = None,
        *, expected_epoch: int | None = None,
    ) -> None:
        with self.backend.scoped_transaction(scope, "worker") as conn:
            if expected_epoch is not None:
                current = self._get_on(conn, scope, task_id)
                if int(current["owner_epoch"]) != int(expected_epoch):
                    raise InvalidStateError(
                        "任务 owner_epoch 已失效，拒绝旧 worker 写入", field="owner_epoch"
                    )
            conn.execute(
                """UPDATE gaw_business.task_work SET state=%s, last_error=%s, updated_at=now()
                   WHERE project_id=%s AND lot_id=%s AND task_id=%s AND kind='resume'
                   AND state='running'""",
                (state, error, scope.project_id, scope.lot_id, task_id),
            )

    def get(self, scope: Scope, task_id: str) -> TaskView:
        with self.backend.scoped_transaction(scope, "read") as conn:
            return _view(scope, self._get_on(conn, scope, task_id))

    def list_tasks(self, scope: Scope, state: str | None = None, limit: int = 50) -> list[TaskView]:
        with self.backend.scoped_transaction(scope, "read") as conn:
            if state:
                rows = conn.execute(
                    "SELECT * FROM gaw_business.tasks WHERE project_id=%s AND lot_id=%s "
                    "AND state=%s ORDER BY created_at LIMIT %s",
                    (scope.project_id, scope.lot_id, state, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM gaw_business.tasks WHERE project_id=%s AND lot_id=%s "
                    "ORDER BY created_at DESC LIMIT %s",
                    (scope.project_id, scope.lot_id, limit),
                ).fetchall()
            return [_view(scope, row) for row in rows]

    def events(self, scope: Scope, task_id: str) -> list[TaskEvent]:
        with self.backend.scoped_transaction(scope, "read") as conn:
            self._get_on(conn, scope, task_id)
            rows = conn.execute(
                "SELECT * FROM gaw_business.task_events WHERE project_id=%s AND lot_id=%s "
                "AND task_id=%s ORDER BY revision",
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
                    occurred_at=row["occurred_at"],
                    details=row.get("details_json") or {},
                )
                for row in rows
            ]

    def ready_scopes(self, limit: int = 200) -> list[Scope]:
        # Discovery is a worker-internal projection.  Production installs the
        # restricted SQL function described by design §10.1; this direct query
        # is the migration-owner path used by the local PG integration tests.
        conn = self.backend.connect()
        try:
            conn.execute("SELECT set_config('gaw.worker_discovery', '1', false)")
            rows = conn.execute(
                """SELECT project_id, lot_id, org_id FROM gaw_business.worker_scopes
                   ORDER BY next_attempt_at, project_id, lot_id LIMIT %s""",
                (max(1, min(limit, 1000)),),
            ).fetchall()
        finally:
            conn.close()
        return [Scope(project_id=row["project_id"], lot_id=row["lot_id"],
                      org_id=str(row.get("org_id") or "default")) for row in rows]

    def peek_next(self, scope: Scope) -> dict[str, Any] | None:
        with self.backend.scoped_transaction(scope, "worker") as conn:
            row = conn.execute(
                """SELECT kind, export_profile_id FROM gaw_business.tasks
                   WHERE project_id=%s AND lot_id=%s AND state='queued'
                   AND (next_attempt_at IS NULL OR next_attempt_at <= now())
                   ORDER BY created_at LIMIT 1""",
                (scope.project_id, scope.lot_id),
            ).fetchone()
            return dict(row) if row else None

    def claim_next_light(self, scope: Scope, owner_epoch: int) -> TaskView | None:
        heavy = (
            "phase2b_ingest", "media_render", "ocr_extract",
            "vendor_reconciliation", "external_technical_review", "whole_bid_assembly_qa",
        )
        placeholders = ",".join("%s" for _ in heavy)
        with self.backend.scoped_transaction(scope, "worker") as conn:
            row = conn.execute(
                f"""SELECT * FROM gaw_business.tasks WHERE project_id=%s AND lot_id=%s
                    AND state='queued' AND (next_attempt_at IS NULL OR next_attempt_at <= now())
                    AND kind NOT IN ({placeholders})
                    AND NOT (kind='export' AND COALESCE(export_profile_id, '')='vendor_materials_checklist_docx')
                    ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED""",
                (scope.project_id, scope.lot_id, *heavy),
            ).fetchone()
            if row is None:
                return None
            cur = conn.execute(
                "UPDATE gaw_business.tasks SET state='running', revision=revision+1, "
                "owner_epoch=%s, next_attempt_at=NULL, updated_at=now() "
                "WHERE project_id=%s AND lot_id=%s AND task_id=%s AND revision=%s",
                (owner_epoch, scope.project_id, scope.lot_id, row["task_id"], row["revision"]),
            )
            if cur.rowcount != 1:
                raise InvalidStateError("任务领取 CAS 失败", field="owner_epoch")
            conn.execute(
                "INSERT INTO gaw_business.task_events(project_id,lot_id,task_id,event_id,revision,"
                "event_type,state,occurred_at,details_json) "
                "VALUES(%s,%s,%s,%s,%s,'task_claimed','running',now(),%s)",
                (scope.project_id, scope.lot_id, row["task_id"], _id("EVT"),
                 int(row["revision"]) + 1, json.dumps({"owner_epoch": owner_epoch})),
            )
            return _view(scope, self._get_on(conn, scope, row["task_id"]))

    def claim_next(self, scope: Scope, owner_epoch: int) -> TaskView | None:
        with self.backend.scoped_transaction(scope, "worker") as conn:
            row = conn.execute(
                "SELECT * FROM gaw_business.tasks WHERE project_id=%s AND lot_id=%s "
                "AND state='queued' AND (next_attempt_at IS NULL OR next_attempt_at <= now()) "
                "ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED",
                (scope.project_id, scope.lot_id),
            ).fetchone()
            if row is None:
                return None
            cur = conn.execute(
                "UPDATE gaw_business.tasks SET state='running', revision=revision+1, "
                "owner_epoch=%s, next_attempt_at=NULL, updated_at=now() "
                "WHERE project_id=%s AND lot_id=%s AND task_id=%s AND revision=%s",
                (owner_epoch, scope.project_id, scope.lot_id, row["task_id"], row["revision"]),
            )
            if cur.rowcount != 1:
                raise InvalidStateError("任务领取 CAS 失败", field="owner_epoch")
            conn.execute(
                "INSERT INTO gaw_business.task_events(project_id,lot_id,task_id,event_id,revision,"
                "event_type,state,occurred_at,details_json) "
                "VALUES(%s,%s,%s,%s,%s,'task_claimed','running',now(),%s)",
                (
                    scope.project_id, scope.lot_id, row["task_id"], _id("EVT"),
                    int(row["revision"]) + 1, json.dumps({"owner_epoch": owner_epoch}),
                ),
            )
            return _view(scope, self._get_on(conn, scope, row["task_id"]))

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
            "run_id", "plan_id", "next_attempt_at", "owner_epoch", "error_code",
            "error_message", "checkpoint_id", "checkpoint_revision", "stage_num", "result_id",
            "export_profile_id", "source_run_id", "source_revision", "can_approve",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise InvalidStateError(f"不支持的任务字段: {sorted(unknown)}")
        with self.backend.scoped_transaction(scope, "worker") as conn:
            epoch_to_check = expected_epoch if expected_epoch is not None else fields.get("owner_epoch")
            if epoch_to_check is not None:
                current = self._get_on(conn, scope, task_id)
                if int(current["owner_epoch"]) != int(epoch_to_check):
                    raise InvalidStateError("任务 owner_epoch 已失效，拒绝旧 worker 写入", field="owner_epoch")
            sets = ["state=%s", "revision=revision+1", "updated_at=now()"]
            params: list[object] = [state]
            for key, value in fields.items():
                sets.append(f"{key}=%s")
                params.append(bool(value) if key == "can_approve" else value)
            params.extend([scope.project_id, scope.lot_id, task_id, expected_revision])
            where = " WHERE project_id=%s AND lot_id=%s AND task_id=%s AND revision=%s"
            if expected_epoch is not None:
                where += " AND owner_epoch=%s"
                params.append(int(expected_epoch))
            cur = conn.execute(
                "UPDATE gaw_business.tasks SET " + ", ".join(sets) + where,
                params,
            )
            if cur.rowcount != 1:
                raise InvalidStateError("任务 revision 或状态冲突", field="expected_revision")
            row = self._get_on(conn, scope, task_id)
            event_row = conn.execute(
                "SELECT COALESCE(MAX(revision),0)+1 AS next_revision FROM gaw_business.task_events "
                "WHERE project_id=%s AND lot_id=%s AND task_id=%s",
                (scope.project_id, scope.lot_id, task_id),
            ).fetchone()
            conn.execute(
                "INSERT INTO gaw_business.task_events(project_id,lot_id,task_id,event_id,revision,"
                "event_type,state,occurred_at,details_json) "
                "VALUES(%s,%s,%s,%s,%s,'task_state',%s,now(),'{}'::jsonb)",
                (scope.project_id, scope.lot_id, task_id, _id("EVT"),
                 int(event_row["next_revision"]), state),
            )
            if finish_work_state is not None:
                conn.execute(
                    """UPDATE gaw_business.task_work SET state=%s, last_error=%s, updated_at=now()
                       WHERE project_id=%s AND lot_id=%s AND task_id=%s AND kind='resume'
                       AND state='running'""",
                    (finish_work_state, finish_work_error,
                     scope.project_id, scope.lot_id, task_id),
                )
            return _view(scope, row)
