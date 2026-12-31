"""JobQueue abstraction: in-process default and PostgreSQL SKIP LOCKED."""

from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, runtime_checkable

from core.errors import InvalidInputError, ScopeDeniedError
from core.models import Scope


@dataclass(frozen=True)
class ClaimedJob:
    job_id: str
    scope: Scope
    kind: str
    payload: dict[str, Any]
    worker_id: str
    owner_epoch: int
    lease_expires_at: str
    attempts: int = 1

    @property
    def task_id(self) -> str:
        return self.job_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "task_id": self.job_id,
            "scope": self.scope.model_dump(mode="json"),
            "kind": self.kind,
            "payload": dict(self.payload),
            "worker_id": self.worker_id,
            "owner_epoch": int(self.owner_epoch),
            "lease_expires_at": self.lease_expires_at,
            "attempts": self.attempts,
        }


@runtime_checkable
class JobQueue(Protocol):
    def enqueue(self, *, scope: Scope, kind: str, payload: dict[str, Any], dedupe_key: str | None = None) -> str: ...

    def claim_next(self, *, worker_id: str, owner_epoch: int, lease_seconds: int = 120) -> ClaimedJob | None: ...

    def renew_lease(self, job_id: str, *, worker_id: str, owner_epoch: int, lease_seconds: int = 120) -> bool: ...

    def complete(self, job_id: str, *, worker_id: str, owner_epoch: int, result_json: str) -> bool: ...

    def fail(self, job_id: str, *, worker_id: str, owner_epoch: int, error_code: str, error_msg: str) -> bool: ...


def _iso(value: datetime | None = None) -> str:
    return (value or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _scope_payload(scope: Scope) -> dict[str, Any]:
    org_id = str(getattr(scope, "org_id", "") or "").strip()
    if not org_id:
        raise ScopeDeniedError("scope.org_id 不能为空", field="org_id")
    return {"org_id": org_id, "project_id": scope.project_id, "lot_id": scope.lot_id}


def _json_payload(payload: dict[str, Any]) -> str:
    if not isinstance(payload, dict):
        raise InvalidInputError("任务载荷必须是对象", field="payload")
    for key, value in payload.items():
        if isinstance(value, (bytes, bytearray, memoryview)):
            raise InvalidInputError("任务载荷禁止携带原始文件字节", field=str(key))
    try:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError) as exc:
        raise InvalidInputError("任务载荷不可序列化", field="payload") from exc


