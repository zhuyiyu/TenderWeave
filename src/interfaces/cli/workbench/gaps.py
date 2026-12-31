"""Workbench gaps CLI commands: list, sync, export, answer and apply."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer

from core.contracts.workbench_gaps import (
    GapApplyBody, GapBatchAnswerBody, GapDecisionBody, GapSyncBody,
)
from interfaces.cli.client import CliError, EXIT_INPUT, atomic_write, guard_command
from interfaces.cli.workbench.apps import gaps_app
from interfaces.cli.workbench.transport import (
    _dry_run, _emit_payload, _rt, _wb_path,
)

def _gaps_list_payload(scope, rt, *, status: str | None = None,
                       category: str | None = None, module_id: str | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if status:
        params["status"] = status
    if category:
        params["category"] = category
    if module_id:
        params["module_id"] = module_id
    if rt.server:
        return rt.request("GET", _wb_path(scope, "/gaps"), params=params)
    return rt.local().workbench.list_gaps(scope, rt.actor(), **params)


def _load_decisions_file(path: Path) -> list[dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise CliError("决策文件不是合法 JSON", code="INVALID_INPUT", exit_code=EXIT_INPUT) from exc
    items = raw.get("decisions") if isinstance(raw, dict) else raw
    if not isinstance(items, list) or not items:
        raise CliError("决策文件缺少 decisions 数组", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    return [dict(item) for item in items if isinstance(item, dict)]


@gaps_app.command("list")
@guard_command
def gaps_list(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    status: str | None = typer.Option(None, "--status"),
    category: str | None = typer.Option(None, "--category"),
    module_id: str | None = typer.Option(None, "--module"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    rt = _rt()
    scope = rt.scope(project, lot)
    _emit_payload(_gaps_list_payload(scope, rt, status=status, category=category,
                                     module_id=module_id), read_only=True)


@gaps_app.command("sync")
@guard_command
def gaps_sync(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    module_id: list[str] = typer.Option([], "--module"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    rt = _rt()
    scope = rt.scope(project, lot)
    body = {"operation_key": rt.operation_key(),
            "module_ids": list(module_id) if module_id else None}
    if rt.server:
        payload = rt.request("POST", _wb_path(scope, "/gaps/sync"), json_body=body)
    else:
        payload = rt.local().workbench.sync_gaps(
            scope, rt.actor(), GapSyncBody.model_validate(body))
    _emit_payload(payload)


@gaps_app.command("export")
@guard_command
def gaps_export(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    format: str = typer.Option("json", "--format"),
    status: str = typer.Option("open,deferred_placeholder", "--status"),
    output: Path | None = typer.Option(None, "--out", "--output"),
    overwrite: bool = typer.Option(False, "--overwrite"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    if format not in {"json", "markdown", "md", "xlsx"}:
        raise CliError("--format 仅支持 json、markdown/md 或 xlsx", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT)
    rt = _rt()
    scope = rt.scope(project, lot)
    fmt = "markdown" if format == "markdown" else format
    if fmt in {"md", "xlsx"}:
        if rt.server:
            raise CliError("服务端暂不支持 gaps 拍板单二进制导出，请使用 --root 本地模式",
                           code="INVALID_INPUT", exit_code=EXIT_INPUT)
        payload = rt.local().workbench.export_decision_sheet(
            scope, rt.actor(), fmt=fmt, status=status)
    elif rt.server:
        payload = rt.request("GET", _wb_path(scope, "/gaps/export"),
                             params={"format": fmt, "status": status})
    else:
        payload = rt.local().workbench.export_gaps(scope, rt.actor(), format=fmt, status=status)
    if output is not None:
        content = payload.get("content")
        data = bytes(content) if isinstance(content, (bytes, bytearray)) else str(content or "").encode("utf-8")
        from core.services.workbench.export_versioning import resolve_versioned_export_path
        actual = resolve_versioned_export_path(output, overwrite=overwrite)
        atomic_write(actual, data)
        payload = {**payload, "out": str(actual), "actual_out_path": str(actual),
                   "overwritten": bool(overwrite)}
    if isinstance(payload.get("content"), (bytes, bytearray)):
        payload = {**payload, "content_bytes": len(payload["content"])}
        payload.pop("content", None)
    _emit_payload(payload)


@gaps_app.command("answer")
@guard_command
def gaps_answer(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    gap_id: str | None = typer.Option(None, "--gap-id"),
    answer: str | None = typer.Option(None, "--answer"),
    defer: bool = typer.Option(False, "--defer"),
    reason: str | None = typer.Option(None, "--reason"),
    decisions_file: Path | None = typer.Option(None, "--file"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    rt = _rt()
    scope = rt.scope(project, lot)
    if decisions_file is not None:
        items = _load_decisions_file(decisions_file)
        body = {"operation_key": rt.operation_key(), "decisions": items}
        if rt.server:
            payload = rt.request("POST", _wb_path(scope, "/gaps/batch-answer"), json_body=body)
        else:
            payload = rt.local().workbench.batch_answer_gaps(
                scope, rt.actor(), GapBatchAnswerBody.model_validate(body))
        _emit_payload(payload)
        return
    if not gap_id:
        raise CliError("必须提供 --gap-id 或 --file", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    state = _gaps_list_payload(scope, rt)
    current = next((item for item in state.get("items") or []
                    if str(item.get("gap_id")) == gap_id), None)
    if current is None:
        raise CliError("待确认问题不存在", code="NOT_FOUND", exit_code=EXIT_INPUT)
    body = {"operation_key": rt.operation_key(),
            "expected_version": int(current.get("version") or 1),
            "action": "defer" if defer else "answer"}
    if defer:
        body["defer_reason"] = reason or ""
    else:
        body["answer_text"] = answer or ""
    if rt.server:
        payload = rt.request("PATCH", _wb_path(scope, f"/gaps/{gap_id}"), json_body=body)
    else:
        payload = rt.local().workbench.answer_gap(
            scope, rt.actor(), gap_id, GapDecisionBody.model_validate(body))
    _emit_payload(payload)


@gaps_app.command("apply")
@guard_command
def gaps_apply(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    decisions_file: Path | None = typer.Option(None, "--file"),
    module_id: list[str] = typer.Option([], "--module"),
    gap_id: list[str] = typer.Option([], "--gap-id"),
    mode: str = typer.Option("auto", "--mode"),
    wait: bool = typer.Option(False, "--wait"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del wait, json_output
    if mode not in {"auto", "deterministic_only"}:
        raise CliError("--mode 仅支持 auto 或 deterministic_only", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT)
    rt = _rt()
    scope = rt.scope(project, lot)
    if _dry_run() and decisions_file is not None:
        _emit_payload({"ok": True, "dry_run": True, "planned_changes": [{
            "action": "gaps.apply_file", "file": str(decisions_file)}]})
        return
    if decisions_file is not None and decisions_file.suffix.lower() in {".xlsx", ".xlsm", ".md", ".markdown"}:
        if rt.server:
            raise CliError("服务端暂不支持拍板单文件回灌，请使用 --root 本地模式",
                           code="INVALID_INPUT", exit_code=EXIT_INPUT)
        payload = rt.local().workbench.apply_gap_decisions_file(
            scope, rt.actor(), decisions_file, operation_key=rt.operation_key())
        _emit_payload(payload)
        return
    if decisions_file is not None:
        items = _load_decisions_file(decisions_file)
        body = {"operation_key": rt.operation_key(), "decisions": items}
        if rt.server:
            rt.request("POST", _wb_path(scope, "/gaps/batch-answer"), json_body=body)
        else:
            rt.local().workbench.batch_answer_gaps(
                scope, rt.actor(), GapBatchAnswerBody.model_validate(body))
    state = _gaps_list_payload(scope, rt)
    body = {"operation_key": rt.operation_key(),
            "expected_document_revision": int(state.get("document_revision") or 0),
            "module_ids": list(module_id) if module_id else None,
            "gap_ids": list(gap_id) if gap_id else None,
            "mode": mode}
    if rt.server:
        payload = rt.request("POST", _wb_path(scope, "/gaps/apply"), json_body=body)
    else:
        payload = rt.local().workbench.apply_gap_decisions(
            scope, rt.actor(), GapApplyBody.model_validate(body))
    _emit_payload(payload)
