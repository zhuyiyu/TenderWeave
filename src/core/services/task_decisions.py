"""Record human checkpoint decisions and resume their task under its lease."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from core.contracts.workflow import DecisionRequest, TaskDecisionReceipt, TaskQuery
from core.errors import IdempotencyConflictError, InvalidInputError, InvalidStateError
from core.models import ActorContext, DecideCheckpoint, ResumeWorkflow, Scope, WorkflowQuery
from core.security.error_projection import project_error
from core.services.common import load_repo, request_digest

if TYPE_CHECKING:
    from core.services.tasks import TaskService


def _decision_replay(
    tasks: TaskService, scope: Scope, req: DecisionRequest, actor: ActorContext, run_id: str,
) -> TaskDecisionReceipt | None:
    _, conn, _ = load_repo(tasks.projects_root, scope, actor)
    try:
        row = conn.execute(
            """SELECT request_digest, details_json FROM audit_logs
               WHERE project_id=? AND lot_id=? AND event_type='checkpoint_decided'
               AND operation_key=? AND operator=?""",
            (scope.project_id, scope.lot_id, req.operation_key, actor.operator),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    digest = request_digest(DecideCheckpoint(
        scope=scope,
        run_id=run_id,
        checkpoint_id=req.checkpoint_id,
        expected_revision=req.expected_revision,
        operation_key=req.operation_key,
        action=req.action,
        reason=req.reason,
        return_stage=req.return_stage,
    ).model_dump(mode="json"))
    if row["request_digest"] != digest:
        raise IdempotencyConflictError("同一 operation_key 提交了不同人工决定")
    details = json.loads(row["details_json"])
    return TaskDecisionReceipt(
        scope=scope,
        task_id="",
        decision_id=details["decision_id"],
        checkpoint_id=details["checkpoint_id"],
        decision_state="recorded",
        task_revision=0,
    )


def decide_task(
    tasks: TaskService, scope: Scope, task_id: str, req: DecisionRequest, actor: ActorContext
) -> TaskDecisionReceipt:
    reservation = (scope.project_id, scope.lot_id, task_id)
    epoch = int(time.time() * 1000)
    with tasks._lock:
        if reservation in tasks._deciding:
            raise InvalidStateError(
                "该任务的人工决定正在处理中，请勿重复提交", field="task_id"
            )
        tasks._deciding.add(reservation)
        try:
            actor.approver_id()
            if tasks.core is not None:
                tasks.core.access.authorize(actor, scope, "workflow.review")
            task = tasks.get_task(TaskQuery(scope=scope, task_id=task_id), actor)
            replay = _decision_replay(tasks, scope, req, actor, task.run_id or "")
            if replay is not None and (
                task.state != "waiting_review"
                or task.approval is None
                or task.approval.checkpoint_id != req.checkpoint_id
            ):
                return replay.model_copy(update={
                    "task_id": task_id,
                    "task_revision": task.revision,
                })
            if task.state != "waiting_review" or task.approval is None:
                raise InvalidStateError("任务当前没有待人工检查点", field="task_id")
            if req.action == "return" and len(req.reason.strip()) < 2:
                raise InvalidInputError("退回必须填写明确原因", field="reason")
            if task.approval.checkpoint_id != req.checkpoint_id:
                raise InvalidStateError(
                    "checkpoint_id 与任务待审引用不一致", field="checkpoint_id"
                )
            if task.approval.revision != req.expected_revision:
                raise InvalidStateError("审批 revision 不匹配", field="expected_revision")
            if tasks.core is None:
                raise InvalidStateError(
                    "TaskService 未配置 CoreService，无法驱动业务决定", field="task_id"
                )
            if replay is None:
                receipt = tasks.core.decide_checkpoint(
                    DecideCheckpoint(
                        scope=scope,
                        run_id=task.run_id or "",
                        checkpoint_id=req.checkpoint_id,
                        expected_revision=req.expected_revision,
                        operation_key=req.operation_key,
                        action=req.action,
                        reason=req.reason,
                        return_stage=req.return_stage,
                    ),
                    actor,
                )
            else:
                receipt = replay
            prepared = tasks.prepare_resume(scope, task_id, task.revision, epoch)
            tasks._event_cache[(scope.project_id, scope.lot_id, task_id)] = list(
                tasks.store.events(scope, task_id)
            )
        except BaseException:
            tasks._deciding.discard(reservation)
            raise

    from core.storage.task_fences import advisory_lock_context, execution_lease_context
    from core.workflow.graph import bind_progress_reporter, reset_progress_reporter

    backend = getattr(tasks.store, "backend", None)
    token = None
    try:
        tasks.mark_executing(scope, True)
        tasks._cache_task(prepared)
        token = bind_progress_reporter(
            tasks.progress_reporter(scope, task_id, epoch)
        )
        lock_context = advisory_lock_context(backend, scope)
        lease_context = execution_lease_context(backend, scope, task_id, epoch)
        with lock_context, lease_context:
            try:
                tasks.core.resume_workflow(
                    ResumeWorkflow(
                        scope=scope,
                        run_id=task.run_id or "",
                        operation_key=f"{req.operation_key}-resume",
                    ),
                    actor,
                )
                tasks.flush_progress(scope, task_id)
                view = tasks.core.get_workflow(
                    WorkflowQuery(scope=scope, run_id=task.run_id), actor
                )
                state = "waiting_review" if view.pending else view.status
                approval_fields: dict[str, Any] = {
                    "checkpoint_id": None,
                    "checkpoint_revision": None,
                    "stage_num": getattr(view, "current_stage", None),
                    "can_approve": 0,
                }
                if view.pending:
                    approval_fields = {
                        "checkpoint_id": view.pending.checkpoint_id,
                        "checkpoint_revision": view.pending.revision,
                        "stage_num": view.pending.stage,
                        "can_approve": 1 if view.pending.can_approve else 0,
                    }
                tasks.update_task(
                    scope, task_id, prepared.revision, state,
                    run_id=task.run_id, owner_epoch=epoch,
                    expected_epoch=epoch,
                    finish_work_state="done",
                    **approval_fields,
                )
            except BaseException as exc:
                public = project_error(exc, request_id=actor.request_id)
                tasks.update_task(
                    scope, task_id, prepared.revision, "failed",
                    owner_epoch=epoch, expected_epoch=epoch,
                    finish_work_state="failed",
                    finish_work_error=public["code"],
                    error_code=public["code"],
                    error_message=public["message"],
                )
                raise
            finally:
                try:
                    tasks.flush_progress(scope, task_id)
                except Exception:
                    pass
    finally:
        if token is not None:
            reset_progress_reporter(token)
        tasks.mark_executing(scope, False)
        with tasks._lock:
            tasks._deciding.discard(reservation)

    return TaskDecisionReceipt(
        scope=scope,
        task_id=task_id,
        decision_id=receipt.decision_id,
        checkpoint_id=req.checkpoint_id,
        decision_state="recorded",
        task_revision=task.revision + 1,
    )