class InProcessJobQueue:
    """Thread-safe single-process JobQueue with epoch-fenced leases."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._jobs: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []

    def enqueue(self, *, scope: Scope, kind: str, payload: dict[str, Any], dedupe_key: str | None = None) -> str:
        _scope_payload(scope)
        encoded = _json_payload(payload)
        with self._lock:
            if dedupe_key is not None:
                for job_id, job in self._jobs.items():
                    if job.get("dedupe_key") == dedupe_key and job["scope"].key() == scope.key():
                        return job_id
            job_id = f"JOB-{uuid.uuid4().hex[:16].upper()}"
            now = _iso()
            self._jobs[job_id] = {
                "job_id": job_id,
                "scope": scope.model_copy(deep=True),
                "kind": str(kind),
                "payload": json.loads(encoded),
                "dedupe_key": dedupe_key,
                "state": "queued",
                "worker_id": None,
                "owner_epoch": 0,
                "lease_expires_at": now,
                "created_at": now,
                "updated_at": now,
                "result_json": None,
                "error_code": None,
                "error_message": None,
                "attempts": 0,
            }
            self._order.append(job_id)
            self._condition.notify_all()
            return job_id

    @staticmethod
    def _expired(lease: str) -> bool:
        try:
            return datetime.fromisoformat(lease.replace("Z", "+00:00")) <= datetime.now(UTC)
        except ValueError:
            return True

    def claim_next(
        self, *, worker_id: str, owner_epoch: int, lease_seconds: int = 120, scope: Scope | None = None
    ) -> ClaimedJob | None:
        with self._lock:
            for job_id in list(self._order):
                job = self._jobs.get(job_id)
                if job is None:
                    continue
                if scope is not None and job["scope"].key() != scope.key():
                    continue
                if not (
                    job["state"] == "queued"
                    or (job["state"] == "running" and self._expired(str(job["lease_expires_at"])))
                ):
                    continue
                lease = _iso(datetime.now(UTC) + timedelta(seconds=max(1, int(lease_seconds))))
                job.update(
                    state="running",
                    worker_id=str(worker_id),
                    owner_epoch=int(owner_epoch),
                    lease_expires_at=lease,
                    updated_at=_iso(),
                    attempts=int(job.get("attempts", 0)) + 1,
                )
                return ClaimedJob(
                    job_id=job_id,
                    scope=job["scope"],
                    kind=job["kind"],
                    payload=dict(job["payload"]),
                    worker_id=str(worker_id),
                    owner_epoch=int(owner_epoch),
                    lease_expires_at=lease,
                    attempts=int(job["attempts"]),
                )
        return None

    def renew_lease(self, job_id: str, *, worker_id: str, owner_epoch: int, lease_seconds: int = 120) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if (
                job is None
                or job["state"] != "running"
                or job["worker_id"] != str(worker_id)
                or int(job["owner_epoch"]) != int(owner_epoch)
            ):
                return False
            job["lease_expires_at"] = _iso(datetime.now(UTC) + timedelta(seconds=max(1, int(lease_seconds))))
            job["updated_at"] = _iso()
            return True

    def complete(self, job_id: str, *, worker_id: str, owner_epoch: int, result_json: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if (
                job is None
                or job["state"] != "running"
                or job["worker_id"] != str(worker_id)
                or int(job["owner_epoch"]) != int(owner_epoch)
            ):
                return False
            job.update(state="completed", result_json=str(result_json), updated_at=_iso(), lease_expires_at=_iso())
            self._condition.notify_all()
            return True

    def fail(self, job_id: str, *, worker_id: str, owner_epoch: int, error_code: str, error_msg: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if (
                job is None
                or job["state"] != "running"
                or job["worker_id"] != str(worker_id)
                or int(job["owner_epoch"]) != int(owner_epoch)
            ):
                return False
            job.update(
                state="failed",
                error_code=str(error_code),
                error_message=str(error_msg),
                updated_at=_iso(),
                lease_expires_at=_iso(),
            )
            return True

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return None if job is None else dict(job)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [{**job, "scope": job["scope"].model_dump(mode="json")} for job in self._jobs.values()]


class PgSkipLockedJobQueue:
    """PostgreSQL JobQueue using workbench_tasks + FOR UPDATE SKIP LOCKED."""

    def __init__(self, backend: Any, *, table: str = "gaw_business.workbench_tasks") -> None:
        if isinstance(backend, str):
            from core.storage.postgres.backend import PostgresBackend

            backend = PostgresBackend(backend)
        self.backend = backend
        self.table = table
        self._default_scope: Scope | None = None

    def _with_scope(self, scope: Scope | None, fn: Any) -> Any:
        effective_scope = scope or self._default_scope
        if effective_scope is not None:
            _scope_payload(effective_scope)
            with self.backend.scoped_transaction(effective_scope, "job_queue") as conn:
                return fn(conn)
        conn = self.backend.connect()
        try:
            with conn.transaction():
                conn.execute("SET LOCAL search_path = gaw_business, public")
                return fn(conn)
        finally:
            conn.close()

    def enqueue(self, *, scope: Scope, kind: str, payload: dict[str, Any], dedupe_key: str | None = None) -> str:
        scoped = _scope_payload(scope)
        self._default_scope = scope.model_copy(deep=True)
        encoded = _json_payload(payload)
        job_id = f"JOB-{uuid.uuid4().hex[:16].upper()}"
        key = dedupe_key or job_id
        now = _iso()

        def _do(conn: Any) -> str:
            existing = conn.execute(
                f"""SELECT task_id FROM {self.table}
                    WHERE project_id=%s AND lot_id=%s AND actor_subject='job_queue'
                      AND operation_key=%s LIMIT 1""",
                (scope.project_id, scope.lot_id, key),
            ).fetchone()
            if existing is not None:
                return str(existing["task_id"])
            conn.execute(
                f"""INSERT INTO {self.table}(
                        project_id,lot_id,task_id,kind,zone_id,state,revision,
                        progress_json,result_json,error_json,subject_type,subject_id,
                        actor_subject,operation_key,created_at,updated_at,owner_epoch,
                        lease_until,payload_json,owner_worker,lease_expires_at,org_id)
                    VALUES(%s,%s,%s,%s,'queue','queued',1,'{{}}',NULL,NULL,
                        NULL,NULL,'job_queue',%s,%s,%s,0,NULL,%s,NULL,NULL,%s)""",
                (scope.project_id, scope.lot_id, job_id, str(kind), key, now, now, encoded, scoped["org_id"]),
            )
            return job_id

        return str(self._with_scope(scope, _do))

    @staticmethod
    def _job(row: Any) -> ClaimedJob:
        scope = Scope(
            project_id=str(row["project_id"]), lot_id=str(row["lot_id"]), org_id=str(row.get("org_id") or "default")
        )
        try:
            payload = json.loads(str(row.get("payload_json") or "{}"))
        except ValueError:
            payload = {}
        return ClaimedJob(
            job_id=str(row["task_id"]),
            scope=scope,
            kind=str(row["kind"]),
            payload=payload if isinstance(payload, dict) else {},
            worker_id=str(row.get("owner_worker") or ""),
            owner_epoch=int(row.get("owner_epoch") or 0),
            lease_expires_at=str(row.get("lease_expires_at") or ""),
            attempts=max(1, int(row.get("revision") or 1)),
        )

    def claim_next(
        self, *, worker_id: str, owner_epoch: int, lease_seconds: int = 120, scope: Scope | None = None
    ) -> ClaimedJob | None:
        now = _iso()
        lease_until = _iso(datetime.now(UTC) + timedelta(seconds=max(1, int(lease_seconds))))
        effective_scope = scope or self._default_scope
        scope_filter = ""
        scope_params: list[Any] = []
        if effective_scope is not None:
            scope_filter = " AND org_id=%s AND project_id=%s AND lot_id=%s"
            scope_params = [str(effective_scope.org_id), effective_scope.project_id, effective_scope.lot_id]
        sql = f"""
            WITH next_job AS (
                SELECT task_id, project_id, lot_id, org_id FROM {self.table}
                 WHERE (state='queued'
                        OR (state='running'
                            AND (lease_expires_at IS NULL OR lease_expires_at < now())))
                 {scope_filter}
                 ORDER BY created_at, task_id
                 FOR UPDATE SKIP LOCKED
                 LIMIT 1
            )
            UPDATE {self.table} t
               SET state='running', owner_epoch=%s, owner_worker=%s,
                   lease_until=%s,
                   lease_expires_at=now() + make_interval(secs => %s),
                   revision=t.revision+1, updated_at=%s
              FROM next_job
             WHERE t.task_id=next_job.task_id AND t.project_id=next_job.project_id
               AND t.lot_id=next_job.lot_id
             RETURNING t.*
        """
        params = scope_params + [int(owner_epoch), str(worker_id), lease_until,
                                 max(1, int(lease_seconds)), now]
        row = self._with_scope(scope, lambda conn: conn.execute(sql, tuple(params)).fetchone())
        return None if row is None else self._job(row)

    def renew_lease(
        self, job_id: str, *, worker_id: str, owner_epoch: int, lease_seconds: int = 120, scope: Scope | None = None
    ) -> bool:
        now = _iso()
        lease_until = _iso(datetime.now(UTC) + timedelta(seconds=max(1, int(lease_seconds))))

        def _do(conn: Any) -> bool:
            row = conn.execute(
                f"""UPDATE {self.table}
                       SET lease_until=%s, lease_expires_at=now() + make_interval(secs => %s),
                           updated_at=%s
                     WHERE task_id=%s AND owner_worker=%s AND owner_epoch=%s
                       AND state='running'
                     RETURNING task_id""",
                (lease_until, max(1, int(lease_seconds)), now, str(job_id), str(worker_id), int(owner_epoch)),
            ).fetchone()
            return row is not None

        return bool(self._with_scope(scope, _do))

    def complete(
        self, job_id: str, *, worker_id: str, owner_epoch: int, result_json: str, scope: Scope | None = None
    ) -> bool:
        now = _iso()

        def _do(conn: Any) -> bool:
            row = conn.execute(
                f"""UPDATE {self.table}
                       SET state='completed', result_json=%s, lease_until=NULL,
                           lease_expires_at=NULL, updated_at=%s
                     WHERE task_id=%s AND owner_worker=%s AND owner_epoch=%s
                       AND state='running'
                     RETURNING task_id""",
                (str(result_json), now, str(job_id), str(worker_id), int(owner_epoch)),
            ).fetchone()
            return row is not None

        return bool(self._with_scope(scope, _do))

    def fail(
        self,
        job_id: str,
        *,
        worker_id: str,
        owner_epoch: int,
        error_code: str,
        error_msg: str,
        scope: Scope | None = None,
    ) -> bool:
        now = _iso()
        error_json = json.dumps(
            {"code": str(error_code), "message": str(error_msg)}, ensure_ascii=False, separators=(",", ":")
        )

        def _do(conn: Any) -> bool:
            row = conn.execute(
                f"""UPDATE {self.table}
                       SET state='failed', error_json=%s, lease_until=NULL,
                           lease_expires_at=NULL, updated_at=%s
                     WHERE task_id=%s AND owner_worker=%s AND owner_epoch=%s
                       AND state='running'
                     RETURNING task_id""",
                (error_json, now, str(job_id), str(worker_id), int(owner_epoch)),
            ).fetchone()
            return row is not None

        return bool(self._with_scope(scope, _do))

    def get(self, job_id: str, *, scope: Scope | None = None) -> dict[str, Any] | None:
        def _do(conn: Any) -> Any:
            return conn.execute(f"SELECT * FROM {self.table} WHERE task_id=%s LIMIT 1", (str(job_id),)).fetchone()

        row = self._with_scope(scope, _do)
        return None if row is None else dict(row)


def job_queue_from_env(backend: Any | None = None) -> JobQueue:
    mode = (os.environ.get("GAW_JOB_QUEUE") or "inproc").strip().lower()
    if mode == "pg_skip_locked":
        target = (
            backend
            if backend is not None
            else (os.environ.get("GAW_DATABASE_URL") or os.environ.get("GAW_POSTGRES_DSN", ""))
        )
        return PgSkipLockedJobQueue(target)
    return InProcessJobQueue()


__all__ = [
    "ClaimedJob",
    "InProcessJobQueue",
    "JobQueue",
    "PgSkipLockedJobQueue",
    "job_queue_from_env",
]
