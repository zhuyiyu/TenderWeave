"""Project command registrations for the workbench CLI."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import typer

from core.contracts.workbench import DeadlineBody, PromoteBody, QuickWorkspaceBody
from interfaces.cli.client import EXIT_INPUT, EXIT_SECURITY, CliError, guard_command

from .transport import _dry_run, _emit_payload, _rt, _wb_path

def _register_project_v14(project_app: typer.Typer) -> None:
    @project_app.command("show")
    @guard_command
    def project_show(
        project: str | None = typer.Option(None, "--project", "-p"),
        lot: str | None = typer.Option(None, "--lot", "-l"),
    ) -> None:
        rt = _rt()
        scope = rt.scope(project, lot)
        payload = (rt.request("GET", _wb_path(scope, "")) if rt.server
                   else rt.local().workbench.view(scope, rt.actor()))
        _emit_payload(payload)

    @project_app.command("dashboard")
    @guard_command
    def project_dashboard(limit: int = typer.Option(20, "--limit")) -> None:
        rt = _rt()
        payload = (rt.request("GET", "/api/v1/projects/dashboard", params={"limit": limit})
                   if rt.server else rt.local().workbench.list_dashboard(rt.actor(), limit=limit))
        _emit_payload(payload)

    @project_app.command("deadline")
    @guard_command
    def project_deadline(
        at: str = typer.Option(..., "--at"),
        project: str | None = typer.Option(None, "--project", "-p"),
        lot: str | None = typer.Option(None, "--lot", "-l"),
    ) -> None:
        rt = _rt()
        scope = rt.scope(project, lot)
        try:
            deadline_at = datetime.fromisoformat(at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise CliError("--at 必须是 ISO 时间", code="INVALID_INPUT", exit_code=EXIT_INPUT) from exc
        state = (rt.request("GET", _wb_path(scope, "")) if rt.server
                 else rt.local().workbench.view(scope, rt.actor()))
        body = {"deadline_at": deadline_at.isoformat(), "operation_key": rt.operation_key(),
                "expected_revision": int(state.get("deadline_revision") or 0)}
        if rt.server:
            payload = rt.request("PATCH", _wb_path(scope, "/deadline"), json_body=body)
        else:
            payload = rt.local().workbench.set_deadline(scope, rt.actor(), DeadlineBody.model_validate(body))
        _emit_payload(payload)

    @project_app.command("quick-create")
    @guard_command
    def project_quick_create(
        name: str | None = typer.Option(None, "--name"),
        purpose: str = typer.Option("vendor_checklist", "--purpose"),
    ) -> None:
        rt = _rt()
        if purpose not in {"vendor_checklist", "bid_review"}:
            raise CliError("purpose 仅支持 vendor_checklist / bid_review", code="INVALID_INPUT",
                           exit_code=EXIT_INPUT)
        body = {"purpose": purpose, "operation_key": rt.operation_key()}
        if rt.server:
            payload = rt.request("POST", "/api/v1/quick-workspaces", json_body=body)
        else:
            payload = rt.local().workbench.create_quick(
                rt.actor(), QuickWorkspaceBody.model_validate(body))
        if name:
            payload = {**payload, "name": name}
        _emit_payload(payload)

    @project_app.command("promote")
    @guard_command
    def project_promote(
        name: str = typer.Option(..., "--name"),
        project: str | None = typer.Option(None, "--project", "-p"),
        lot: str | None = typer.Option(None, "--lot", "-l"),
    ) -> None:
        rt = _rt()
        scope = rt.scope(project, lot)
        body = {"name": name, "operation_key": rt.operation_key()}
        if rt.server:
            payload = rt.request("POST", _wb_path(scope, "/promote"), json_body=body)
        else:
            payload = rt.local().workbench.promote(
                scope, rt.actor(), PromoteBody.model_validate(body))
        _emit_payload(payload)

    @project_app.command("delete")
    @guard_command
    def project_delete(
        project: str = typer.Option(..., "--project", "-p"),
        yes: bool = typer.Option(False, "--yes"),
    ) -> None:
        rt = _rt()
        if rt.server:
            raise CliError("项目删除仅在隔离 --root 模式可用", code="SCOPE_DENIED",
                           exit_code=EXIT_SECURITY)
        if not yes:
            raise CliError("项目删除必须显式传入 --yes", code="OVERRIDE_CONFIRMATION_REQUIRED",
                           exit_code=EXIT_SECURITY)
        import shutil

        root = rt.root.expanduser().resolve()
        target = (root / project).resolve()
        if target.parent != root:
            raise CliError("项目路径越界", code="SCOPE_DENIED", exit_code=EXIT_SECURITY)
        if not target.is_dir():
            raise CliError("项目不存在", code="NOT_FOUND", exit_code=EXIT_INPUT)
        data = {"ok": True, "project_id": project, "deleted": True}
        shutil.rmtree(target)
        _emit_payload(data)

    @project_app.command("harvest")
    @guard_command
    def project_harvest(
        project: str | None = typer.Option(None, "--project", "-p"),
        lot: str | None = typer.Option(None, "--lot", "-l"),
        final_bid: Path | None = typer.Option(None, "--final-bid"),
        final_deviation: Path | None = typer.Option(None, "--final-deviation"),
        confirm: str | None = typer.Option(None, "--confirm"),
        reject: str | None = typer.Option(None, "--reject"),
    ) -> None:
        rt = _rt()
        if rt.server:
            raise CliError("project harvest 仅支持 --root 本地模式", code="INVALID_INPUT",
                           exit_code=EXIT_INPUT)
        scope = rt.scope(project, lot)
        service = rt.local().workbench
        if _dry_run() and confirm:
            _emit_payload({"ok": True, "dry_run": True, "planned_changes": [{
                "action": "project.harvest.confirm", "plan_id": confirm}]})
            return
        if confirm:
            payload = service.harvest_confirm_plan(scope, rt.actor(), confirm)
        elif reject:
            payload = service.harvest_reject_plan(scope, rt.actor(), reject)
        else:
            payload = service.harvest_create_plan(
                scope, rt.actor(), final_bid=final_bid, final_deviation=final_deviation)
        _emit_payload(payload)
