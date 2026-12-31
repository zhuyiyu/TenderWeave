"""Scoped persistence helpers for the V1.1 workbench service."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, get_args
from collections.abc import Iterator

from pydantic import TypeAdapter, ValidationError

from core.errors import DomainError, IdempotencyConflictError, InvalidInputError, NotFoundError
from core.models import ActorContext, Id, Scope
from core.storage.business import open_scoped_repository
from core.storage.db import ProjectPaths, parse_utc

HEX64 = re.compile(r"^[a-f0-9]{64}$")
ZERO_HASH = "0" * 64
_ID_ADAPTER = TypeAdapter(Id)


def valid_invocation_log_ids(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        try:
            log_id = _ID_ADAPTER.validate_python(item, strict=True)
        except ValidationError:
            continue
        if log_id not in seen:
            result.append(log_id)
            seen.add(log_id)
    return result


def normalize_task_result(result: dict[str, Any]) -> dict[str, Any]:
    cleaned = {key: value for key, value in result.items() if not str(key).startswith("_")}
    if "invocation_log_ids" not in cleaned:
        return cleaned
    return {**cleaned, "invocation_log_ids": valid_invocation_log_ids(cleaned["invocation_log_ids"])}


def elapsed_ms_since_start(row: Any, current_now: datetime | None = None) -> int:
    started_raw = None
    try:
        started_raw = row["started_at"] or row["created_at"]
    except (KeyError, IndexError, TypeError):
        try:
            started_raw = row["created_at"]
        except (KeyError, IndexError, TypeError):
            started_raw = None
    if not started_raw:
        return 0
    try:
        started_dt = parse_utc(started_raw)
        if started_dt is None:
            return 0
        current_dt = current_now or now()
        delta_ms = round((current_dt - started_dt).total_seconds() * 1000)
        return max(1, delta_ms) if delta_ms >= 0 else 0
    except Exception:
        return 0


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:20]}"


def now() -> datetime:
    return datetime.now(UTC)


def iso(value: datetime | None = None) -> str:
    return (value or now()).astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def digest(value: Any) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def json_load(value: str | None, fallback: Any) -> Any:
    if not value:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return fallback


def source_key(filename: str) -> str:
    import unicodedata
    name = unicodedata.normalize("NFC", str(filename or ""))
    if not name or name in {".", ".."} or "/" in name or "\\" in name or any(
        not ch.isprintable() or ch in "\x00\x1f" for ch in name
    ):
        raise InvalidInputError("文件名不合法", field="filename")
    return "wb:" + hashlib.sha256(name.encode("utf-8")).hexdigest()


def next_source_version(conn, scope: Scope, key: str) -> tuple[int, str | None]:
    row = conn.execute(
        "SELECT version,source_doc_id FROM sources WHERE project_id=? AND lot_id=? AND source_key=? "
        "ORDER BY version DESC LIMIT 1",
        (scope.project_id, scope.lot_id, key),
    ).fetchone()
    return (int(row["version"]) + 1, row["source_doc_id"]) if row else (1, None)


def json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


class StaleRevisionError(DomainError):
    """A V1.1 revision is stale while preserving the platform error code."""

    code = "STALE_REVISION"
    http_status = 409
    cli_exit = 5


_ACTIVE_TX: ContextVar[tuple[Any, Any, Any] | None] = ContextVar("gaw_workbench_tx", default=None)


class WorkbenchRepository:
    def __init__(self, projects_root: Path, backend=None) -> None:
        self.projects_root = projects_root.resolve()
        self.backend = backend

    @staticmethod
    def has_active_transaction() -> bool:
        return _ACTIVE_TX.get() is not None

    def state_mode_if_exists(self, scope: Scope, actor: ActorContext) -> str | None:
        _paths, conn, _repo = open_scoped_repository(self.projects_root, scope, actor)
        try:
            row = conn.execute(
                "SELECT mode FROM lot_workbench_state WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id),
            ).fetchone()
            return row["mode"] if row is not None else None
        finally:
            conn.close()

    @contextmanager
    def heavy(self):
        from core.errors import DomainError
        from core.storage.heavy_slots import HeavySlotUnavailable, heavy_slot_coordinator

        coordinator = heavy_slot_coordinator(self.projects_root, self.backend)
        try:
            with coordinator.acquire(blocking=False):
                yield
        except HeavySlotUnavailable:
            class _HeavyBusy(DomainError):
                code = "HEAVY_SLOT_UNAVAILABLE"
                http_status = 429
                retryable = True

            raise _HeavyBusy("每部署最多 2 个重型任务并发，请稍后重试") from None

    @contextmanager
    def transaction(self, scope: Scope, actor: ActorContext) -> Iterator[tuple[ProjectPaths, Any, Any]]:
        """One connection/transaction for challenge consumption + business write."""
        active = _ACTIVE_TX.get()
        if active is not None:
            yield active
            return
        paths, conn, repo = open_scoped_repository(self.projects_root, scope, actor)
        token = None
        try:
            self.ensure_state(conn, scope, actor)
            row = conn.execute(
                "SELECT temporary_owner,expires_at FROM lot_workbench_state WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id),
            ).fetchone()
            if row is not None and row["temporary_owner"] and row["expires_at"] and row["expires_at"] <= iso():
                from core.errors import QuickWorkspaceExpiredError

                raise QuickWorkspaceExpiredError("临时工作区已到期")
            from core.storage.business import begin_transaction, commit_transaction, rollback_transaction

            begin_transaction(conn)
            token = _ACTIVE_TX.set((paths, conn, repo))
            yield paths, conn, repo
            try:
                commit_transaction(conn)
            except Exception as exc:
                if "no transaction is active" not in str(exc).lower():
                    raise
        except BaseException:
            try:
                from core.storage.business import rollback_transaction

                rollback_transaction(conn)
            except Exception:
                pass
            raise
        finally:
            if token is not None:
                _ACTIVE_TX.reset(token)
            conn.close()

    @contextmanager
    def open_readonly(self, scope: Scope, actor: ActorContext) -> Iterator[tuple[ProjectPaths, Any, Any]]:
        """Scoped read-only connection that never initializes business state or touches sidecars."""
        from core.storage.business import configured_backend, enable_read_only_connection

        if configured_backend() == "postgres":
            paths, conn, repo = open_scoped_repository(self.projects_root, scope, actor)
            try:
                try:
                    enable_read_only_connection(conn)
                except Exception:
                    conn.close()
                    raise
                yield paths, conn, repo
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            return
        from core.storage.db import open_project_readonly
        from core.storage.repository import Repository

        paths, conn = open_project_readonly(self.projects_root, scope.project_id)
        repo = Repository(paths, conn)
        try:
            try:
                repo.get_lot(scope)
                enable_read_only_connection(conn)
            except BaseException:
                try:
                    conn.close()
                except Exception:
                    pass
                raise
            yield paths, conn, repo
        finally:
            try:
                conn.close()
            except Exception:
                pass

    @contextmanager
    def open(self, scope: Scope, actor: ActorContext) -> Iterator[tuple[ProjectPaths, Any, Any]]:
        active = _ACTIVE_TX.get()
        if active is not None:
            paths, conn, repo = active
            self.ensure_state(conn, scope, actor)
            yield paths, conn, repo
            return
        paths, conn, repo = open_scoped_repository(self.projects_root, scope, actor)
        try:
            self.ensure_state(conn, scope, actor)
            row = conn.execute(
                "SELECT temporary_owner,expires_at FROM lot_workbench_state WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id),
            ).fetchone()
            if row is not None and row["temporary_owner"] and row["expires_at"] and row["expires_at"] <= iso():
                from core.errors import QuickWorkspaceExpiredError

                raise QuickWorkspaceExpiredError("临时工作区已到期")
            yield paths, conn, repo
        finally:
            conn.close()

    @staticmethod
    def ensure_state(conn, scope: Scope, actor: ActorContext, *, temporary_owner: str | None = None,
                     expires_at: str | None = None) -> None:
        exists = conn.execute(
            "SELECT 1 FROM lot_workbench_state WHERE project_id=? AND lot_id=?",
            (scope.project_id, scope.lot_id),
        ).fetchone()
        if exists is not None:
            from core.storage.business import ensure_legacy_editor_columns
            ensure_legacy_editor_columns(conn)
            return
        conn.execute(
            """INSERT INTO lot_workbench_state(
                   project_id,lot_id,mode,operator,updated_at,temporary_owner,expires_at)
               VALUES(?,?,'v11',?,?,?,?)
               ON CONFLICT(project_id,lot_id) DO NOTHING""",
            (scope.project_id, scope.lot_id, actor.operator, iso(), temporary_owner, expires_at),
        )

    @staticmethod
    def state(conn, scope: Scope) -> Any:
        row = conn.execute(
            "SELECT * FROM lot_workbench_state WHERE project_id=? AND lot_id=?",
            (scope.project_id, scope.lot_id),
        ).fetchone()
        if row is None:
            raise NotFoundError("标包工作状态不存在")
        return row

    @staticmethod
    def bump(conn, scope: Scope, field: str, *, expected: int | None = None) -> int:
        allowed = {
            "baseline_revision", "assignment_revision", "intake_revision", "deviation_revision",
            "document_revision", "current_assembly_revision", "deadline_revision", "outline_revision",
        }
        if field not in allowed:
            raise InvalidInputError("非法修订字段", field="expected_revision")
        row = WorkbenchRepository.state(conn, scope)
        current = int(row[field])
        if expected is not None and expected != current:
            raise StaleRevisionError(
                "内容已更新，请刷新后重试",
                details={"current_revision": current},
            )
        value = current + 1
        conn.execute(
            f"UPDATE lot_workbench_state SET {field}=?, updated_at=? WHERE project_id=? AND lot_id=?",
            (value, iso(), scope.project_id, scope.lot_id),
        )
        return value

    @staticmethod
    def idempotent(conn, scope: Scope, actor: ActorContext, command: str, operation_key: str,
                   request: Any, *, strict: bool = True) -> dict[str, Any] | None:
        wanted = digest(request)
        row = conn.execute(
            """SELECT request_digest,receipt_json FROM workbench_commands
               WHERE project_id=? AND lot_id=? AND actor_subject=? AND command=? AND operation_key=?""",
            (scope.project_id, scope.lot_id, actor.operator, command, operation_key),
        ).fetchone()
        if row is None:
            return None
        if strict and row["request_digest"] != wanted:
            raise IdempotencyConflictError("操作编号已用于另一请求")
        return json_load(row["receipt_json"], {})

    @staticmethod
    def remember(conn, scope: Scope, actor: ActorContext, command: str, operation_key: str,
                 request: Any, receipt: dict[str, Any], task_id: str | None = None) -> None:
        conn.execute(
            """INSERT INTO workbench_commands(
                   project_id,lot_id,actor_subject,command,operation_key,request_digest,
                   receipt_json,task_id,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(project_id,lot_id,actor_subject,command,operation_key) DO NOTHING""",
            (
                scope.project_id, scope.lot_id, actor.operator, command, operation_key,
                digest(request), json_dump(receipt), task_id, iso(),
            ),
        )

    @staticmethod
    def create_task(conn, scope: Scope, actor: ActorContext, *, kind: str, zone_id: str,
                    operation_key: str, subject: tuple[str, str] | None = None,
                    result: dict[str, Any] | None = None, state: str = "completed") -> dict[str, Any]:
        if result is not None:
            result = normalize_task_result(result)
        try:
            return WorkbenchRepository._create_task_impl(
                conn, scope, actor, kind=kind, zone_id=zone_id, operation_key=operation_key,
                subject=subject, result=result, state=state,
            )
        except BaseException:
            # A failed task insert must not leave a fresh zone lock behind.
            conn.execute(
                "DELETE FROM workbench_zone_locks WHERE project_id=? AND lot_id=? AND zone_id=? "
                "AND task_id NOT IN (SELECT task_id FROM workbench_tasks WHERE project_id=? AND lot_id=?)",
                (scope.project_id, scope.lot_id, zone_id, scope.project_id, scope.lot_id),
            )
            raise

    @staticmethod
    def _create_task_impl(conn, scope: Scope, actor: ActorContext, *, kind: str, zone_id: str,
                          operation_key: str, subject: tuple[str, str] | None = None,
                          result: dict[str, Any] | None = None, state: str = "completed") -> dict[str, Any]:
        from core.errors import ZoneLockedError

        task_id = new_id("TASK")
        revision = 1
        lock = conn.execute(
            "SELECT task_id,lease_until FROM workbench_zone_locks WHERE project_id=? AND lot_id=? AND zone_id=?",
            (scope.project_id, scope.lot_id, zone_id),
        ).fetchone()
        if lock is not None and lock["lease_until"] > iso():
            raise ZoneLockedError("此区域正在处理其他任务",
                                  details={"zone_id": zone_id, "task_id": lock["task_id"]})
        conn.execute(
            """INSERT INTO workbench_zone_locks(project_id,lot_id,zone_id,task_id,epoch,lease_until,updated_at)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(project_id,lot_id,zone_id) DO UPDATE SET task_id=excluded.task_id,
                 epoch=workbench_zone_locks.epoch+1,lease_until=excluded.lease_until,updated_at=excluded.updated_at""",
            (scope.project_id, scope.lot_id, zone_id, task_id, 1, iso_add_seconds(300), iso()),
        )
        initial_state = "running" if state == "completed" else state
        progress = {"stage": "extracting" if state == "completed" else "queued",
                    "stage_label": "正在处理" if state == "completed" else "排队中",
                    "current_page": None, "total_pages": None, "percent": 10 if state == "completed" else 0,
                    "progress_pct": 10 if state == "completed" else 0,
                    "elapsed_ms": 0, "eta_seconds": None, "identified_star_count": None,
                    "message": "正在处理" if state == "completed" else "等待执行"}
        conn.execute(
            """INSERT INTO workbench_tasks(
                   project_id,lot_id,task_id,kind,zone_id,state,revision,progress_json,result_json,
                   subject_type,subject_id,actor_subject,operation_key,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                scope.project_id, scope.lot_id, task_id, kind, zone_id, initial_state, revision,
                json_dump(progress), json_dump(result) if result is not None else None,
                subject[0] if subject else None, subject[1] if subject else None,
                actor.operator, operation_key, iso(), iso(),
            ),
        )
        if initial_state == "queued":
            from core.storage.business import register_workbench_worker_scope
            register_workbench_worker_scope(conn, scope, iso())
        WorkbenchRepository.append_task_event(
            conn, scope, task_id, revision, "state", initial_state, {"result": result} if result else {},
        )
        conn.execute(
            """INSERT INTO workbench_task_events(project_id,lot_id,task_id,event_id,revision,event_type,state,payload_json,occurred_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (scope.project_id, scope.lot_id, task_id, f"{task_id}-progress-1", 1,
             "progress", initial_state, json_dump(progress), iso()),
        )
        if state == "completed":
            final_progress = {**progress, "stage": "publishing", "stage_label": "已完成",
                              "percent": 100, "progress_pct": 100, "message": "处理完成"}
            revision = 2
            conn.execute(
                "UPDATE workbench_tasks SET state='completed',revision=?,progress_json=?,updated_at=? "
                "WHERE project_id=? AND lot_id=? AND task_id=?",
                (revision, json_dump(final_progress), iso(), scope.project_id, scope.lot_id, task_id),
            )
            WorkbenchRepository.append_task_event(
                conn, scope, task_id, revision, "state", "completed", {"result": result} if result else {},
            )
            conn.execute(
                """INSERT INTO workbench_task_events(project_id,lot_id,task_id,event_id,revision,event_type,state,payload_json,occurred_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, task_id, f"{task_id}-progress-2", revision,
                 "progress", "completed", json_dump(final_progress), iso()),
            )
        conn.execute(
            "UPDATE workbench_zone_locks SET lease_until=?,updated_at=? "
            "WHERE project_id=? AND lot_id=? AND zone_id=? AND task_id=?",
            (iso(), iso(), scope.project_id, scope.lot_id, zone_id, task_id),
        )
        return {
            "task_id": task_id,
            "scope": {"project_id": scope.project_id, "lot_id": scope.lot_id},
            "kind": kind,
            "state": state,
            "revision": revision,
            "zone_id": zone_id,
            "status_url": f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/workbench/tasks/{task_id}",
            "events_url": f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/workbench/tasks/{task_id}/events",
            "subject": {"type": subject[0], "id": subject[1]} if subject else None,
        }

    @staticmethod
    def append_task_event(conn, scope: Scope, task_id: str, revision: int, event_type: str,
                          state: str, payload: dict[str, Any]) -> None:
        if isinstance(payload.get("result"), dict):
            payload = {**payload, "result": normalize_task_result(payload["result"])}
        event_id = f"{task_id}-event-{revision}"
        conn.execute(
            """INSERT INTO workbench_task_events(
                   project_id,lot_id,task_id,event_id,revision,event_type,state,payload_json,occurred_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (scope.project_id, scope.lot_id, task_id, event_id, revision, event_type,
             state, json_dump(payload), iso()),
        )

    @staticmethod
    def complete_claimed_task(conn, scope: Scope, task_id: str, owner_epoch: int,
                              result: dict[str, Any]) -> None:
        """Complete a claimed task in the caller's business publication transaction."""
        from core.services.workbench.review_graph import ReviewEpochLost
        from core.storage.business import read_workbench_task

        result = normalize_task_result(result)
        row = read_workbench_task(conn, scope, task_id, lock=True)
        if (row is not None and row["state"] == "completed"
                and int(row["owner_epoch"] or 0) == owner_epoch
                and json_load(row["result_json"], {}) == result):
            return
        timestamp = iso()
        if (row is None or row["state"] != "running" or int(row["owner_epoch"] or 0) != owner_epoch
                or not row["lease_until"] or str(row["lease_until"]) < timestamp):
            raise ReviewEpochLost("workbench task lease expired before business publication")
        progress = json_load(row["progress_json"], {}) or {}
        elapsed_ms = elapsed_ms_since_start(row)
        progress.update({"stage": "publishing", "stage_label": "已完成", "percent": 100,
                         "progress_pct": 100, "elapsed_ms": elapsed_ms, "message": "处理完成"})
        revision = int(row["revision"]) + 1
        updated = conn.execute(
            "UPDATE workbench_tasks SET state='completed',revision=?,result_json=?,error_json=NULL,"
            "progress_json=?,updated_at=? WHERE project_id=? AND lot_id=? AND task_id=? "
            "AND state='running' AND owner_epoch=? AND revision=? AND lease_until>=?",
            (revision, json_dump(result), json_dump(progress), timestamp, scope.project_id, scope.lot_id,
             task_id, owner_epoch, int(row["revision"]), timestamp),
        )
        if updated.rowcount != 1:
            raise ReviewEpochLost("workbench task changed during business publication")
        WorkbenchRepository.append_task_event(conn, scope, task_id, revision, "state", "completed",
                                              {"result": result})
        conn.execute("DELETE FROM workbench_zone_locks WHERE project_id=? AND lot_id=? AND task_id=?",
                     (scope.project_id, scope.lot_id, task_id))

    @staticmethod
    def renew_tender_lease(conn, scope: Scope, task_id: str, owner_epoch: int, now: str | None = None) -> str:
        from core.services.workbench.review_graph import ReviewEpochLost
        from core.storage.business import read_workbench_task

        row = read_workbench_task(conn, scope, task_id, lock=True)
        current_now = iso()
        if (row is None or str(row["project_id"]) != scope.project_id
                or str(row["lot_id"]) != scope.lot_id
                or row["kind"] != "tender_ingest" or row["state"] != "running"
                or int(row["owner_epoch"] or 0) != int(owner_epoch)
                or not row["lease_until"] or str(row["lease_until"]) < current_now):
            raise ReviewEpochLost("tender task lease expired or epoch changed")
        base_dt = parse_utc(current_now)
        target_lease = iso((base_dt or datetime.now(UTC)) + timedelta(seconds=300))
        existing_lease = str(row["lease_until"] or "")
        next_lease = existing_lease if existing_lease > target_lease else target_lease
        updated = conn.execute(
            "UPDATE workbench_tasks SET lease_until=?,updated_at=? "
            "WHERE project_id=? AND lot_id=? AND task_id=? AND kind='tender_ingest' "
            "AND state='running' AND owner_epoch=? AND lease_until IS NOT NULL AND lease_until>=?",
            (next_lease, current_now, scope.project_id, scope.lot_id, task_id, int(owner_epoch), current_now),
        )
        if updated.rowcount != 1:
            raise ReviewEpochLost("tender task lease expired during renewal")
        return next_lease

    @staticmethod
    def reserve_tender_attempt(conn, scope: Scope, task_id: str, owner_epoch: int, cap: int,
                               now: str | None = None) -> None:
        from core.services.workbench.llm_client import WorkbenchLLMError
        from core.services.workbench.review_graph import ReviewEpochLost
        from core.storage.business import read_workbench_task

        row = read_workbench_task(conn, scope, task_id, lock=True)
        current_now = iso()
        if (row is None or str(row["project_id"]) != scope.project_id
                or str(row["lot_id"]) != scope.lot_id
                or row["kind"] != "tender_ingest" or row["state"] != "running"
                or int(row["owner_epoch"] or 0) != int(owner_epoch)
                or not row["lease_until"] or str(row["lease_until"]) < current_now):
            raise ReviewEpochLost("tender task lease expired or epoch changed before attempt")
        raw_result = json_load(row["result_json"], None)
        data = dict(raw_result) if isinstance(raw_result, dict) else {}
        persisted_cap = data.get("_tender_call_cap")
        effective_cap = int(cap)
        if persisted_cap is not None:
            effective_cap = min(effective_cap, int(persisted_cap))
        used = int(data.get("_tender_attempts") or 0)
        if used >= effective_cap:
            raise WorkbenchLLMError(
                "模型调用次数已达上限，请缩小输入后重试",
                code="LLM_CALL_BUDGET_EXCEEDED", retryable=False,
            )
        data["_tender_attempts"] = used + 1
        revision = int(row["revision"]) + 1
        updated = conn.execute(
            "UPDATE workbench_tasks SET result_json=?,revision=?,updated_at=? "
            "WHERE project_id=? AND lot_id=? AND task_id=? AND kind='tender_ingest' "
            "AND state='running' AND owner_epoch=? AND revision=? AND lease_until IS NOT NULL AND lease_until>=?",
            (json_dump(data), revision, current_now, scope.project_id, scope.lot_id, task_id,
             int(owner_epoch), int(row["revision"]), current_now),
        )
        if updated.rowcount != 1:
            raise ReviewEpochLost("tender task changed during attempt reservation")

    @staticmethod
    def record_tender_call_cap(conn, scope: Scope, task_id: str, owner_epoch: int, cap: int) -> int:
        from core.services.workbench.review_graph import ReviewEpochLost
        from core.storage.business import read_workbench_task

        row = read_workbench_task(conn, scope, task_id, lock=True)
        current_now = iso()
        if (row is None or str(row["project_id"]) != scope.project_id
                or str(row["lot_id"]) != scope.lot_id
                or row["kind"] != "tender_ingest" or row["state"] != "running"
                or int(row["owner_epoch"] or 0) != int(owner_epoch)
                or not row["lease_until"] or str(row["lease_until"]) < current_now):
            raise ReviewEpochLost("tender task lease expired or epoch changed while updating call cap")
        raw_result = json_load(row["result_json"], None)
        data = dict(raw_result) if isinstance(raw_result, dict) else {}
        prev_cap = data.get("_tender_call_cap")
        next_cap = max(1, min(int(prev_cap), int(cap)) if prev_cap is not None else int(cap))
        if prev_cap is not None and int(prev_cap) == next_cap:
            return next_cap
        data["_tender_call_cap"] = next_cap
        revision = int(row["revision"]) + 1
        updated = conn.execute(
            "UPDATE workbench_tasks SET result_json=?,revision=?,updated_at=? "
            "WHERE project_id=? AND lot_id=? AND task_id=? AND kind='tender_ingest' "
            "AND state='running' AND owner_epoch=? AND revision=? AND lease_until IS NOT NULL AND lease_until>=?",
            (json_dump(data), revision, current_now, scope.project_id, scope.lot_id, task_id,
             int(owner_epoch), int(row["revision"]), current_now),
        )
        if updated.rowcount != 1:
            raise ReviewEpochLost("tender task changed while tightening call cap")
        return next_cap

    @staticmethod
    def task_view(conn, scope: Scope, task_id: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM workbench_tasks WHERE project_id=? AND lot_id=? AND task_id=?",
            (scope.project_id, scope.lot_id, task_id),
        ).fetchone()
        if row is None:
            raise NotFoundError("任务不存在", field="task_id")
        return WorkbenchRepository._task_row(row)

    @staticmethod
    def _task_row(row) -> dict[str, Any]:
        result = json_load(row["result_json"], None)
        if isinstance(result, dict):
            from core.contracts.workbench import TaskResult
            public_fields = {key: value for key, value in result.items()
                             if key in TaskResult.model_fields}
            if row["state"] in {"queued", "running"} and not public_fields:
                result = None
            else:
                result = normalize_task_result(public_fields)
        progress = json_load(row["progress_json"], None)
        if isinstance(progress, dict):
            from core.contracts.workbench import Progress
            allowed_stages = set(get_args(Progress.model_fields["stage"].annotation))
            progress = {key: value for key, value in progress.items() if key in Progress.model_fields}
            if progress.get("stage") not in allowed_stages:
                progress["stage"] = "publishing"
            progress.setdefault("stage_label", "处理完成" if row["state"] == "completed" else "处理失败")
            progress.setdefault("elapsed_ms", 0)
            progress.setdefault("message", "")
        error = json_load(row["error_json"], None)
        if isinstance(error, dict):
            from core.contracts.workbench import UserError
            from core.security.error_projection import TENDER_ERROR_CODES, project_error
            if error.get("code") in TENDER_ERROR_CODES:
                error = project_error(
                    code=str(error["code"]),
                    details=error.get("details"),
                    request_id=error.get("request_id") if isinstance(error.get("request_id"), str) else None,
                )
            error = {key: value for key, value in error.items() if key in UserError.model_fields}
            error.setdefault("code", "INTERNAL_ERROR")
            error.setdefault("message", "服务暂时无法完成请求")
            error.setdefault("retryable", False)
            error.setdefault("user_title", error["message"])
            error.setdefault("user_reason", error.get("reason") or error["message"])
            error.setdefault("user_next_step", "请根据提示修复后重试")
        return {
            "task_id": row["task_id"],
            "scope": {"project_id": row["project_id"], "lot_id": row["lot_id"]},
            "kind": row["kind"],
            "state": row["state"],
            "revision": int(row["revision"]),
            "zone_id": row["zone_id"],
            "status_url": f"/api/v1/projects/{row['project_id']}/lots/{row['lot_id']}/workbench/tasks/{row['task_id']}",
            "events_url": f"/api/v1/projects/{row['project_id']}/lots/{row['lot_id']}/workbench/tasks/{row['task_id']}/events",
            "subject": {"type": row["subject_type"], "id": row["subject_id"]} if row["subject_type"] else None,
            "progress": progress,
            "result": result,
            "error": error,
            "created_at": parse_utc(row["created_at"]),
            "updated_at": parse_utc(row["updated_at"]),
        }

    def task(self, scope: Scope, actor: ActorContext, task_id: str) -> dict[str, Any]:
        with self.open(scope, actor) as (_, conn, _repo):
            return self.task_view(conn, scope, task_id)

    @staticmethod
    def task_events(conn, scope: Scope, task_id: str, last_event_id: str | None) -> list[dict[str, Any]]:
        rows = conn.execute(
            """SELECT * FROM workbench_task_events WHERE project_id=? AND lot_id=? AND task_id=?
               ORDER BY revision""",
            (scope.project_id, scope.lot_id, task_id),
        ).fetchall()
        seen = last_event_id is None
        out = []
        for row in rows:
            if not seen and row["event_id"] == last_event_id:
                seen = True
                continue
            if seen:
                payload = json_load(row["payload_json"], {})
                out.append({
                    "event_id": row["event_id"], "task_id": row["task_id"],
                    "scope": {"project_id": scope.project_id, "lot_id": scope.lot_id},
                    "zone_id": WorkbenchRepository.task_view(conn, scope, task_id)["zone_id"],
                    "revision": int(row["revision"]), "occurred_at": parse_utc(row["occurred_at"]),
                    "type": row["event_type"], "state": row["state"],
                    "progress": payload if row["event_type"] == "progress" else None,
                    "notice": payload.get("notice") if row["event_type"] == "notice" else None,
                    "error": (payload.get("error")
                              if isinstance(payload, dict) and row["event_type"] == "state"
                              and isinstance(payload.get("error"), dict)
                              else None),
                })
        return out

    @staticmethod
    def audit_append(conn, scope: Scope, actor: ActorContext, *, challenge_id: str,
                     action: str, target_type: str, target_id: str, target_revision: int,
                     risk_summary: str, statement_text: str, request_digest: str,
                     note: str = "") -> dict[str, Any]:
        row = conn.execute(
            "SELECT sequence,entry_hash FROM override_audit_log "
            "WHERE project_id=? AND lot_id=? ORDER BY sequence DESC LIMIT 1",
            (scope.project_id, scope.lot_id),
        ).fetchone()
        sequence = 1 if row is None else int(row["sequence"]) + 1
        prev_hash = ZERO_HASH if row is None else row["entry_hash"]
        audit_id = new_id("AUD")
        occurred = iso()
        approver = actor.approver or actor.operator
        from core.observability.otel import current_trace, new_trace
        trace = current_trace() or new_trace()
        canonical = {
            "project_id": scope.project_id, "lot_id": scope.lot_id, "sequence": sequence,
            "audit_id": audit_id, "challenge_id": challenge_id, "occurred_at": occurred,
            "operator": actor.operator, "approver": approver, "action": action,
            "target_type": target_type, "target_id": target_id,
            "target_revision": target_revision, "risk_summary": risk_summary,
            "statement_text": statement_text, "statement_version": "v1.1",
            "acknowledged": True, "note": note, "request_digest": request_digest,
            "prev_hash": prev_hash, "hash_version": 2,
            "trace_id": trace.trace_id if trace else None,
            "span_id": trace.span_id if trace else None,
        }
        entry_hash = digest(canonical)
        from core.security.audit_envelope import build_audit_envelope

        audit_env = build_audit_envelope(actor, scope=scope, trace_id=trace.trace_id if trace else None)
        conn.execute(
            """INSERT INTO override_audit_log(
                   project_id,lot_id,sequence,audit_id,challenge_id,occurred_at,operator,approver,
                   action,target_type,target_id,target_revision,risk_summary,statement_text,
                   statement_version,acknowledged,note,request_digest,prev_hash,entry_hash,
                   hash_version,trace_id,span_id,org_id,actor_id,actor_type,delegated_by)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                scope.project_id, scope.lot_id, sequence, audit_id, challenge_id, occurred,
                actor.operator, approver, action, target_type, target_id, target_revision,
                risk_summary, statement_text, "v1.1", 1, note, request_digest, prev_hash, entry_hash,
                2, audit_env["trace_id"], trace.span_id if trace else None,
                audit_env["org_id"], audit_env["actor_id"], audit_env["actor_type"],
                audit_env["delegated_by"],
            ),
        )
        return {**canonical, "entry_hash": entry_hash}


def iso_add_seconds(seconds: int) -> str:
    return iso(now() + timedelta(seconds=seconds))
