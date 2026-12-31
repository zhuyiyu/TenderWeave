"""Workbench deviation CLI commands and verify."""
from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import typer

from core.contracts.workbench_documents import DeviationPatchBody, ExportBody
from interfaces.cli.client import CliError, EXIT_INPUT, guard_command
from interfaces.cli.workbench.apps import deviation_app
from interfaces.cli.workbench.transport import (
    _dry_run, _emit_payload, _local_export_bytes, _read_file, _resolve_task_payload, _rt,
    _server_export_bytes, _wb_path, _write_export,
)

def _accepted_kwargs(method, candidates: dict[str, Any]) -> dict[str, Any]:
    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return dict(candidates)
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return dict(candidates)
    return {key: value for key, value in candidates.items() if key in params}


def _deviation_domain(kind: str) -> str:
    return {"technical": "technical", "commercial": "commercial", "all": "both"}[kind]


def _deviation_view(scope) -> dict[str, Any]:
    rt = _rt()
    if rt.server:
        return rt.request("GET", _wb_path(scope, "/deviation/rows"), params={"limit": 1})
    return rt.local().workbench.deviation_view(
        scope, rt.actor(), level="all", readiness="all", limit=1)


@deviation_app.command("frame")
def deviation_frame(kind: str = typer.Option("technical", "--kind"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    resume: bool = typer.Option(False, "--resume"),
    checkpoint_id: str | None = typer.Option(None, "--checkpoint-id"),
) -> None:
    if kind not in {"technical", "commercial", "all"}:
        raise CliError("kind 仅支持 technical / commercial / all", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    domain = "both" if kind == "all" else kind
    frame_body = {"mode": "empty", "domain": domain, "operation_key": rt.operation_key(),
                  "resume": resume, "checkpoint_id": checkpoint_id}
    if rt.server:
        service = None
        payload = rt.request("POST", _wb_path(scope, "/deviation/frame"),
                             json_body=frame_body)
    else:
        from interfaces.api.workbench_models import FrameBody

        service = rt.local()
        payload = service.workbench.frame_deviation(
            scope, rt.actor(), FrameBody.model_validate(frame_body))
    payload = _resolve_task_payload(scope, payload, service=service, wait=rt.wait,
                                    promote_keys=("frame_id", "revision"))
    view_domain = "all" if kind == "all" else kind
    if rt.server:
        frame_view = rt.request("GET", _wb_path(scope, "/deviation/rows"), params={"limit": 1, "domain": view_domain})
    else:
        frame_view = service.workbench.deviation_view(
            scope, rt.actor(), level="all", readiness="all", domain=view_domain, limit=1)
    frame_rows = int((frame_view.get("counts") or {}).get("all") or 0)
    payload["frame_row_count"] = frame_rows
    if frame_rows == 0:
        payload.update({"quality_gate": "warn",
                        "warnings": [f"本次请求的偏离表（{kind} 域）实际底稿为 0 行，不可视为通过"],
                        "next_actions": [{"action": "tender_ingest",
                                          "command": "tw --json tender ingest -p <PRJ> -l <LOT> --file <招标文件> --kind procurement --wait",
                                          "reason": "请先 ingest 有效招标文件拆出条款，再重新执行 deviation frame"}]})
    _emit_payload(payload)


@deviation_app.command("draft")
def deviation_draft(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    kind: str = typer.Option("all", "--kind"),
    wait: bool = typer.Option(False, "--wait"),
    via_frame: bool = typer.Option(False, "--via-frame"),
    resume: bool = typer.Option(False, "--resume"),
    checkpoint_id: str | None = typer.Option(None, "--checkpoint-id"),
    allow_unconfirmed: bool = typer.Option(False, "--allow-unconfirmed"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output, allow_unconfirmed
    if kind not in {"technical", "commercial", "all"}:
        raise CliError("kind 仅支持 technical / commercial / all", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT)
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.wait = rt.wait or wait
    scope = rt.scope()
    if rt.server:
        service = None
        if via_frame:
            payload = rt.request("POST", _wb_path(scope, "/deviation/frame"),
                                 json_body={"mode": "ai_draft",
                                            "domain": _deviation_domain(kind),
                                            "operation_key": rt.operation_key(),
                                            "resume": resume, "checkpoint_id": checkpoint_id})
        else:
            payload = rt.request("POST", _wb_path(scope, "/deviation/draft"),
                                 json_body={"kind": kind, "operation_key": rt.operation_key(),
                                            "bypass_cache": rt.bypass_cache,
                                            "resume": resume, "checkpoint_id": checkpoint_id})
    else:
        service = rt.local()
        method = service.workbench.generate_deviation
        extra = _accepted_kwargs(method, {"domain": _deviation_domain(kind),
                                          "bypass_cache": rt.bypass_cache,
                                          "resume": resume, "checkpoint_id": checkpoint_id})
        payload = method(
            scope, rt.actor(), rt.operation_key(),
            allow_rule_fallback=False, mode="ai_draft", **extra,
        )
    payload = _resolve_task_payload(scope, payload, service=service, wait=rt.wait,
                                    promote_keys=("revision", "row_count", "frame_id"))
    if isinstance(payload, dict):
        from core.services.workbench.deviation.ai_draft import _apply_draft_gate

        _apply_draft_gate(
            payload,
            project_id=str(getattr(scope, "project_id", "") or project or "<PRJ>"),
            lot_id=str(getattr(scope, "lot_id", "") or lot or "<LOT>"),
            kind=kind,
        )
    _emit_payload(payload)


@deviation_app.command("confirm")
def deviation_confirm(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    template_mode: str = typer.Option(..., "--template-mode"),
    table_kind: str = typer.Option(..., "--table-kind"),
    scope: str = typer.Option(..., "--scope"),
    caliber: str = typer.Option(..., "--caliber"),
    confirmed_by: str | None = typer.Option(None, "--confirmed-by"),
    operation_key: str | None = typer.Option(None, "--operation-key"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    rt = _rt()
    rt.project_id, rt.lot_id = project, lot
    scope_obj = rt.scope()
    if rt.server:
        raise CliError("deviation confirm 当前仅支持 --root 本地模式", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    if _dry_run():
        _emit_payload({"ok": True, "dry_run": True, "planned_changes": [{"action": "deviation.confirm"}]})
        return
    params: dict[str, Any] = {"template_mode": template_mode, "table_kind": table_kind, "scope": scope,
                              "caliber": caliber, "operation_key": operation_key or rt.operation_key()}
    if confirmed_by is not None:
        params["confirmed_by"] = confirmed_by
    payload = rt.local().workbench.confirm_deviation_settings(scope_obj, rt.actor(), params)
    wcmd = f"tw work prepare -p {scope_obj.project_id} -l {scope_obj.lot_id} --kind deviation.rows"
    nxt = ([{"type": "work_prepare", "action": "work_prepare", "reason": "四项确认已生效，用宿主零 API 行包分批起草", "command": wcmd, "suggested_command": wcmd}]
           if rt.engine == "agent" else
           [{"action": "deviation_draft", "type": "deviation_draft", "reason": "确认已生效，可执行模型批跑草拟", "command": f"tw deviation draft -p {scope_obj.project_id} -l {scope_obj.lot_id} --kind all"}])
    payload["next_actions"] = nxt
    _emit_payload(payload)


@deviation_app.command("template-show")
def deviation_template_show(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    domain: str = typer.Option("technical", "--domain"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if rt.server:
        payload = rt.request("GET", _wb_path(scope, "/deviation/template"), params={"domain": domain})
    else:
        payload = rt.local().workbench.deviation_template_view(scope, rt.actor(), domain=domain)
    _emit_payload(payload)


@deviation_app.command("sync-vendors")
def deviation_sync_vendors(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    vendor: str | None = typer.Option(None, "--vendor"),
    sync_all: bool = typer.Option(False, "--all"),
    domain: str | None = typer.Option(None, "--domain"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if bool(vendor) == bool(sync_all):
        raise CliError("请二选一传入 --vendor <VID> 或 --all", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT)
    body = {"rows": [], "operation_key": rt.operation_key(),
            "vendor_id": vendor, "sync_all": bool(sync_all)}
    if rt.server:
        payload = rt.request("POST", _wb_path(scope, "/deviation/sync-vendor"), json_body=body)
    else:
        service = rt.local()
        payload = service.workbench.sync_deviation_vendors(
            scope, rt.actor(), vendor_id=vendor, sync_all=sync_all,
            operation_key=rt.operation_key(), domain=domain)
    _emit_payload(payload)


@deviation_app.command("list")
def deviation_list(kind: str = typer.Option("technical", "--kind"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    payload = (rt.request("GET", _wb_path(scope, "/deviation/rows"), params={"domain": kind})
               if rt.server else rt.local().workbench.deviation_view(
                   scope, rt.actor(), level="all", readiness="all", domain=kind))
    _emit_payload(payload)


@deviation_app.command("update")
def deviation_update(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    row_id: str = typer.Option(..., "--row-id"),
    status: str | None = typer.Option(None, "--status"),
    response: str | None = typer.Option(None, "--response"),
    deviation_flag: str | None = typer.Option(None, "--deviation-flag"),
) -> None:
    flag_map = {"none": "no_deviation", "positive": "positive", "negative": "negative", "pending_evidence": "needs_review"}
    if deviation_flag is not None and deviation_flag not in flag_map:
        raise CliError("--deviation-flag 仅支持 none / positive / negative / pending_evidence", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    if deviation_flag and status and status != flag_map[deviation_flag]:
        raise CliError("--deviation-flag 与 --status（对应 verdict）不一致；请单独使用 --deviation-flag", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    current: dict[str, Any] = {}
    cursor: str | None = None
    for _ in range(200):
        params: dict[str, Any] = {"limit": 200, **({"cursor": cursor} if cursor else {})}
        rows = (rt.request("GET", _wb_path(scope, "/deviation/rows"), params=params) if rt.server
                else rt.local().workbench.deviation_view(scope, rt.actor(), level="all", readiness="all", domain="all", **params))
        current = next((it for it in rows.get("items") or [] if str(it.get("row_id")) == row_id), {})
        cursor = rows.get("next_cursor")
        if current or not cursor:
            break
    body: dict[str, Any] = {"expected_revision": int(current.get("revision") or 1),
                            "operation_key": rt.operation_key()}
    if deviation_flag:
        body["deviation_flag"] = deviation_flag
    elif status:
        body["verdict"] = status
    if response is not None:
        body["response_text"] = response
    if rt.server:
        payload = rt.request("PATCH", _wb_path(scope, f"/deviation/rows/{row_id}"), json_body=body)
    else:
        payload = rt.local().workbench.patch_deviation(
            scope, rt.actor(), row_id, DeviationPatchBody.model_validate(body))
    _emit_payload(payload)


@deviation_app.command("import-edited")
def deviation_import_edited(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    file: Path = typer.Option(..., "--file"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if rt.server:
        raise CliError("deviation import-edited 仅支持 --root 本地模式", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT)
    if _dry_run():
        _emit_payload({"ok": True, "dry_run": True, "planned_changes": [{
            "action": "deviation.import_edited", "file": str(file)}]})
        return
    from core.services.workbench.deviation.confirmation import require_deviation_write_confirmation
    service = rt.local()
    require_deviation_write_confirmation(service.workbench.repo, scope, rt.actor(), check_all=False)
    filename, data = _read_file(file)
    payload = service.workbench.import_edited_deviation(
        scope, rt.actor(), filename=filename, data=data)
    _emit_payload(payload)


def _xlsx_only_header(data: bytes, view: dict[str, Any]) -> bool:
    """Thin compatibility wrapper over domain workbook validation (no CLI-side heuristic)."""
    del view
    from core.services.workbench.verify import deviation_workbook_has_only_header

    return deviation_workbook_has_only_header(data)


@deviation_app.command("export-xlsx")
def deviation_export_xlsx(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    out: Path = typer.Option(..., "--out"),
    profile: str = typer.Option("working", "--profile"),
    confirm_override: bool = typer.Option(False, "--confirm-override"),
    overwrite: bool = typer.Option(False, "--overwrite"),
    domain: str = typer.Option("technical", "--domain"),
) -> None:
    if domain not in {"technical", "commercial", "both", "all"}:
        raise CliError("--domain 仅支持 technical / commercial / both / all", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    body_domain = "both" if domain in {"both", "all"} else domain
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.out = out
    scope = rt.scope()
    view = _deviation_view(scope)
    revision = int(view.get("revision") or 0)
    if revision < 1:
        raise CliError("偏离表尚未初始化，请先执行 tw deviation frame",
                       code="INVALID_STATE", exit_code=EXIT_INPUT)
    body = {"expected_revision": revision, "operation_key": rt.operation_key(), "format": "xlsx",
            "profile": profile, "domain": body_domain, "style": "minimal_submission"}
    if rt.server:
        payload = rt.request("POST", _wb_path(scope, "/deviation/exports"), json_body=body)
        data, artifact_id = _server_export_bytes(scope, payload)
        from core.services.workbench.verify import validate_deviation_workbook_bytes

        precheck = validate_deviation_workbook_bytes(data)
    else:
        service = rt.local()
        payload = service.workbench.export_deviation(
            scope, rt.actor(), ExportBody.model_validate(body))
        data, artifact_id = _local_export_bytes(service, scope, payload)
        verify_service = getattr(service.workbench, "verify", None)
        if verify_service is not None and hasattr(verify_service, "validate_deviation_export_bytes"):
            precheck = verify_service.validate_deviation_export_bytes(scope, rt.actor(), data, domain="commercial" if body_domain == "commercial" else "technical")
        else:
            from core.services.workbench.verify import validate_deviation_workbook_bytes

            precheck = validate_deviation_workbook_bytes(data)
    anomalies = [a for a in (precheck.get("anomalies") or [])
                 if not (body_domain == "both" and "只允许一张" in str(a.get("evidence") or ""))]
    if anomalies:
        _emit_payload({**precheck, "anomalies": anomalies, "kind": "deviation_export_precheck",
                       "export_rejected": True, "artifact_id": artifact_id, "target_out": str(out)})
        return
    res = _write_export(data, artifact_id, overwrite=overwrite)
    _emit_payload(res)


@deviation_app.command("verify")
@guard_command
def deviation_verify(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    file: Path | None = typer.Option(None, "--file"),
    domain: str = typer.Option("all", "--domain"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    rt = _rt()
    scope = rt.scope(project, lot)
    if rt.server:
        raise CliError("deviation verify 仅支持 --root 本地模式", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    _emit_payload(rt.local().workbench.verify_deviation(
        scope, rt.actor(), file_path=file, domain=domain))
