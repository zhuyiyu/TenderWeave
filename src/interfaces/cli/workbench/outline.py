"""Workbench outline CLI commands."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer

from core.contracts.workbench_documents import OutlineBaseBody, OutlinePatchBody
from interfaces.cli.client import CliError, EXIT_INPUT
from interfaces.cli.workbench.apps import outline_app
from interfaces.cli.workbench.transport import (
    _emit_payload, _read_file, _resolve_task_payload, _rt, _wb_path,
)


def _outline_revision(view: dict[str, Any]) -> int:
    return int(view.get("outline_revision") or view.get("revision") or 0)


@outline_app.command("generate")
def outline_generate(wait: bool = typer.Option(False, "--wait"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.wait = rt.wait or wait
    scope = rt.scope()
    if rt.server:
        service = None
        view = rt.request("GET", _wb_path(scope, "/document-modules/outline"))
        body = {"expected_baseline_revision": int(view.get("baseline_revision") or 0),
                "expected_outline_revision": _outline_revision(view),
                "operation_key": rt.operation_key()}
        payload = rt.request("POST", _wb_path(scope, "/document-modules/outline/generate"),
                             json_body=body)
    else:
        service = rt.local()
        view = service.workbench.outline_view(scope, rt.actor())
        payload = service.workbench.generate_outline(scope, rt.actor(), OutlineBaseBody(
            expected_baseline_revision=int(view.get("baseline_revision") or 0),
            expected_outline_revision=_outline_revision(view),
            operation_key=rt.operation_key(),
        ))
    payload = _resolve_task_payload(scope, payload, service=service, wait=rt.wait,
                                    promote_keys=("outline_revision", "baseline_revision"))
    _emit_payload(payload)


@outline_app.command("show")
def outline_show(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    payload = (rt.request("GET", _wb_path(scope, "/document-modules/outline")) if rt.server
               else rt.local().workbench.outline_view(scope, rt.actor()))
    _emit_payload(payload, read_only=True)


@outline_app.command("adopt")
def outline_adopt(
    task_id: str = typer.Option(..., "--task-id"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    view = (rt.request("GET", _wb_path(scope, "/document-modules/outline")) if rt.server
            else rt.local().workbench.outline_view(scope, rt.actor()))
    body = {
        "expected_baseline_revision": int(view.get("baseline_revision") or 0),
        "expected_outline_revision": _outline_revision(view),
        "operation_key": rt.operation_key(),
        "commands": [{"op": "adopt", "task_id": task_id}],
    }
    if rt.server:
        payload = rt.request("PATCH", _wb_path(scope, "/document-modules/outline"),
                             json_body=body)
    else:
        payload = rt.local().workbench.patch_outline(
            scope, rt.actor(), OutlinePatchBody.model_validate(body))
    modules = payload.get("chapters") or payload.get("items") or []
    _emit_payload({"ok": True, "task_id": task_id,
                   "outline_revision": _outline_revision(payload),
                   "module_count": len(modules), "chapters": modules})


@outline_app.command("patch")
def outline_patch(patch_file: Path = typer.Option(..., "--file"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    _name, raw = _read_file(patch_file)
    try:
        commands = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CliError("patch.json 必须是合法 JSON 数组", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT) from exc
    if not isinstance(commands, list):
        raise CliError("patch.json 必须是数组", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    view = (rt.request("GET", _wb_path(scope, "/document-modules/outline")) if rt.server
            else rt.local().workbench.outline_view(scope, rt.actor()))
    body = {"expected_baseline_revision": int(view.get("baseline_revision") or 0),
            "expected_outline_revision": _outline_revision(view),
            "operation_key": rt.operation_key(), "commands": commands}
    if rt.server:
        payload = rt.request("PATCH", _wb_path(scope, "/document-modules/outline"), json_body=body)
    else:
        payload = rt.local().workbench.patch_outline(
            scope, rt.actor(), OutlinePatchBody.model_validate(body))
    _emit_payload(payload)


@outline_app.command("lock")
def outline_lock(
    unlock: bool = typer.Option(False, "--unlock"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id, rt.lot_id = project, lot
    scope = rt.scope()
    if rt.server:
        view = rt.request("GET", _wb_path(scope, "/document-modules/outline"))
        _emit_payload({"ok": True, "locked": bool(view.get("locked")) if not unlock else False, "revision": _outline_revision(view)})
        return
    from core.services.workbench.slice3.agent import human_gate_actor
    service = rt.local()
    actor = human_gate_actor(service.workbench.repo, scope, rt.actor())
    _emit_payload(service.workbench.lock_outline(scope, actor, locked=not unlock))
