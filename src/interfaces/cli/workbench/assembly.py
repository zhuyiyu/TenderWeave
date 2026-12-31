"""Workbench assembly CLI commands."""
from __future__ import annotations

from pathlib import Path

import typer

from core.contracts.workbench_documents import AssemblyCreateBody, ExportBody
from interfaces.cli.client import CliError, EXIT_INPUT
from interfaces.cli.workbench.apps import assembly_app
from interfaces.cli.workbench.transport import (
    _emit_payload, _local_export_bytes, _resolve_task_payload, _rt,
    _server_export_bytes, _wb_path, _write_export,
)

@assembly_app.command("build")
def assembly_build(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    title: str | None = typer.Option(None, "--title"),
    modules: str | None = typer.Option(None, "--modules"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if rt.server:
        service = None
        catalog = rt.request("GET", _wb_path(scope, "/document-modules"))
        existing = rt.request("GET", _wb_path(scope, "/assemblies"))
        workbench = rt.request("GET", _wb_path(scope, ""))
    else:
        service = rt.local()
        catalog = service.workbench.modules(scope, rt.actor())
        existing = service.workbench.assemblies(scope, rt.actor(), None, 50)
        workbench = service.workbench.view(scope, rt.actor())
    selected_ids = [item.strip() for item in (modules or "").split(",") if item.strip()]
    if not selected_ids:
        selected_ids = [str(item["module_id"]) for item in (catalog.get("items") or [])]
    module_map = {str(item["module_id"]): item for item in (catalog.get("items") or [])}
    selected = [{"module_id": module_id,
                 "revision": int(module_map.get(module_id, {}).get("revision") or 1)}
                for module_id in selected_ids]
    latest = (existing.get("items") or [{}])[0]
    body = {"mode": "new",
            "base": {"assembly_id": "ASM-NONE", "version_no": 0, "revision": 1},
            "selected": selected, "inherit": [],
            "expected_baseline_revision": int(workbench.get("baseline_revision") or 0),
            "operation_key": rt.operation_key()}
    if rt.server:
        payload = rt.request("POST", _wb_path(scope, "/assemblies"), json_body=body)
    else:
        payload = service.workbench.create_assembly(
            scope, rt.actor(), AssemblyCreateBody.model_validate(body))
    payload = _resolve_task_payload(
        scope, payload, service=service, wait=True,
        promote_keys=("assembly_id", "artifact_id", "document_revision", "preview_id", "report_id"))
    if not payload.get("assembly_id"):
        raise CliError("合稿任务未返回 assembly_id", code="INVALID_RESPONSE", exit_code=EXIT_INPUT)
    if title:
        payload = {**payload, "title": title, "latest_assembly_id": latest.get("assembly_id")}
    _emit_payload(payload)


@assembly_app.command("compose")
def assembly_compose(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    assembly_id: str = typer.Option(..., "--assembly-id"),
    attachments: list[str] = typer.Option([], "--attachments"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if rt.server:
        payload = rt.request("POST", _wb_path(scope, f"/editor/assembly/{assembly_id}/attachments"),
                             json_body={"attachment_ids": attachments, "operation_key": rt.operation_key()})
    else:
        payload = rt.local().workbench.attachment_view(scope, rt.actor(), "assembly", assembly_id)
    _emit_payload(payload)


@assembly_app.command("export-docx")
def assembly_export_docx(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    assembly_id: str = typer.Option(..., "--assembly-id"),
    out: Path = typer.Option(..., "--out"),
    overwrite: bool = typer.Option(False, "--overwrite"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.out = out
    scope = rt.scope()
    if rt.server:
        version = rt.request("GET", _wb_path(scope, f"/assemblies/{assembly_id}"))
        body = {"expected_revision": int(version.get("revision") or 1),
                "operation_key": rt.operation_key(), "format": "docx", "profile": "working",
                "revision": int(version.get("revision") or 1)}
        payload = rt.request("POST", _wb_path(scope, f"/assemblies/{assembly_id}/exports"), json_body=body)
        data, artifact_id = _server_export_bytes(scope, payload)
    else:
        service = rt.local()
        version = service.workbench.assembly_view(scope, rt.actor(), assembly_id, None)
        payload = service.workbench.export_assembly(
            scope, rt.actor(), assembly_id,
            ExportBody(expected_revision=int(version.get("revision") or 1),
                       operation_key=rt.operation_key(), format="docx", profile="working",
                       revision=int(version.get("revision") or 1)),
        )
        data, artifact_id = _local_export_bytes(service, scope, payload)
    _emit_payload(_write_export(data, artifact_id, overwrite=overwrite))
