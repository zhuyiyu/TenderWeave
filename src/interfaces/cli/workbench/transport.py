"""Shared workbench CLI runtime, task polling and export byte helpers."""
from __future__ import annotations

import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from interfaces.cli.client import (
    EXIT_INPUT, EXIT_UPSTREAM, CliError, atomic_write, emit, note_progress, runtime,
)

_TERMINAL_STATES = {"completed", "completed_with_warnings", "failed", "cancelled"}


_LEGACY_OWNER = "interfaces.cli.commands_workbench"


def _legacy_override(name: str) -> Callable[..., Any] | None:
    """Honor monkeypatches applied on the historical ``commands_workbench`` module."""
    owner = sys.modules.get(_LEGACY_OWNER)
    if owner is None:
        return None
    override = vars(owner).get(name)
    if override is None or override is globals().get(name) or not callable(override):
        return None
    return override


def _rt():
    override = _legacy_override("_rt")
    if override is not None:
        return override()
    return runtime()


def _emit_payload(payload: Any, *, read_only: bool = False) -> None:
    override = _legacy_override("_emit_payload")
    if override is not None:
        if read_only:
            override(payload, read_only=True)
        else:
            override(payload)
        return
    emit(payload, read_only=read_only)


def _dry_run() -> bool:
    from interfaces.cli.envelope import dry_run_enabled
    return dry_run_enabled()


def _wb_path(scope, suffix: str) -> str:
    return f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/workbench{suffix}"


def _read_file(path: Path) -> tuple[str, bytes]:
    if not path.is_file():
        raise CliError("文件不存在", code="INVALID_INPUT", exit_code=EXIT_INPUT,
                       details={"field": "file", "path": str(path)})
    return path.name, path.read_bytes()


