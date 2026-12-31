"""Background TaskWorker: claim persistent tasks and drive core workflows."""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, cast
from uuid import uuid4

from core.errors import InvalidInputError, InvalidStateError
from core.models import ActorContext, Scope
from core.contracts.workflow import TaskQuery, TaskView
from core.security.error_projection import TENDER_ERROR_CODES, log_tender_warning, project_error
from core.storage.db import open_project
from core.storage.worldirs import read_work_bytes, stat_and_hash_work_file
from core.storage.repository import Repository
from core.storage.task_fences import (
    advisory_lock_context,
    assert_ocr_lease,
    assert_task_epoch,
    execution_lease_context,
)
from core.services.tasks import TaskService

logger = logging.getLogger(__name__)


_VALID_TENDER_REQ_ID = re.compile(r"ERR-[0-9a-f]{32}")


def _lease_remaining_seconds(lease_until: str, now_str: str) -> float | None:
    from core.services.workbench.repository import parse_utc

    lease_dt = parse_utc(lease_until)
    now_dt = parse_utc(now_str)
    if lease_dt is None or now_dt is None:
        return None
    return max(0.0, (lease_dt - now_dt).total_seconds())


@contextmanager
def _workbench_atomic(conn):
    """Keep a progress/terminal update and its event in one transaction."""
    conn.execute("SAVEPOINT gaw_workbench_event")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO SAVEPOINT gaw_workbench_event")
        conn.execute("RELEASE SAVEPOINT gaw_workbench_event")
        raise
    else:
        conn.execute("RELEASE SAVEPOINT gaw_workbench_event")


def _input_limits(row: Any) -> dict[str, int] | None:
    try:
        max_bytes = int(row["max_bytes"])
        max_expanded = int(row["max_expanded_bytes"])
    except (KeyError, TypeError, ValueError):
        return None
    if max_bytes <= 0 or max_expanded <= 0:
        return None
    return {"large_upload_bytes": max_bytes, "expanded_bytes": max_expanded,
            "upload_bytes": min(max_bytes, 100 * 1024 * 1024), "pdf_pages": 600}


