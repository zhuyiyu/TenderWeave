"""REQ-11 template pack and chapter/assembly CLI commands."""
from __future__ import annotations

import json
from pathlib import Path

import typer

from interfaces.cli.client import (
    CliError, EXIT_INPUT, emit, guard_command, runtime,
)

template_app = typer.Typer(help="双模板分治、分章导出与无损组装")


@template_app.command("register")
@guard_command
def template_register(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    kind: str = typer.Option(..., "--kind"),
    name: str = typer.Option(..., "--name"),
    file: Path = typer.Option(..., "--file"),
    shared: bool = typer.Option(False, "--shared"),
) -> None:
    rt = runtime()
    if rt.server:
        raise CliError("template register 仅支持 --root 本地模式", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    scope = rt.scope(project, lot)
    payload = rt.local().workbench.register_template_local_path(
        scope, rt.actor(), kind=kind, name=name, file_path=file,
        is_workspace_shared=shared)
    emit(payload)


@template_app.command("plan")
@guard_command
def template_plan(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = runtime()
    if rt.server:
        raise CliError("template plan 仅支持 --root 本地模式", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    scope = rt.scope(project, lot)
    emit(rt.local().workbench.plan_template_mappings(scope, rt.actor()))


@template_app.command("confirm")
@guard_command
def template_confirm(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    mapping_ids: str | None = typer.Option(None, "--mapping-ids"),
    overrides_json: str | None = typer.Option(None, "--overrides-json"),
) -> None:
    rt = runtime()
    if rt.server:
        raise CliError("template confirm 仅支持 --root 本地模式", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    scope = rt.scope(project, lot)
    ids = [item.strip() for item in (mapping_ids or "").split(",") if item.strip()] or None
    overrides = None
    if overrides_json:
        try:
            overrides = json.loads(overrides_json)
        except ValueError as exc:
            raise CliError("--overrides-json 必须是合法 JSON", code="INVALID_INPUT",
                           exit_code=EXIT_INPUT) from exc
    emit(rt.local().workbench.confirm_template_mappings(
        scope, rt.actor(), mapping_ids=ids, overrides=overrides))


def register(app: typer.Typer) -> None:
    app.add_typer(template_app, name="template")


__all__ = ["template_app", "register"]