def _out() -> Path:
    rt = _rt()
    if rt.out is None:
        raise CliError("导出命令需要 --out <本地路径>", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    return rt.out


def _resolve_task_payload(
    scope,
    payload: Any,
    *,
    service=None,
    wait: bool = False,
    default_timeout: int = 600,
    promote_keys: Sequence[str] = (),
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return payload if isinstance(payload, dict) else {}
    task_id = str(payload.get("task_id") or "")
    if not task_id:
        return dict(payload)
    rt = _rt()
    state = str(payload.get("state") or "")
    if state in {"failed", "cancelled"}:
        error = payload.get("error") if isinstance(payload.get("error"), Mapping) else {}
        raise CliError(str(error.get("message") or "任务失败"),
                       code=str(error.get("code") or "TASK_FAILED"), exit_code=EXIT_UPSTREAM,
                       details={"task_id": task_id})
    task = dict(payload)
    if wait and state not in _TERMINAL_STATES:
        task = (rt.wait_task(scope, task_id, default_timeout=default_timeout)
                if rt.server else
                _wait_local_task(service, scope, task_id, default_timeout=default_timeout))
    elif state in _TERMINAL_STATES and task.get("result") is None:
        task = (rt.request("GET", _wb_path(scope, f"/tasks/{task_id}"))
                if rt.server else _local_task_view(service, scope, task_id))
    merged = {**payload, **task}
    result = merged.get("result") if isinstance(merged.get("result"), Mapping) else {}
    for key in promote_keys:
        if merged.get(key) in (None, "", {}):
            value = result.get(key)
            if value not in (None, "", {}):
                merged[key] = value
    cleaning = result.get("cleaning") if isinstance(result.get("cleaning"), Mapping) else {}
    telemetry = (cleaning.get("tender_telemetry")
                 if isinstance(cleaning.get("tender_telemetry"), Mapping) else {})
    for key in ("batches", "completed_batches", "total_batches", "cumulative_calls"):
        if merged.get(key) in (None, 0, "") and telemetry.get(key) not in (None, "", 0):
            merged[key] = telemetry[key]
    if str(merged.get("state") or "") in {"failed", "cancelled"}:
        error = merged.get("error") if isinstance(merged.get("error"), Mapping) else {}
        raise CliError(str(error.get("message") or "任务失败"),
                       code=str(error.get("code") or "TASK_FAILED"), exit_code=EXIT_UPSTREAM,
                       details={"task_id": task_id})
    return merged


def _artifact_id(payload: dict[str, Any]) -> str:
    result = payload.get("result")
    result = result if isinstance(result, dict) else {}
    return str(payload.get("artifact_id") or result.get("artifact_id") or "")


def _local_task_view(service, scope, task_id: str) -> dict[str, Any]:
    return service.workbench.get_task(scope, _rt().actor(), task_id)


def _wait_local_task(service, scope, task_id: str, *, default_timeout: int) -> dict[str, Any]:
    """Drive the embedded TaskWorker until this local task reaches a terminal state."""
    rt = _rt()
    timeout = rt.timeout if rt.timeout > 0 else default_timeout
    deadline = None if timeout <= 0 else time.monotonic() + timeout
    last_state = ""
    while True:
        task = _local_task_view(service, scope, task_id)
        state = str(task.get("state") or "")
        if state != last_state:
            note_progress(f"任务 {task_id} 状态：{state}")
            last_state = state
        progress = task.get("progress")
        if isinstance(progress, dict):
            message = progress.get("message") or progress.get("stage_label")
            if message:
                note_progress(f"[{task_id}] {message}")
        if state in _TERMINAL_STATES:
            return task
        if deadline is not None and time.monotonic() >= deadline:
            raise CliError(
                f"等待任务超时（{timeout}s）", code="TIMEOUT", exit_code=EXIT_UPSTREAM,
                retryable=True, details={"task_id": task_id, "state": state},
            )
        processed = service.tasks.process_next()
        if processed is None:
            time.sleep(0.25)


def _local_export_bytes(service, scope, payload: dict[str, Any]) -> tuple[bytes, str | None]:
    task = payload
    artifact_id = _artifact_id(payload)
    task_id = str(payload.get("task_id") or "")
    if not artifact_id and task_id:
        task = _local_task_view(service, scope, task_id)
        artifact_id = _artifact_id(task)
    if not artifact_id:
        raise CliError("导出任务未返回 artifact_id", code="EXPORT_INVALID", exit_code=EXIT_INPUT)
    data = service.read_artifact(scope, artifact_id, _rt().actor())
    return data, artifact_id


def _server_export_bytes(scope, payload: dict[str, Any]) -> tuple[bytes, str | None]:
    rt = _rt()
    task = payload
    if payload.get("task_id") and not payload.get("artifact_id"):
        task = rt.wait_task(scope, str(payload["task_id"]), default_timeout=180)
    result = task.get("result")
    if not isinstance(result, dict):
        result = {}
    artifact_id = str(task.get("artifact_id") or result.get("artifact_id") or "")
    if not artifact_id:
        # Some export routes return a receipt; retry once after a short pause.
        time.sleep(1.0)
        if payload.get("task_id"):
            task = rt.request(
                "GET",
                f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/workbench/tasks/{payload['task_id']}",
            )
            result = task.get("result") if isinstance(task.get("result"), dict) else {}
            artifact_id = str(task.get("artifact_id") or result.get("artifact_id") or "")
    if not artifact_id:
        raise CliError("导出任务未返回 artifact_id", code="EXPORT_INVALID", exit_code=EXIT_INPUT)
    data = rt.request(
        "GET",
        f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/artifacts/{artifact_id}",
        expect_json=False,
    )
    return bytes(data), artifact_id


def _write_export(data: bytes, artifact_id: str | None, *, overwrite: bool = False) -> dict[str, Any]:
    from core.services.workbench.export_versioning import resolve_versioned_export_path
    target = _out()
    actual = resolve_versioned_export_path(target, overwrite=overwrite)
    result = atomic_write(actual, data)
    match = re.search(r"_v(\d+)$", actual.stem)
    result.update({"ok": True, "artifact_id": artifact_id, "actual_out_path": str(actual),
                   "version_no": int(match.group(1)) if match else 1,
                   "overwritten": bool(overwrite)})
    return result