class TaskWorker:
    def __init__(self, tasks: TaskService, *, interval: float = 0.25) -> None:
        self.tasks = tasks
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _scopes(self) -> list[Scope]:
        ready = getattr(self.tasks.store, "ready_scopes", None)
        if callable(ready):
            return list(cast(Any, ready()))
        scopes: list[Scope] = []
        root = self.tasks.projects_root
        if not root.is_dir():
            return scopes
        for child in sorted(root.iterdir()):
            if not child.is_dir() or not (child / "project.db").is_file():
                continue
            try:
                paths, conn = open_project(root, child.name)
                repo = Repository(paths, conn)
                try:
                    for lot in repo.list_lots(child.name):
                        scopes.append(Scope(project_id=child.name, lot_id=lot["lot_id"]))
                finally:
                    conn.close()
            except Exception:
                continue
        return scopes

    def _heavy_slot_context(self, backend):
        from core.storage.heavy_slots import heavy_slot_coordinator

        return heavy_slot_coordinator(self.tasks.projects_root, backend)

    def _workbench_scope_rows(self):
        from core.storage.business import open_worker_scope_connection
        from core.storage.db import open_project
        backend = getattr(self.tasks.store, "backend", None)
        if backend is not None:
            for scope in self._scopes():
                paths, conn = open_worker_scope_connection(self.tasks.projects_root, scope, backend)
                try:
                    yield paths, conn
                finally:
                    conn.close()
            return
        root = self.tasks.projects_root
        if not root.is_dir():
            return
        for child in sorted(root.iterdir()):
            if not child.is_dir() or not (child / "project.db").is_file():
                continue
            try:
                paths, conn = open_project(root, child.name)
            except Exception:
                logger.warning("workbench scope skipped (%s, discovery)", child.name)
                continue
            try:
                yield paths, conn
            finally:
                conn.close()

    def replay_llm_outbox(self) -> None:
        """Best-effort replay of business calls that missed settings projection."""
        from core.services.workbench.repository import iso
        core = self.tasks.core
        if core is None:
            return
        for _paths, conn in self._workbench_scope_rows():
            try:
                rows = conn.execute(
                    """SELECT o.log_id,l.slot,l.provider_id,l.model_id,l.status,l.error_code,
                              l.input_tokens,l.output_tokens,l.latency_ms,l.created_at
                       FROM llm_invocation_outbox o JOIN llm_invocation_logs l ON l.log_id=o.log_id
                       WHERE o.delivered_at IS NULL AND l.status IN ('ok','error') ORDER BY o.log_id LIMIT 50"""
                ).fetchall()
            except Exception:
                continue
            for row in rows:
                try:
                    core.settings.repository.record_probe({
                        "log_id": row["log_id"], "project_id": None, "lot_id": None,
                        "slot": row["slot"], "provider_id": row["provider_id"],
                        "model_id": row["model_id"], "status": row["status"],
                        "error_code": row["error_code"], "input_tokens": row["input_tokens"],
                        "output_tokens": row["output_tokens"], "latency_ms": row["latency_ms"],
                        "created_at": row["created_at"],
                    })
                    conn.execute("UPDATE llm_invocation_outbox SET delivered_at=? WHERE log_id=?",
                                 (iso(), row["log_id"]))
                except Exception:
                    continue


    @staticmethod
    def _batch_progress(conn, scope, row, done: int, total: int,
                        *, owner_epoch: int | None = None,
                        renew_lease: bool = True) -> None:
        if total <= 0:
            return
        from core.services.workbench.repository import (
            elapsed_ms_since_start, iso, iso_add_seconds, json_dump, json_load,
        )
        from core.services.workbench.review_graph import ReviewEpochLost
        from core.storage.business import immediate_transaction_if_idle, read_workbench_task

        with immediate_transaction_if_idle(conn), _workbench_atomic(conn):
            current = read_workbench_task(conn, scope, row["task_id"], lock=True)
            if current is None:
                raise ReviewEpochLost("workbench task missing during batch progress")
            previous = json_load(current["progress_json"], {}) or {}
            prev_done = int(previous.get("completed_batches", 0) or 0)
            prev_total = int(previous.get("total_batches", 0) or 0)
            prev_label = str(previous.get("stage_label") or "")
            is_supplement = (
                prev_label == "补充提取缺失条款"
                or (prev_total > 0 and prev_done >= prev_total and total > prev_total)
            )
            done_val = max(done, prev_done)
            total_val = max(total, done_val, prev_total)
            percent = min(90, max(int(previous.get("percent", 0) or 0), 25 + 65 * done_val // total_val))
            if done_val == 0 and prev_label == "重新处理":
                stage_label = "重新处理"
                message = f"重新处理（已完成 0/{total_val} 批）"
            elif is_supplement:
                stage_label = "补充提取缺失条款"
                message = f"补充提取缺失条款（已完成 {done_val}/{total_val} 批）"
            else:
                stage_label = "结构化提取中"
                message = f"结构化提取中（已完成 {done_val}/{total_val} 批）"
            elapsed_ms = elapsed_ms_since_start(current)
            payload = {**previous, "stage": "extracting", "stage_label": stage_label,
                       "percent": percent, "progress_pct": percent, "elapsed_ms": elapsed_ms,
                       "completed_batches": done_val, "total_batches": total_val,
                       "message": message}
            epoch = int(owner_epoch if owner_epoch is not None else (row["owner_epoch"] or 0))
            revision = int(current["revision"]) + 1
            now = iso()
            if renew_lease:
                next_lease = iso_add_seconds(300)
                changed = conn.execute(
                    "UPDATE workbench_tasks SET progress_json=?,revision=?,updated_at=?,"
                    "lease_until=CASE WHEN lease_until IS NOT NULL AND lease_until>? THEN lease_until ELSE ? END "
                    "WHERE project_id=? AND lot_id=? AND task_id=? AND state='running' AND owner_epoch=? "
                    "AND revision=? AND lease_until >= ?",
                    (json_dump(payload), revision, now, next_lease, next_lease, scope.project_id,
                     scope.lot_id, row["task_id"], epoch, int(current["revision"]), now),
                )
            else:
                changed = conn.execute(
                    "UPDATE workbench_tasks SET progress_json=?,revision=?,updated_at=? "
                    "WHERE project_id=? AND lot_id=? AND task_id=? AND state='running' AND owner_epoch=? "
                    "AND revision=? AND lease_until >= ?",
                    (json_dump(payload), revision, now, scope.project_id,
                     scope.lot_id, row["task_id"], epoch, int(current["revision"]), now),
                )
            if changed.rowcount != 1:
                raise ReviewEpochLost("workbench task lease epoch changed during batch progress")
            conn.execute(
                "INSERT INTO workbench_task_events(project_id,lot_id,task_id,event_id,revision,event_type,state,payload_json,occurred_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (scope.project_id, scope.lot_id, row["task_id"], f"{row['task_id']}-event-{revision}",
                 revision, "progress", "running", json_dump(payload), now),
            )

    @staticmethod
    def _claim_workbench(conn, scope: Scope, row, epoch: int,
                         *, claim_meta: dict[str, Any] | None = None) -> bool:
        from core.services.workbench.repository import (
            elapsed_ms_since_start, iso, iso_add_seconds, json_dump, json_load,
        )
        from core.storage.business import immediate_transaction_if_idle, read_workbench_task

        with immediate_transaction_if_idle(conn), _workbench_atomic(conn):
            locked_row = read_workbench_task(conn, scope, row["task_id"], lock=True)
            if locked_row is None:
                return False
            previous = json_load(locked_row["progress_json"], {}) or {}
            was_takeover = str(locked_row["state"] or "") == "running"
            high_water = max(15, int(previous.get("percent", 0) or 0))
            progress = {**previous, "stage": "parsing",
                        "stage_label": "重新处理" if was_takeover else "解析正文",
                        "percent": high_water, "progress_pct": high_water,
                        "elapsed_ms": elapsed_ms_since_start(locked_row),
                        "message": "正在重新处理" if was_takeover else "正在解析正文"}
            if was_takeover:
                progress["completed_batches"] = 0
                progress["total_batches"] = 0
            now = iso()
            next_lease = iso_add_seconds(300)
            revision = int(locked_row["revision"]) + 1
            changed = conn.execute(
                "UPDATE workbench_tasks SET state='running',revision=?,owner_epoch=?,lease_until=?,"
                "started_at=?,updated_at=?,progress_json=? "
                "WHERE project_id=? AND lot_id=? AND task_id=? AND revision=? "
                "AND (state='queued' OR (state='running' AND lease_until < ?))",
                (revision, epoch, next_lease, now, now, json_dump(progress),
                 scope.project_id, scope.lot_id, locked_row["task_id"], int(locked_row["revision"]), now),
            )
            if changed.rowcount != 1:
                return False
            conn.execute(
                "INSERT INTO workbench_task_events(project_id,lot_id,task_id,event_id,revision,event_type,"
                "state,payload_json,occurred_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (scope.project_id, scope.lot_id, locked_row["task_id"], f"{locked_row['task_id']}-event-{revision}",
                 revision, "state", "running", json_dump(progress), now),
            )
            if claim_meta is not None:
                result_data = json_load(locked_row["result_json"], {}) or {}
                claim_meta["spent_calls"] = int(result_data.get("_tender_attempts") or 0)
                raw_cap = result_data.get("_tender_call_cap")
                claim_meta["persisted_call_cap"] = int(raw_cap) if raw_cap is not None else None
                claim_meta["was_takeover"] = was_takeover
                claim_meta["lease_until"] = next_lease
                claim_meta["now"] = now
            return True

    def process_next_workbench(self, *, owner_epoch: int | None = None) -> dict | None:
        """Claim and run one queued/expired workbench upload independently."""
        from core.models import ActorContext, Scope
        from core.services.workbench.repository import iso
        epoch = owner_epoch or int(time.time() * 1000)
        core = self.tasks.core
        if core is None:
            return None
        for paths, conn in self._workbench_scope_rows():
            try:
                row = conn.execute(
                    """SELECT t.*, i.command_json, i.blob_path, i.max_bytes, i.max_expanded_bytes,
                              i.sha256 AS input_sha256, i.size_bytes AS input_size_bytes,
                              COALESCE(i.actor_subject,t.actor_subject) AS input_actor
                       FROM workbench_tasks t LEFT JOIN workbench_task_inputs i
                         ON i.project_id=t.project_id AND i.lot_id=t.lot_id AND i.task_id=t.task_id
                       WHERE (i.task_id IS NOT NULL OR t.kind='bid_review'
                              OR (t.kind='tender_ingest' AND t.subject_type='checkpoint'))
                         AND (t.state='queued' OR (t.state='running' AND t.lease_until < ?))
                       ORDER BY t.created_at LIMIT 1""",
                    (iso(),),
                ).fetchone()
                if row is None:
                    continue
                scope = Scope(project_id=row["project_id"], lot_id=row["lot_id"])
                actor = ActorContext(operator=row["input_actor"], approver=None, actor_type="human",
                                     request_id="worker")
                if not core.access.allowed(actor, scope, "lot.mutate"):
                    self._finish_workbench(conn, paths, scope, row, "failed", {}, {
                        "code": "SCOPE_DENIED", "message": "当前身份无权执行此操作",
                        "what": "工作台任务未执行", "reason": "原提交账号的标包写权限已撤销（错误码：SCOPE_DENIED）",
                        "action": {"type": "request_access", "label": "申请访问权限"},
                    })
                    continue
                from core.services.workbench.repository import WorkbenchRepository, iso
                task_epoch = (
                    max(int(epoch), int(row["owner_epoch"] or 0) + 1)
                    if row["kind"] == "tender_ingest" else int(epoch)
                )
                claim_meta: dict[str, Any] = {}
                if not self._claim_workbench(conn, scope, row, task_epoch, claim_meta=claim_meta):
                    continue
                started_monotonic = time.monotonic()
                spent_calls = int(claim_meta.get("spent_calls") or 0)
                persisted_call_cap = claim_meta.get("persisted_call_cap")
                was_takeover = bool(claim_meta.get("was_takeover"))
                conn.execute("DELETE FROM workbench_zone_locks WHERE project_id=? AND lot_id=? AND task_id=?",
                             (scope.project_id, scope.lot_id, row["task_id"]))
                self._progress_workbench(
                    conn, scope, row["task_id"], "parsing",
                    "重新处理" if was_takeover and row["kind"] == "tender_ingest" else "解析正文",
                    25, owner_epoch=task_epoch,
                )
                command = __import__("json").loads(row["command_json"] or "{}")
                business_stage = ("extracting" if row["kind"] == "tender_ingest" else
                                  "classifying" if row["kind"] == "vendor_verify" else "checking")
                if row["kind"] != "tender_ingest":
                    self._progress_workbench(conn, scope, row["task_id"], business_stage,
                                             "提取并结构化内容" if business_stage != "checking" else "检查标书内容", 65,
                                             owner_epoch=task_epoch)
                from core.storage.business import (
                    begin_transaction, commit_scoped_worker_connection, commit_transaction,
                    is_lock_busy_error, open_worker_scope_connection, rollback_transaction,
                    set_short_lock_wait,
                )
                commit_scoped_worker_connection(conn)

                initial_deadline = None
                if row["kind"] == "tender_ingest":
                    from core.services.workbench.tender import _tender_limits
                    initial_deadline = started_monotonic + float(_tender_limits().max_deadline_seconds)

                heartbeat = self._lease_heartbeat(
                    scope, row["task_id"], task_epoch, tender=(row["kind"] == "tender_ingest"),
                    initial_lease_until=str(claim_meta.get("lease_until") or ""),
                    initial_now=str(claim_meta.get("now") or ""),
                    deadline_monotonic=initial_deadline,
                )

                def _run_short_locked(op, *, lock_timeout_ms: int = 2000, scope=scope, heartbeat=heartbeat):
                    from core.services.workbench.review_graph import ReviewEpochLost
                    backend = getattr(self.tasks.store, "backend", None)
                    while True:
                        if heartbeat.lost.is_set() or self._stop.is_set():
                            raise ReviewEpochLost("worker stopped or lease lost")
                        heartbeat._check_deadline_live()
                        rem_budget = heartbeat.retry_remaining_seconds()
                        if rem_budget <= 0:
                            heartbeat.lost.set()
                            raise ReviewEpochLost("tender task lease expired before db lock")
                        eff_lock_ms = min(lock_timeout_ms, max(0, int(rem_budget * 1000)))
                        _op_paths, op_conn = open_worker_scope_connection(self.tasks.projects_root, scope, backend)
                        try:
                            set_short_lock_wait(op_conn, eff_lock_ms)
                            begin_transaction(op_conn)
                            set_short_lock_wait(op_conn, eff_lock_ms)
                            res = op(op_conn)
                            commit_transaction(op_conn)
                            return res
                        except ReviewEpochLost:
                            rollback_transaction(op_conn)
                            heartbeat.lost.set()
                            raise
                        except Exception as exc:
                            rollback_transaction(op_conn)
                            if is_lock_busy_error(exc):
                                heartbeat._check_deadline_live()
                                rem = heartbeat.retry_remaining_seconds()
                                if rem > 0:
                                    time.sleep(min(0.1, rem * 0.5))
                                    continue
                                heartbeat.lost.set()
                                raise ReviewEpochLost("tender task lease expired while db busy") from exc
                            raise
                        finally:
                            op_conn.close()

                def report_batch(done, total, scope=scope, row=row, lease=heartbeat,
                                 task_epoch=task_epoch, runner=_run_short_locked):
                    renew = False
                    def _do(p_conn) -> None:
                        nonlocal renew
                        renew = lease.try_acquire_renew_slot()
                        try:
                            self._batch_progress(p_conn, scope, row, done, total,
                                                 owner_epoch=task_epoch, renew_lease=renew)
                        except BaseException:
                            if renew:
                                lease.reset_throttle()
                            raise
                    runner(_do)
                    if renew:
                        lease.mark_renewed()

                def reserve_attempt(cap: int, scope=scope, task_id=str(row["task_id"]),
                                    task_epoch=task_epoch, runner=_run_short_locked) -> None:
                    runner(
                        lambda a_conn: WorkbenchRepository.reserve_tender_attempt(
                            a_conn, scope, task_id, task_epoch, cap,
                        )
                    )

                def tighten_call_cap(cap: int, scope=scope, task_id=str(row["task_id"]),
                                     task_epoch=task_epoch, runner=_run_short_locked) -> int:
                    return int(runner(
                        lambda c_conn: WorkbenchRepository.record_tender_call_cap(
                            c_conn, scope, task_id, task_epoch, cap,
                        )
                    ))

                heartbeat.__enter__()
                receipt: dict[str, Any] = {}
                data: bytes = b""
                try:
                    resume_checkpoint_id = (
                        str(row["subject_id"] or "")
                        if row["kind"] == "tender_ingest" and row["subject_type"] == "checkpoint"
                        else ""
                    )
                    if row["kind"] == "bid_review":
                        receipt = self._run_review_v12(core, paths, scope, actor, row, owner_epoch=task_epoch)
                    elif resume_checkpoint_id:
                        import json as _json
                        resume_meta = _json.loads(row["result_json"] or "{}")
                        receipt = core.workbench.tender.resume_ingest(
                            scope, actor, checkpoint_id=resume_checkpoint_id,
                            bypass_cache=bool(resume_meta.get("bypass_cache", False)),
                            operation_key=f"{row['operation_key']}-worker",
                            task_id=str(row["task_id"]), owner_epoch=task_epoch,
                            assert_active=heartbeat.assert_active,
                            before_attempt=reserve_attempt,
                            before_publish=heartbeat.before_publish,
                            spent_calls=spent_calls,
                            progress_callback=report_batch,
                            persisted_call_cap=persisted_call_cap,
                            on_call_cap=tighten_call_cap,
                            on_deadline=heartbeat.bind_deadline,
                        )
                    else:
                        import hashlib
                        expected_sha = str(row["input_sha256"] or "")
                        expected_size = int(row["input_size_bytes"] or 0)
                        try:
                            current_hard = core.settings.hard_limits()
                            current_limit = int(current_hard.get("large_upload_bytes") or 0)
                        except Exception:
                            current_limit = 0
                        if row["kind"] == "review_ingest":
                            staged_path, stream_size, stream_sha = stat_and_hash_work_file(
                                paths, scope.lot_id, row["blob_path"], chunk_size=1024 * 1024)
                            if expected_sha and (expected_size != stream_size or stream_sha != expected_sha):
                                raise InvalidInputError(
                                    "任务输入文件长度或摘要与接收快照不一致",
                                    code="UPLOAD_STORAGE_INTEGRITY_FAILED")
                            if (stream_size > int(row["max_bytes"] or 0)
                                    or (current_limit > 0 and stream_size > current_limit)):
                                raise InvalidInputError("任务输入文件超过接收快照或当前硬限",
                                                        code="PAYLOAD_TOO_LARGE")
                            receipt = core.workbench.upload_check_path(
                                scope, actor, filename=command["filename"], file_path=staged_path,
                                size_bytes=stream_size, sha256=stream_sha, role=command["role"],
                                operation_key=f"{command['operation_key']}-worker",
                                limits=_input_limits(row),
                            )
                            data = b""
                        else:
                            loaded_data = read_work_bytes(paths, scope.lot_id, row["blob_path"])
                            if loaded_data is None:
                                raise InvalidInputError("任务输入文件缺失或已被清理",
                                                        code="TASK_INPUT_MISSING", field="file")
                            data = loaded_data
                            if expected_sha and (expected_size != len(data)
                                                 or hashlib.sha256(data).hexdigest() != expected_sha):
                                raise InvalidInputError("任务输入文件长度或摘要与接收快照不一致",
                                                        code="UPLOAD_STORAGE_INTEGRITY_FAILED")
                            if (len(data) > int(row["max_bytes"] or 0)
                                    or (current_limit > 0 and len(data) > current_limit)):
                                raise InvalidInputError("任务输入文件超过接收快照或当前硬限",
                                                        code="PAYLOAD_TOO_LARGE")
                    if row["kind"] == "bid_review" or resume_checkpoint_id:
                        pass
                    elif row["kind"] == "tender_ingest":
                        companion = None
                        if command.get("companion_blob"):
                            import hashlib as _hashlib
                            part = conn.execute(
                                "SELECT size_bytes,sha256 FROM workbench_task_input_parts "
                                "WHERE project_id=? AND lot_id=? AND task_id=? AND part_role='companion_docx'",
                                (scope.project_id, scope.lot_id, row["task_id"]),
                            ).fetchone()
                            companion_data = read_work_bytes(paths, scope.lot_id, command["companion_blob"])
                            if companion_data is None:
                                raise InvalidInputError("补充招标文件暂存缺失",
                                                        code="TASK_INPUT_MISSING", field="companion_docx")
                            if part is None:
                                raise InvalidInputError("补充招标文件接收快照缺失",
                                                        code="INPUT_INTEGRITY_FAILED", field="companion_docx")
                            if (int(part["size_bytes"] or 0) != len(companion_data)
                                    or str(part["sha256"] or "") != _hashlib.sha256(companion_data).hexdigest()):
                                raise InvalidInputError("补充招标文件长度或摘要与接收快照不一致",
                                                        code="UPLOAD_STORAGE_INTEGRITY_FAILED")
                            try:
                                companion_hard = int(core.settings.hard_limits().get("large_upload_bytes") or 0)
                            except Exception:
                                companion_hard = 0
                            if companion_hard > 0 and len(companion_data) > companion_hard:
                                raise InvalidInputError("补充招标文件超过当前硬限", code="PAYLOAD_TOO_LARGE")
                            companion = (command.get("companion_filename") or "companion.docx",
                                         companion_data)
                        receipt = core.workbench.ingest_tender(
                            scope, actor, filename=command["filename"], data=data, kind=command["kind"],
                            expected_baseline_revision=int(command["expected_baseline_revision"]),
                            operation_key=f"{command['operation_key']}-worker",
                            task_id=str(row["task_id"]), owner_epoch=task_epoch,
                            allow_rule_fallback=bool(command.get("allow_rule_fallback", False)),
                            companion=companion,
                            limits=_input_limits(row),
                            bypass_cache=bool(command.get("bypass_cache", False)),
                            started_monotonic=started_monotonic,
                            deadline_monotonic=None,
                            assert_active=heartbeat.assert_active,
                            before_attempt=reserve_attempt,
                            before_publish=heartbeat.before_publish,
                            spent_calls=spent_calls,
                            progress_callback=report_batch,
                            persisted_call_cap=persisted_call_cap,
                            on_call_cap=tighten_call_cap,
                            on_deadline=heartbeat.bind_deadline,
                        )
                    elif row["kind"] == "review_ingest":
                        if not receipt:
                            receipt = core.workbench.upload_check(
                                scope, actor, filename=command["filename"], data=data, role=command["role"],
                                operation_key=f"{command['operation_key']}-worker",
                                limits=_input_limits(row),
                            )
                    elif row["kind"] == "vendor_verify":
                        import base64
                        import json as _json
                        manifest = _json.loads(data.decode("utf-8"))
                        files = [(item["name"], base64.b64decode(item["data"])) for item in manifest["files"]]
                        receipt = core.workbench.vendor_batch(
                            scope, actor, command["vendor_id"], files=files,
                            replaces_file_id=command.get("replaces_file_id"),
                            expected_intake_revision=int(command["expected_intake_revision"]),
                            operation_key=f"{command['operation_key']}-worker",
                            allow_rule_fallback=bool(command.get("allow_rule_fallback", False)),
                            limits=_input_limits(row),
                        )
                    else:
                        raise ValueError("不支持的工作台任务")
                    if row["kind"] == "bid_review":
                        result = receipt
                    else:
                        result = core.workbench.get_task(scope, actor, receipt["task_id"]).get("result") or {}
                    current_state = conn.execute(
                        "SELECT state,owner_epoch FROM workbench_tasks WHERE project_id=? AND lot_id=? AND task_id=?",
                        (scope.project_id, scope.lot_id, row["task_id"]),
                    ).fetchone()
                    if (current_state is not None and current_state["state"] == "running"
                            and not self._progress_workbench(conn, scope, row["task_id"], "publishing",
                                                             "发布业务结果", 90, owner_epoch=task_epoch)):
                        from core.services.workbench.review_graph import ReviewEpochLost
                        raise ReviewEpochLost("workbench task lease lost before completion")
                    self._finish_workbench(conn, paths, scope, row, "completed", result, None,
                                            extra_task_ids=[receipt.get("task_id")],
                                            owner_epoch=task_epoch,
                                            backend=getattr(self.tasks.store, "backend", None),
                                            projects_root=self.tasks.projects_root)
                except Exception as exc:
                    from core.services.workbench.review_graph import ReviewEpochLost
                    if isinstance(exc, ReviewEpochLost):
                        logger.warning("workbench task lease epoch changed; old worker stopped")
                        continue
                    raw_req_id = getattr(exc, "request_id", None)
                    req_id = raw_req_id if (isinstance(raw_req_id, str) and _VALID_TENDER_REQ_ID.fullmatch(raw_req_id)) else f"ERR-{uuid4().hex}"
                    public = project_error(exc, request_id=req_id)
                    if public["code"] in TENDER_ERROR_CODES:
                        log_tender_warning(logger, public)
                    else:
                        logger.warning("workbench task failed (%s/%s, code=%s)", scope.project_id,
                                       row["task_id"], public["code"])
                    if row["kind"] == "bid_review":
                        try:
                            lease_row = conn.execute(
                                "SELECT owner_epoch,lease_until FROM workbench_tasks "
                                "WHERE project_id=? AND lot_id=? AND task_id=?",
                                (scope.project_id, scope.lot_id, row["task_id"]),
                            ).fetchone()
                            now_failure = iso()
                            lease_value = str(lease_row["lease_until"] or "") if lease_row is not None else ""
                            if (lease_row is not None
                                    and int(lease_row["owner_epoch"] or 0) == int(task_epoch)
                                    and (not lease_value or lease_value >= now_failure)):
                                conn.execute(
                                    "UPDATE compliance_runs SET state='failed',updated_at=? "
                                    "WHERE project_id=? AND lot_id=? AND report_id=? AND revision="
                                    "(SELECT MAX(revision) FROM compliance_runs WHERE project_id=? AND lot_id=? AND report_id=?)",
                                    (now_failure, scope.project_id, scope.lot_id, row["subject_id"],
                                     scope.project_id, scope.lot_id, row["subject_id"]),
                                )
                        except Exception:
                            pass
                    from core.services.workbench.repository import valid_invocation_log_ids
                    raw_failed_logs = (getattr(exc, "details", None) or {}).get("invocation_log_ids")
                    if not raw_failed_logs:
                        raw_failed_logs = getattr(exc, "_invocation_log_ids", None)
                    failed_logs = valid_invocation_log_ids(raw_failed_logs)
                    failed_result = {"invocation_log_ids": failed_logs} if failed_logs else {}
                    self._finish_workbench(conn, paths, scope, row, "failed", failed_result, public,
                                             owner_epoch=task_epoch,
                                             backend=getattr(self.tasks.store, "backend", None),
                                             projects_root=self.tasks.projects_root)
                finally:
                    heartbeat.__exit__(None, None, None)
                continue
            except Exception as exc:
                logger.warning("workbench task skipped (stage=execute): %s", type(exc).__name__)
                continue
        return None

    def _lease_heartbeat(self, scope: Scope, task_id: str, epoch: int, *, tender: bool = False,
                         initial_lease_until: str = "", initial_now: str = "",
                         deadline_monotonic: float | None = None):
        """Renew a long-running task lease every 30s on its own connection.

        The heartbeat never mutates revision or emits progress events; it only
        extends lease_until while the same owner epoch still holds the task.
        """
        from core.errors import TenderDeadlineExceededError
        from core.services.workbench.repository import WorkbenchRepository, iso, iso_add_seconds
        from core.services.workbench.review_graph import ReviewEpochLost
        from core.storage.business import (
            begin_transaction, commit_transaction, is_lock_busy_error,
            open_worker_scope_connection, rollback_transaction, set_short_lock_wait,
        )

        worker = self
        init_mono = time.monotonic()
        init_rem = (
            _lease_remaining_seconds(initial_lease_until, initial_now)
            if (initial_lease_until and initial_now) else None
        )

        class _LeaseController:
            def __init__(self) -> None:
                self.stop = threading.Event()
                self.lost = threading.Event()
                self._lock = threading.Lock()
                now_mono = init_mono
                self._last_renew = now_mono
                self._prev_renew = now_mono
                self._db_lease_until_mono = now_mono + (init_rem if init_rem is not None else 300.0)
                self._deadline_mono = deadline_monotonic
                self._thread: threading.Thread | None = None

            def bind_deadline(self, deadline: float) -> None:
                with self._lock:
                    self._deadline_mono = (
                        deadline if self._deadline_mono is None else min(self._deadline_mono, deadline)
                    )

            def retry_remaining_seconds(self) -> float:
                now_mono = time.monotonic()
                with self._lock:
                    limit = self._db_lease_until_mono
                    if self._deadline_mono is not None:
                        limit = min(limit, self._deadline_mono)
                return max(0.0, limit - now_mono)

            def _check_deadline_live(self) -> None:
                with self._lock:
                    dl = self._deadline_mono
                if dl is not None and time.monotonic() >= dl:
                    raise TenderDeadlineExceededError(
                        "拆标处理总时长超出截止时间，请重试或缩小文件范围",
                        details={"reason": "deadline_exceeded"},
                    )

            def try_acquire_renew_slot(self) -> bool:
                now_mono = time.monotonic()
                with self._lock:
                    if now_mono - self._last_renew < 30.0:
                        return False
                    self._prev_renew = self._last_renew
                    self._last_renew = now_mono
                    return True

            def reset_throttle(self) -> None:
                with self._lock:
                    self._last_renew = min(self._last_renew, self._prev_renew)

            def mark_renewed(self, now_mono: float | None = None, *, lease_until: str = "",
                             now_str: str = "") -> None:
                value = time.monotonic() if now_mono is None else now_mono
                rem = _lease_remaining_seconds(lease_until, now_str) if (lease_until and now_str) else None
                with self._lock:
                    self._last_renew = value
                    self._prev_renew = value
                    if rem is not None:
                        self._db_lease_until_mono = max(self._db_lease_until_mono, value + rem)

            def _record_db_lease(self, lease_until: str, now_str: str) -> None:
                rem = _lease_remaining_seconds(lease_until, now_str)
                if rem is not None:
                    now_mono = time.monotonic()
                    with self._lock:
                        self._db_lease_until_mono = now_mono + rem

            def try_renew(self, *, force: bool = False) -> bool:
                if self.lost.is_set():
                    if force:
                        raise ReviewEpochLost("tender task lease already lost")
                    return False
                if not force:
                    if self.stop.is_set():
                        return False
                    if not self.try_acquire_renew_slot():
                        return False
                conn = None
                try:
                    backend = getattr(worker.tasks.store, "backend", None)
                    _paths, conn = open_worker_scope_connection(worker.tasks.projects_root, scope, backend)
                    lock_ms = 2000
                    with self._lock:
                        dl = self._deadline_mono
                    if dl is not None:
                        rem_dl = dl - time.monotonic()
                        if rem_dl <= 0:
                            raise TenderDeadlineExceededError(
                                "拆标处理总时长超出截止时间，请重试或缩小文件范围",
                                details={"reason": "deadline_exceeded"},
                            )
                        lock_ms = min(2000, max(0, int(rem_dl * 1000)))
                    set_short_lock_wait(conn, lock_ms)
                    begin_transaction(conn)
                    set_short_lock_wait(conn, lock_ms)
                    if tender:
                        next_lease = WorkbenchRepository.renew_tender_lease(conn, scope, task_id, epoch, iso())
                    else:
                        now = iso()
                        target_lease = iso_add_seconds(300)
                        updated = conn.execute(
                            "UPDATE workbench_tasks SET "
                            "lease_until=CASE WHEN lease_until IS NOT NULL AND lease_until>? THEN lease_until ELSE ? END,"
                            "updated_at=? WHERE project_id=? AND lot_id=? AND task_id=? "
                            "AND state='running' AND owner_epoch=? AND (lease_until IS NULL OR lease_until>=?)",
                            (target_lease, target_lease, now, scope.project_id, scope.lot_id,
                             task_id, int(epoch), now),
                        )
                        if updated.rowcount != 1:
                            raise ReviewEpochLost("workbench task lease lost during heartbeat")
                        next_lease = target_lease
                    commit_transaction(conn)
                    self.mark_renewed(lease_until=next_lease, now_str=iso())
                    return True
                except TenderDeadlineExceededError:
                    if conn is not None:
                        rollback_transaction(conn)
                    if not force:
                        self.reset_throttle()
                        return False
                    raise
                except ReviewEpochLost:
                    if conn is not None:
                        rollback_transaction(conn)
                    self.lost.set()
                    if force:
                        raise
                    return False
                except Exception as exc:
                    if conn is not None:
                        rollback_transaction(conn)
                    if not force:
                        self.reset_throttle()
                    if is_lock_busy_error(exc):
                        if force:
                            raise
                        return False
                    if force:
                        raise
                    return False
                finally:
                    if conn is not None:
                        conn.close()

            def assert_active(self) -> None:
                if self.lost.is_set() or worker._stop.is_set():
                    raise ReviewEpochLost("worker stopped or tender task lease lost")
                self._check_deadline_live()
                backend = getattr(worker.tasks.store, "backend", None)
                while True:
                    if self.lost.is_set() or worker._stop.is_set():
                        raise ReviewEpochLost("worker stopped or tender task lease lost")
                    self._check_deadline_live()
                    conn = None
                    try:
                        _paths, conn = open_worker_scope_connection(worker.tasks.projects_root, scope, backend)
                        with self._lock:
                            dl = self._deadline_mono
                        if dl is not None:
                            rem_dl = dl - time.monotonic()
                            if rem_dl <= 0:
                                raise TenderDeadlineExceededError(
                                    "拆标处理总时长超出截止时间，请重试或缩小文件范围",
                                    details={"reason": "deadline_exceeded"},
                                )
                            lock_ms = min(2000, max(0, int(rem_dl * 1000)))
                        else:
                            lock_ms = 2000
                        set_short_lock_wait(conn, lock_ms)
                        row = conn.execute(
                            "SELECT project_id,lot_id,kind,state,owner_epoch,lease_until FROM workbench_tasks "
                            "WHERE project_id=? AND lot_id=? AND task_id=?",
                            (scope.project_id, scope.lot_id, task_id),
                        ).fetchone()
                        now = iso()
                        if (row is None
                                or str(row["project_id"]) != scope.project_id
                                or str(row["lot_id"]) != scope.lot_id
                                or (tender and row["kind"] != "tender_ingest")
                                or row["state"] != "running"
                                or int(row["owner_epoch"] or 0) != int(epoch)
                                or not row["lease_until"] or str(row["lease_until"]) < now):
                            self.lost.set()
                            raise ReviewEpochLost("tender task epoch or lease lost")
                        self._record_db_lease(str(row["lease_until"]), now)
                        return
                    except ReviewEpochLost:
                        raise
                    except TenderDeadlineExceededError:
                        raise
                    except Exception as exc:
                        if not is_lock_busy_error(exc):
                            raise
                        self._check_deadline_live()
                        rem = self.retry_remaining_seconds()
                        if rem <= 0:
                            self.lost.set()
                            raise ReviewEpochLost("tender task lease expired while db busy") from exc
                        time.sleep(min(0.1, rem * 0.5))
                        self._check_deadline_live()
                    finally:
                        if conn is not None:
                            conn.close()

            def before_publish(self) -> None:
                self.stop.set()
                self._check_deadline_live()
                if (self._thread is not None and self._thread.is_alive()
                        and threading.current_thread() is not self._thread):
                    while self._thread.is_alive():
                        self._check_deadline_live()
                        with self._lock:
                            dl = self._deadline_mono
                        rem_join = dl - time.monotonic() if dl is not None else 0.5
                        if rem_join <= 0:
                            self._check_deadline_live()
                        wait_step = 0.5 if dl is None else min(0.5, rem_join)
                        self._thread.join(timeout=wait_step)
                if self.lost.is_set() or worker._stop.is_set():
                    raise ReviewEpochLost("tender task lease lost before publish")
                self._check_deadline_live()
                while True:
                    self._check_deadline_live()
                    try:
                        self.try_renew(force=True)
                        return
                    except ReviewEpochLost:
                        raise
                    except TenderDeadlineExceededError:
                        raise
                    except Exception as exc:
                        if not is_lock_busy_error(exc):
                            raise
                        self._check_deadline_live()
                        rem = self.retry_remaining_seconds()
                        if rem <= 0:
                            self.lost.set()
                            raise ReviewEpochLost("tender task lease expired during publish renewal") from exc
                        time.sleep(min(0.2, rem * 0.5))
                        self._check_deadline_live()

            def _beat(self) -> None:
                wait_seconds = 30.0
                while not self.stop.wait(wait_seconds):
                    if self.stop.is_set() or self.lost.is_set():
                        return
                    with self._lock:
                        until_next = self._last_renew + 30.0 - time.monotonic()
                    rem_beat = self.retry_remaining_seconds()
                    if rem_beat <= 0:
                        self.lost.set()
                        return
                    if until_next > 0.05:
                        wait_seconds = min(30.0, until_next, rem_beat)
                        continue
                    renewed = self.try_renew(force=False)
                    if self.lost.is_set() or self.stop.is_set():
                        return
                    if renewed:
                        wait_seconds = min(30.0, self.retry_remaining_seconds() or 30.0)
                    else:
                        remaining = self.retry_remaining_seconds()
                        if remaining <= 0:
                            self.lost.set()
                            return
                        wait_seconds = min(2.0, remaining)

            def __enter__(self):
                self._thread = threading.Thread(target=self._beat, name=f"gaw-lease-{task_id[-8:]}", daemon=True)
                self._thread.start()
                return self

            def __exit__(self, *_exc) -> None:
                self.stop.set()
                if self._thread is not None and self._thread.is_alive():
                    self._thread.join(timeout=2)

        return _LeaseController()

    def _run_review_v12(self, core, paths, scope, actor, row, *,
                        owner_epoch: int | None = None) -> dict:
        """Execute one already-claimed bid-review task on its private saver."""
        from core.services.workbench.review_graph import ReviewRuntime, open_review_saver, run_review_graph
        from core.services.workbench.repository import iso
        report_id = str(row["subject_id"] or "")
        with core.workbench.repo.transaction(scope, actor) as (_paths, conn, _repo):
            report = conn.execute(
                "SELECT * FROM compliance_runs WHERE project_id=? AND lot_id=? AND report_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, report_id),
            ).fetchone()
            if report is None:
                raise ValueError("体检报告不存在")
            state = __import__("json").loads(report["graph_state_json"] or "{}")
            lease_epoch = (int(owner_epoch) if owner_epoch is not None
                           else int(row["owner_epoch"] or 0))
            state["report_id"] = report_id
            state["report_revision"] = int(report["revision"])
            state["task_id"] = row["task_id"]
            quote_cache = state.pop("_quote_cache", {}) or {}
            # Graph state carries only lightweight source references.  Full
            # text is loaded from source_units by ReviewRuntime inside each
            # node and never enters the LangGraph checkpoint.
            state["target_files"] = [
                {key: value for key, value in item.items() if key not in {"text", "clues"}}
                for item in state.get("target_files") or [] if isinstance(item, dict)
            ]
            if not self._progress_workbench(conn, scope, row["task_id"], "extracting",
                                            "提取参照与标书证据", 35, owner_epoch=lease_epoch):
                from core.services.workbench.review_graph import ReviewEpochLost
                raise ReviewEpochLost("review task lease expired before graph entry")
            conn.execute(
                "UPDATE compliance_runs SET state='running',updated_at=? WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND revision=?",
                (iso(), scope.project_id, scope.lot_id, report_id, int(report["revision"])),
            )
        from core.observability.otel import new_trace
        new_trace(task_id=row["task_id"], report_id=report_id)
        runtime = ReviewRuntime(core.workbench, scope, actor, report_id, int(report["revision"]),
                                owner_epoch=lease_epoch, task_id=str(row["task_id"]),
                                quote_cache=quote_cache if isinstance(quote_cache, dict) else {})
        if not runtime.quote_cache:
            runtime.quote_cache.update(runtime.load_quote_cache())
        with open_review_saver(paths) as saver:
            resume = bool(state.get("resume_requested"))
            result = run_review_graph(runtime, state, resume=resume, checkpointer=saver)
        with core.workbench.repo.transaction(scope, actor) as (_paths2, conn2, _repo2):
            self._progress_workbench(conn2, scope, row["task_id"], "anchoring", "反查原件锚点", 75,
                                     owner_epoch=lease_epoch)
            progress_row = conn2.execute(
                "SELECT revision,progress_json,owner_epoch,lease_until FROM workbench_tasks "
                "WHERE project_id=? AND lot_id=? AND task_id=?",
                (scope.project_id, scope.lot_id, row["task_id"]),
            ).fetchone()
            if progress_row is not None:
                from core.services.workbench.repository import iso as _iso
                from core.services.workbench.repository import json_dump as _json_dump
                from core.services.workbench.repository import json_load as _json_load
                now_progress = _iso()
                lease_value = str(progress_row["lease_until"] or "")
                lease_ok = not lease_value or lease_value >= now_progress
                if int(progress_row["owner_epoch"] or 0) == int(lease_epoch) and lease_ok:
                    progress_value = _json_load(progress_row["progress_json"], {}) or {}
                    for key in ("completed_slices", "total_slices", "covered_slices", "covered_chars",
                                "total_chars", "visual_checked", "visual_total"):
                        if key in result:
                            progress_value[key] = result[key]
                    updated_progress = conn2.execute(
                        "UPDATE workbench_tasks SET revision=?,progress_json=?,updated_at=? "
                        "WHERE project_id=? AND lot_id=? AND task_id=? AND state='running' AND owner_epoch=? AND revision=? "
                        "AND (lease_until IS NULL OR lease_until >= ?)",
                        (int(progress_row["revision"]) + 1, _json_dump(progress_value), now_progress,
                         scope.project_id, scope.lot_id, row["task_id"], int(lease_epoch),
                         int(progress_row["revision"]), now_progress),
                    )
                    if updated_progress.rowcount != 1:
                        # A stale worker must not publish or leave a progress event.
                        raise __import__("core.services.workbench.review_graph", fromlist=["ReviewEpochLost"]).ReviewEpochLost(
                            "review task lease expired before publish")
                    event_revision = int(progress_row["revision"]) + 1
                    conn2.execute(
                        "INSERT INTO workbench_task_events(project_id,lot_id,task_id,event_id,revision,"
                        "event_type,state,payload_json,occurred_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (scope.project_id, scope.lot_id, row["task_id"],
                         f"{row['task_id']}-event-{event_revision}", event_revision,
                         "progress", "running", _json_dump(progress_value), now_progress),
                    )
                else:
                    raise __import__("core.services.workbench.review_graph", fromlist=["ReviewEpochLost"]).ReviewEpochLost(
                        "review task lease expired before publish")
            else:
                raise __import__("core.services.workbench.review_graph", fromlist=["ReviewEpochLost"]).ReviewEpochLost(
                    "review task lease expired before publish")
        if result.get("error_code"):
            from core.errors import UpstreamUnavailableError
            raise UpstreamUnavailableError("语义体检模型不可用，未生成伪造结论",
                                           code=str(result["error_code"]), retryable=True)
        payload = runtime.rehydrate_report(result.get("report") or {})
        payload["visual_checked"] = int(result.get("visual_checked") or 0)
        payload["visual_total"] = int(result.get("visual_total") or 0)
        core.workbench.review.publish_v12(scope, actor, report_id, int(report["revision"]), payload,
                                           owner_epoch=lease_epoch,
                                           task_id=str(row["task_id"]))
        return {"report_id": report_id, "revision": int(report["revision"])}

    @staticmethod
    def _progress_workbench(conn, scope, task_id: str, stage: str, label: str, pct: int,
                            *, owner_epoch: int | None = None) -> bool:
        from core.services.workbench.repository import (
            elapsed_ms_since_start, iso, iso_add_seconds, json_dump, json_load,
        )
        with _workbench_atomic(conn):
            current = conn.execute(
                "SELECT revision,progress_json,started_at,created_at FROM workbench_tasks "
                "WHERE project_id=? AND lot_id=? AND task_id=? AND state='running'",
                (scope.project_id, scope.lot_id, task_id),
            ).fetchone()
            if current is None:
                return False
            revision = int(current["revision"]) + 1
            previous = json_load(current["progress_json"], {}) or {}
            percent = max(pct, int(previous.get("percent", 0) or 0))
            payload = {**previous, "stage": stage, "stage_label": label, "percent": percent,
                       "progress_pct": percent, "elapsed_ms": elapsed_ms_since_start(current),
                       "message": label}
            now = iso()
            epoch_sql = " AND owner_epoch=? AND lease_until IS NOT NULL" if owner_epoch is not None else ""
            args = [revision, json_dump(payload), now, iso_add_seconds(300), scope.project_id,
                    scope.lot_id, task_id, int(current["revision"]), now]
            if owner_epoch is not None:
                args.append(int(owner_epoch))
            changed = conn.execute(
                "UPDATE workbench_tasks SET revision=?,progress_json=?,updated_at=?,lease_until=? "
                "WHERE project_id=? AND lot_id=? AND task_id=? AND state='running' AND revision=? "
                "AND (lease_until IS NULL OR lease_until >= ?)" + epoch_sql, tuple(args),
            )
            if changed.rowcount != 1:
                return False
            conn.execute(
                """INSERT INTO workbench_task_events(project_id,lot_id,task_id,event_id,revision,event_type,state,payload_json,occurred_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, task_id, f"{task_id}-event-{revision}",
                 revision, "progress", "running", json_dump(payload), now),
            )
            return True

    @staticmethod
    def _finish_workbench(conn, paths, scope, row, state: str, result: dict, error: dict | None,
                          *, extra_task_ids: list[str | None] | None = None,
                          owner_epoch: int | None = None,
                          backend=None, projects_root=None) -> None:
        from core.services.workbench.repository import (
            elapsed_ms_since_start, iso, json_dump, json_load, normalize_task_result,
        )
        from core.storage.business import (
            commit_if_active_transaction, open_worker_scope_connection, rollback_transaction,
        )

        result = normalize_task_result(result)
        row_map: dict[str, Any] = dict(row) if not isinstance(row, dict) else row
        task_id = str(row_map["task_id"])
        current = conn.execute(
            "SELECT state,revision,progress_json,owner_epoch,lease_until,result_json,started_at,created_at "
            "FROM workbench_tasks WHERE project_id=? AND lot_id=? AND task_id=?",
            (scope.project_id, scope.lot_id, task_id),
        ).fetchone()
        if current is None:
            return
        current_row: dict[str, Any] = dict(cast(Any, current) or {})
        revision = int(current_row["revision"]) + 1
        current_revision = int(current_row["revision"])
        previous_progress = json_load(current_row["progress_json"], {}) if current_row is not None else {}
        retained_percent = int((previous_progress or {}).get("percent", 0) or 0)
        payload = {"stage": "publishing",
                   "stage_label": "已完成" if state == "completed" else "处理失败",
                   "percent": 100 if state == "completed" else retained_percent,
                   "progress_pct": 100 if state == "completed" else retained_percent,
                   "elapsed_ms": elapsed_ms_since_start(current),
                   "message": "处理完成" if state == "completed" else "任务失败"}
        for key in ("completed_batches", "total_batches", "completed_slices", "total_slices", "covered_slices", "covered_chars",
                    "total_chars", "visual_checked", "visual_total"):
            if isinstance(previous_progress, dict) and key in previous_progress:
                payload[key] = previous_progress[key]
        if error:
            error.setdefault("user_title", error.get("message") or "任务处理失败")
            error.setdefault("user_reason", error.get("reason") or error.get("message") or "任务处理失败")
            action: dict[str, Any] = (
                cast(dict[str, Any], error.get("action"))
                if isinstance(error.get("action"), dict) else {})
            error.setdefault("user_next_step", action.get("label") or "请根据提示修复后重试")
        if owner_epoch is not None:
            expected_owner = int(owner_epoch)
        else:
            try:
                expected_owner = int(row_map["owner_epoch"])
            except (KeyError, TypeError, ValueError):
                expected_owner = int(current_row["owner_epoch"] or 0)
        lease_until = str(current_row["lease_until"] or "")
        if owner_epoch is not None and int(current_row["owner_epoch"] or 0) != expected_owner:
            return
        now = iso()
        already_published = (state == "completed" and owner_epoch is not None
                             and current_row["state"] == "completed"
                             and int(current_row["owner_epoch"] or 0) == expected_owner
                             and json_load(current_row["result_json"], {}) == result)
        task_ids = {task_id, *[item for item in (extra_task_ids or []) if item]}
        placeholders = ",".join("?" for _ in task_ids)
        command = {}
        try:
            import json as _json
            command = _json.loads(row_map.get("command_json") or "{}")
        except Exception:
            command = {}
        blobs: set[str] = set()
        if not already_published and ((owner_epoch is not None and not lease_until) or (lease_until and lease_until < now)):
            return
        with _workbench_atomic(conn):
            if not already_published:
                lease_sql = " AND lease_until IS NOT NULL" if owner_epoch is not None else ""
                updated = conn.execute(
                    """UPDATE workbench_tasks SET state=?,revision=?,result_json=?,error_json=?,progress_json=?,updated_at=?
                       WHERE project_id=? AND lot_id=? AND task_id=? AND owner_epoch=? AND revision=?
                         AND state IN ('queued','running') AND (lease_until IS NULL OR lease_until >= ?)""" + lease_sql,
                    (state, revision, json_dump(result) if result else None,
                     json_dump(error) if error else None, json_dump(payload), now,
                     scope.project_id, scope.lot_id, task_id, expected_owner,
                     current_revision, now),
                )
                if updated.rowcount != 1:
                    return
                conn.execute(
                    """INSERT INTO workbench_task_events(project_id,lot_id,task_id,event_id,revision,event_type,state,payload_json,occurred_at)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, task_id, f"{task_id}-event-{revision}",
                     revision, "state", state, json_dump({"result": result, "error": error} if error else {"result": result}), iso()),
                )
            conn.execute("DELETE FROM workbench_zone_locks WHERE project_id=? AND lot_id=? AND task_id=?",
                         (scope.project_id, scope.lot_id, task_id))
            parts = conn.execute(
                f"SELECT blob_path FROM workbench_task_input_parts WHERE project_id=? AND lot_id=? "
                f"AND task_id IN ({placeholders})",
                (scope.project_id, scope.lot_id, *task_ids),
            ).fetchall()
            if row_map.get("blob_path"):
                blobs.add(str(row_map["blob_path"]))
            blobs.update(str(part["blob_path"]) for part in parts if part["blob_path"])
            if command.get("companion_blob"):
                blobs.add(str(command["companion_blob"]))
            conn.execute(
                f"DELETE FROM workbench_task_input_parts WHERE project_id=? AND lot_id=? AND task_id IN ({placeholders})",
                (scope.project_id, scope.lot_id, *task_ids),
            )
            conn.execute("DELETE FROM workbench_task_inputs WHERE project_id=? AND lot_id=? AND task_id=?",
                         (scope.project_id, scope.lot_id, task_id))

        if paths is None or not blobs:
            return

        # Commit DB terminal state & input-row deletions BEFORE physical unlink.
        commit_confirmed = False
        commit_exc: BaseException | None = None
        try:
            commit_if_active_transaction(conn)
            commit_confirmed = True
        except BaseException as exc:
            commit_exc = exc
            rollback_transaction(conn)
            eff_root = projects_root or paths.root.parent
            eff_backend = backend if backend is not None else getattr(conn, "backend", None)
            try:
                _vpaths, vconn = open_worker_scope_connection(eff_root, scope, eff_backend)
                try:
                    vrow = vconn.execute(
                        "SELECT state,owner_epoch FROM workbench_tasks WHERE project_id=? AND lot_id=? AND task_id=?",
                        (scope.project_id, scope.lot_id, task_id),
                    ).fetchone()
                    if (vrow is not None and vrow["state"] == state
                            and int(vrow["owner_epoch"] or 0) == expected_owner):
                        commit_confirmed = True
                finally:
                    vconn.close()
            except Exception as v_exc:
                logger.warning("workbench terminal commit verification uncertain (%s)", task_id)
                raise exc from v_exc

        if not commit_confirmed:
            if commit_exc is not None:
                raise commit_exc
            return

        try:
            import os
            from core.storage.worldirs import open_work_lot_fds
            with open_work_lot_fds(paths, scope.lot_id) as (_work_fd, lot_fd):
                for blob in blobs:
                    if not blob:
                        continue
                    try:
                        os.unlink(blob, dir_fd=lot_fd)
                    except FileNotFoundError:
                        continue
                    except Exception:
                        logger.warning("workbench input blob cleanup failed (%s)", blob)
        except Exception:
            logger.warning("workbench input blob cleanup failed (%s)", row_map.get("blob_path"))

    def process_next(self, *, owner_epoch: int | None = None) -> TaskView | None:
        from core.services.heavy_slots import HeavySlotUnavailable, is_heavy_task

        epoch = owner_epoch or int(time.time() * 1000)
        try:
            self.replay_llm_outbox()
        except Exception:
            pass
        try:
            self.process_next_workbench(owner_epoch=epoch)
        except Exception:
            pass
        # Never hold the process-wide task lock across graph/model execution:
        # GET /tasks, /events and health must stay readable while a slow model runs.
        for scope in self._scopes():
            backend = getattr(self.tasks.store, "backend", None)
            # Isolate a single unreadable/denied scope.  A corrupt project or
            # revoked actor must never prevent healthy scopes in the same round
            # from being claimed (BUG-09).
            try:
                self.tasks.peek_next(scope)
            except Exception as exc:
                public = project_error(exc, request_id=f"ERR-{uuid4().hex}")
                logger.warning(
                    "TaskWorker scope skipped (scope=%s/%s, stage=discovery, code=%s, request_id=%s)",
                    scope.project_id, scope.lot_id, public["code"], public["request_id"],
                )
                continue
            try:
                lock_cm = advisory_lock_context(backend, scope)
                peek = self.tasks.peek_next(scope)
            except Exception as exc:
                public = project_error(exc, request_id=f"ERR-{uuid4().hex}")
                logger.warning(
                    "TaskWorker scope skipped (scope=%s/%s, stage=peek, code=%s, request_id=%s)",
                    scope.project_id, scope.lot_id, public["code"], public["request_id"],
                )
                continue
            heavy = bool(peek) and (
                is_heavy_task(str(peek.get("kind") or ""))
                or (
                    peek.get("kind") == "export"
                    and peek.get("export_profile_id") == "vendor_materials_checklist_docx"
                )
            )
            slot_ctx = None
            if heavy:
                slot_ctx = self._heavy_slot_context(backend).acquire(blocking=False)
                try:
                    slot_ctx.__enter__()
                except HeavySlotUnavailable:
                    slot_ctx = None
            try:
                with lock_cm:
                    if not self.tasks.is_executing(scope):
                        try:
                            self.tasks.recover_resume(
                                scope, older_than_seconds=15, owner_epoch=epoch
                            )
                        except InvalidStateError:
                            pass
                    task = (
                        self.tasks.claim_next_light(scope, epoch)
                        if slot_ctx is None else self.tasks.claim_next(scope, epoch)
                    )
                    recovered_resume = False
                    if task is None and not self.tasks.is_executing(scope):
                        # Only start/rerun tasks acquire workflow runs and checkpoints.
                        task = self.tasks.claim_next_resume(scope, epoch)
                        recovered_resume = task is not None
                    if task is None:
                        continue
                    assert_task_epoch(backend, scope, task.task_id, epoch)
                    actor = self.tasks._actor_for()
                    lease_context = execution_lease_context(backend, scope, task.task_id, epoch)

                    from core.workflow.graph import bind_progress_reporter, reset_progress_reporter

                    token = bind_progress_reporter(
                        self.tasks.progress_reporter(task.scope, task.task_id, epoch)
                    )
                    try:
                        with lease_context:
                            self.tasks.mark_executing(scope, True)
                            try:
                                if recovered_resume:
                                    self._execute(task, actor, epoch, recovered_resume=True)
                                else:
                                    self._execute(task, actor, epoch)
                            except Exception as exc:
                                if recovered_resume and isinstance(exc, InvalidStateError):
                                    try:
                                        self.tasks.recover_resume(scope, 0, owner_epoch=epoch)
                                    except InvalidStateError:
                                        pass
                                    return self.tasks.get_task(
                                        TaskQuery(scope=task.scope, task_id=task.task_id), actor
                                    )
                                public = project_error(exc)
                                self.tasks.update_task(
                                    task.scope,
                                    task.task_id,
                                    task.revision,
                                    "failed",
                                    owner_epoch=epoch,
                                    expected_epoch=epoch,
                                    finish_work_state="failed" if recovered_resume else None,
                                    finish_work_error=public["code"] if recovered_resume else None,
                                    error_code=public["code"],
                                    error_message=public["message"],
                                )
                            finally:
                                try:
                                    self.tasks.flush_progress(scope, task.task_id)
                                except Exception:
                                    pass
                                finally:
                                    self.tasks.mark_executing(scope, False)
                    finally:
                        reset_progress_reporter(token)
                    return self.tasks.get_task(
                        TaskQuery(scope=task.scope, task_id=task.task_id), actor
                    )
            except Exception as exc:
                if not isinstance(exc, sqlite3.OperationalError):
                    raise
                public = project_error(exc, request_id=f"ERR-{uuid4().hex}")
                logger.warning(
                    "TaskWorker scope skipped (scope=%s/%s, stage=claim, code=%s, request_id=%s)",
                    scope.project_id, scope.lot_id, public["code"], public["request_id"],
                )
            finally:
                if slot_ctx is not None:
                    slot_ctx.__exit__(None, None, None)
        return None

    def _ocr_task_creator(self, task: TaskView, epoch: int) -> str:
        return assert_ocr_lease(
            self.tasks.projects_root, getattr(self.tasks.store, "backend", None),
            task.scope, task.task_id, epoch,
        )

    def _execute(
        self, task: TaskView, actor: ActorContext, epoch: int, *, recovered_resume: bool = False,
    ) -> None:
        core = self.tasks.core
        if core is None:
            raise InvalidStateError("TaskWorker 未配置 CoreService")
        if recovered_resume:
            raise InvalidStateError("旧工作流续跑已下线", field="kind")
        if task.kind in {
            "phase2b_ingest", "media_render", "ocr_extract",
            "vendor_reconciliation", "external_technical_review", "whole_bid_assembly_qa",
        }:
            materials = getattr(core, "lot_materials", None)
            if materials is None:
                raise InvalidStateError("旧备料任务服务未配置", field="kind")
            if task.kind == "ocr_extract":
                materials.require_ocr_available()
                creator = self._ocr_task_creator(task, epoch)
                creator_actor = ActorContext(operator=creator, actor_type="worker")

                def assert_lease() -> None:
                    if self._ocr_task_creator(task, epoch) != creator:
                        raise InvalidStateError("OCR 任务的创建者已变化", code="OCR_TASK_LEASE_LOST")

                result = materials.execute_durable_task(task, creator_actor, assert_lease=assert_lease)
            else:
                result = materials.execute_durable_task(task, actor)
            result_id = result.pop("_result_id", None) if isinstance(result, dict) else None
            self.tasks.update_task(
                task.scope, task.task_id, task.revision, "completed",
                owner_epoch=epoch, expected_epoch=epoch,
                result_id=result_id,
            )
            return
        if task.kind == "export":
            source_run_id = task.source_run_id
            if not source_run_id:
                raise InvalidStateError("export 任务缺少 source_run_id", field="source_run_id")
            artifact = core.export_docx(
                task.scope,
                source_run_id,
                operation_key=f"task-{task.task_id}-export",
                actor=actor,
            )
            self.tasks.update_task(
                task.scope,
                task.task_id,
                task.revision,
                "completed",
                result_id=artifact.artifact_id,
                owner_epoch=epoch,
                expected_epoch=epoch,
                stage_num=None,
                checkpoint_id=None,
                checkpoint_revision=None,
                can_approve=0,
            )
            return
        raise InvalidStateError("未知任务类型", field="kind")

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="gaw-task-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.process_next()
            except Exception as exc:
                public = project_error(exc, request_id=f"ERR-{uuid4().hex}")
                logger.error("TaskWorker loop iteration failed (%s, %s)",
                             public["code"], public["request_id"])
            self._stop.wait(self.interval)


def process_next(tasks: TaskService) -> TaskView | None:
    return TaskWorker(tasks).process_next()
