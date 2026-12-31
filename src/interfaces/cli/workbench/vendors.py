"""Workbench vendors CLI commands: vendor returns, verification and materials."""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path

import typer

from interfaces.cli.client import CliError, EXIT_INPUT, atomic_write, guard_command
from interfaces.cli.workbench.apps import vendors_app
from interfaces.cli.workbench.transport import (
    _emit_payload, _local_export_bytes, _read_file, _resolve_task_payload, _rt,
    _server_export_bytes, _wb_path, _write_export,
)

@vendors_app.command("list")
def vendors_list(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    payload = (rt.request("GET", _wb_path(scope, "/vendors")) if rt.server
               else rt.local().workbench.vendor_view(scope, rt.actor()))
    _emit_payload(payload)


@vendors_app.command("create")
def vendors_create(name: str = typer.Option(..., "--name"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if rt.server:
        payload = rt.request("POST", _wb_path(scope, "/vendors"),
                             json_body={"name": name, "operation_key": rt.operation_key()})
    else:
        payload = rt.local().workbench.create_vendor(scope, rt.actor(), name=name,
                                                     operation_key=rt.operation_key())
    _emit_payload(payload)


@vendors_app.command("assign")
def vendors_assign(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    vendor_id: str = typer.Option(..., "--vendor"),
    req_ids: str = typer.Option(..., "--req-ids"),
    confirm: bool = typer.Option(False, "--confirm"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    ids = [item.strip() for item in req_ids.split(",") if item.strip()]
    if not ids:
        raise CliError("--req-ids 不能为空", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    if not confirm:
        _emit_payload({"ok": True, "preview": True, "vendor_id": vendor_id,
                               "req_ids": ids, "message": "追加 --confirm 后提交分配"})
        return
    if rt.server:
        base = rt.request("GET", _wb_path(scope, ""))
        assignment = rt.request("GET", _wb_path(scope, "/vendors"))
    else:
        base = rt.local().workbench.view(scope, rt.actor())
        assignment = rt.local().workbench.vendor_view(scope, rt.actor())
    body = {"selection": "explicit",
            "items": [{"req_id": item, "vendor_id": vendor_id, "owner": "vendor"} for item in ids],
            "operation_key": rt.operation_key(),
            "expected_baseline_revision": int(base.get("baseline_revision") or 0),
            "expected_assignment_revision": int(assignment.get("assignment_revision") or 0)}
    if rt.server:
        payload = rt.request("POST", _wb_path(scope, "/vendors/assignments/confirm"), json_body=body)
    else:
        from core.contracts.workbench_documents import AssignmentConfirmBody

        payload = rt.local().workbench.confirm_assignments(
            scope, rt.actor(), AssignmentConfirmBody.model_validate(body))
    _emit_payload(payload)


def _resolve_export_pack_scope(scope_opt: str | None, vendor_id: str | None,
                               product_group: str | None) -> str:
    if scope_opt is not None:
        return scope_opt
    if vendor_id:
        return "vendor"
    if product_group:
        return "product_group"
    return "all"


@vendors_app.command("export-pack")
def vendors_export_pack(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    vendor_id: str | None = typer.Option(None, "--vendor"),
    out: Path = typer.Option(..., "--out"),
    mode: str = typer.Option("request", "--mode"),
    scope_opt: str | None = typer.Option(None, "--scope"),
    product_group: str | None = typer.Option(None, "--product-group"),
    overwrite: bool = typer.Option(False, "--overwrite"),
) -> None:
    if mode not in {"request", "rectify"}:
        raise CliError("--mode 仅支持 request / rectify", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    scope_opt_value = _resolve_export_pack_scope(scope_opt, vendor_id, product_group)
    if scope_opt_value not in {"all", "vendor", "product_group"}:
        raise CliError("--scope 仅支持 all / vendor / product_group", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.out = out
    scope = rt.scope()
    if rt.server:
        if not vendor_id:
            raise CliError("服务端导出当前需要 --vendor", code="INVALID_INPUT", exit_code=EXIT_INPUT)
        view = rt.request("GET", _wb_path(scope, "/vendors"), params={"vendor_id": vendor_id})
        intake_revision = int(view.get("intake_revision") or 0)
        payload = rt.request("POST", _wb_path(scope, f"/vendors/{vendor_id}/returns/export"),
                             json_body={"expected_intake_revision": intake_revision,
                                        "operation_key": rt.operation_key()})
        data, artifact_id = _server_export_bytes(scope, payload)
    else:
        service = rt.local()
        intake_revision = None
        if vendor_id:
            view = service.workbench.vendor_view(scope, rt.actor(), vendor_id=vendor_id)
            intake_revision = int(view.get("intake_revision") or 0)
        payload = service.workbench.export_vendor_pack(
            scope, rt.actor(), mode=mode, scope_filter=scope_opt_value, vendor_id=vendor_id,
            product_group=product_group, expected_intake_revision=intake_revision,
            operation_key=rt.operation_key())
        data, artifact_id = _local_export_bytes(service, scope, payload)
    output = _write_export(data, artifact_id, overwrite=overwrite)
    result_info = payload.get("result") if isinstance(payload, Mapping) else {}
    if isinstance(result_info, Mapping):
        for key in ("mode", "scope", "vendor_id", "product_group", "deducted_assets", "sections", "row_count"):
            if key in result_info:
                output[key] = result_info[key]
    _emit_payload(output)


@vendors_app.command("export-tracker")
def vendors_export_tracker(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    vendor_id: str | None = typer.Option(None, "--vendor"),
    out: Path = typer.Option(..., "--out"),
    scope_opt: str = typer.Option("all", "--scope"),
    product_group: str | None = typer.Option(None, "--product-group"),
    overwrite: bool = typer.Option(False, "--overwrite"),
) -> None:
    if scope_opt not in {"all", "vendor", "product_group"}:
        raise CliError("--scope 仅支持 all / vendor / product_group", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.out = out
    scope = rt.scope()
    if rt.server:
        raise CliError("export-tracker 当前仅支持 --root 本地模式", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT)
    data = rt.local().workbench.export_vendor_tracker(
        scope, rt.actor(), vendor_id=vendor_id, scope_filter=scope_opt,
        product_group=product_group)
    from core.services.workbench.export_versioning import resolve_versioned_export_path
    actual = resolve_versioned_export_path(out, overwrite=overwrite)
    result = atomic_write(actual, data)
    result.update({"ok": True, "format": "xlsx", "out": str(actual),
                   "actual_out_path": str(actual), "overwritten": bool(overwrite)})
    _emit_payload(result)


@vendors_app.command("register-return")
def vendors_register_return( project: str | None = typer.Option(None, "--project", "-p"), lot: str | None = typer.Option(None, "--lot", "-l"), vendor_id: str = typer.Option(..., "--vendor"), files: list[Path] = typer.Option([], "--file", help="回稿文件，可重复传入"), dir: Path | None = typer.Option(None, "--dir", help="回稿目录（读取 docx/pdf/txt/md）"), replaces_file_id: str | None = typer.Option(None, "--replaces-file-id"), expected_intake_revision: int | None = typer.Option(None, "--expected-intake-revision"), bidder_name: str | None = typer.Option(None, "--bidder-name", help="当前投标主体全称（用于专用授权主体校验）"), brand: str | None = typer.Option(None, "--brand", help="当前投标品牌（用于品牌冲突校验）"), ) -> None:
    rt = _rt()
    if rt.server:
        raise CliError("vendors register-return 仅支持 --root 本地零 API 登记", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    scope = rt.scope(project, lot)
    paths = list(files or [])
    if dir is not None:
        if not dir.is_dir() or dir.is_symlink():
            raise CliError("--dir 不存在或为符号链接", code="INVALID_INPUT", exit_code=EXIT_INPUT)
        paths += sorted(p for p in dir.rglob("*") if p.is_file() and not p.is_symlink() and not p.name.startswith(".") and p.suffix.lower() in {".docx", ".pdf", ".txt", ".md"})
    if not paths:
        raise CliError("请通过 --file 或 --dir 提供至少一份回稿文件", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    payload = rt.local().workbench.register_vendor_batch( scope, rt.actor(), vendor_id, files=[_read_file(p) for p in paths], replaces_file_id=replaces_file_id, expected_intake_revision=expected_intake_revision, operation_key=rt.operation_key(), current_bidder=bidder_name or "", current_brand=brand or "")
    _emit_payload(payload)

@vendors_app.command("upload-return")
def vendors_upload_return(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    vendor_id: str = typer.Option(..., "--vendor"),
    file: Path = typer.Option(..., "--file"),
    wait: bool = typer.Option(False, "--wait"),
    expected_intake_revision: int | None = typer.Option(
        None, "--expected-intake-revision"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.wait = rt.wait or wait
    scope = rt.scope()
    name, data = _read_file(file)
    if rt.server:
        service = None
        if expected_intake_revision is None:
            view = rt.request("GET", _wb_path(scope, "/vendors"), params={"vendor_id": vendor_id})
            intake_revision = int(view.get("intake_revision") or 0)
        else:
            intake_revision = int(expected_intake_revision)
        payload = rt.upload(
            "POST", _wb_path(scope, f"/vendors/{vendor_id}/batches"),
            files=[("files", (name, data, "application/octet-stream"))],
            data={"operation_key": rt.operation_key(),
                  "expected_intake_revision": str(intake_revision)},
        )
    else:
        service = rt.local()
        if expected_intake_revision is None:
            view = service.workbench.vendor_view(scope, rt.actor(), vendor_id=vendor_id)
            intake_revision = int(view.get("intake_revision") or 0)
        else:
            intake_revision = int(expected_intake_revision)
        payload = service.workbench.vendor_batch(
            scope, rt.actor(), vendor_id, files=[(name, data)], replaces_file_id=None,
            expected_intake_revision=intake_revision, operation_key=rt.operation_key(),
            allow_rule_fallback=False,
        )
    payload = _resolve_task_payload(
        scope, payload, service=service, wait=rt.wait,
        promote_keys=("file_id", "return_file_id", "verified_file_ids",
                      "intake_revision", "revision", "source_ref"),
    )
    result = payload.get("result") if isinstance(payload.get("result"), Mapping) else {}
    file_ids = payload.get("verified_file_ids") or result.get("verified_file_ids") or []
    if file_ids:
        payload["file_id"] = str(payload.get("file_id") or file_ids[0])
        payload["return_file_id"] = str(payload.get("return_file_id") or file_ids[0])
    if payload.get("revision") is not None:
        payload["intake_revision"] = int(payload.get("revision") or 0)
    _emit_payload(payload)


@vendors_app.command("verify-report")
def vendors_verify_report(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    vendor_id: str = typer.Option(..., "--vendor"),
    file_id: str | None = typer.Option(None, "--file-id"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if rt.server:
        view = rt.request("GET", _wb_path(scope, "/vendors"), params={"vendor_id": vendor_id})
        files = view.get("files") or view.get("items") or []
        target = file_id or (str(files[0].get("file_id")) if files else "")
        if not target:
            raise CliError("该原厂尚无回稿文件", code="INVALID_INPUT", exit_code=EXIT_INPUT)
        payload = rt.request("GET", _wb_path(scope, f"/vendors/files/{target}"))
    else:
        if not file_id:
            view = rt.local().workbench.vendor_view(scope, rt.actor(), vendor_id=vendor_id)
            batches = view.get("batches") or []
            latest = next((item for item in batches for item in (item.get("files") or [])),
                          None)
            file_id = str((latest or {}).get("file_id") or "")
        if not file_id:
            raise CliError("该原厂尚无回稿文件", code="INVALID_INPUT", exit_code=EXIT_INPUT)
        payload = rt.local().workbench.vendor_file_view(scope, rt.actor(), file_id, None)
    _emit_payload(payload)


@vendors_app.command("verify")
@guard_command
def vendors_verify(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    pack_file: Path | None = typer.Option(None, "--pack-file"),
    tracker_file: Path | None = typer.Option(None, "--tracker-file"),
    vendor: str | None = typer.Option(None, "--vendor"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    rt = _rt()
    scope = rt.scope(project, lot)
    if rt.server:
        raise CliError("vendors verify 仅支持 --root 本地模式", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    _emit_payload(rt.local().workbench.verify_vendors(
        scope, rt.actor(), pack_file=pack_file, tracker_file=tracker_file, vendor_id=vendor))


def _reconcile_db_aware(rt, scope, vendor_dir: Path | None, bid_docx: Path | None, user_checklist: Path | None) -> dict:
    import tempfile
    from core.services.workbench.repository import json_load
    from core.services.workbench.vendor_parts.agent import _LATEST_VF, _clean_txt, lot_evidence_ledger
    from core.services.workbench.vendor_reconcile import reconcile_vendor_materials
    from core.storage.db import open_project_readonly
    _paths, conn = open_project_readonly(rt.root, scope.project_id)
    tmp = tempfile.TemporaryDirectory(prefix="tw-reconcile-vendor-")
    eff_dir = vendor_dir
    materialized = 0
    try:
        rows = [dict(r) for r in conn.execute(f"SELECT vf.* {_LATEST_VF} ORDER BY vf.vendor_id, vf.file_id", (scope.project_id, scope.lot_id)).fetchall()]
        by_fid_text, unread_files = {}, []
        for r in rows:
            fid = str(r["file_id"])
            vj = json_load(r["verification_json"], {}) or {}
            reg = vj.get("registration") if isinstance(vj.get("registration"), dict) else {}
            if reg.get("unread_pages") or reg.get("only_scan"):
                unread_files.append({"file_id": fid, "vendor_id": str(r["vendor_id"]), "display_name": r["display_name"], "state": r["state"], "unread_pages": reg.get("unread_pages") or [], "only_scan": bool(reg.get("only_scan"))})
            txts = [_clean_txt(su[0]) for su in conn.execute("SELECT raw_text FROM source_units WHERE project_id=? AND lot_id=? AND source_doc_id=? ORDER BY ordinal", (scope.project_id, scope.lot_id, r["source_doc_id"])).fetchall()]
            body = "\n".join(t for t in txts if t)
            if body.strip():
                by_fid_text[fid] = body
        if vendor_dir is None and by_fid_text:
            vdir = Path(tmp.name)
            for fid, body in by_fid_text.items():
                (vdir / f"{fid}.txt").write_text(body, encoding="utf-8")
            eff_dir, materialized = vdir, len(by_fid_text)
        led = lot_evidence_ledger(conn, scope)
        per_fid_ev = {fid: lot_evidence_ledger(conn, scope, file_id=fid) for fid in {str(r["file_id"]) for r in rows}}
        payload = reconcile_vendor_materials(root=rt.root, project_id=scope.project_id, lot_id=scope.lot_id, vendor_dir=eff_dir, bid_docx=bid_docx, user_checklist=user_checklist)
    finally:
        tmp.cleanup()
        conn.close()
    for it in payload.get("items") or []:
        vs = str(it.get("vendor_source") or "")
        matched_fid = next((fid for fid in by_fid_text if vs.startswith(f"{fid}.txt")), None)
        ids = per_fid_ev.get(matched_fid or "", {})
        it["evidence_ids"] = ids.get("active_evidence_ids") or ([e["evidence_id"] for e in led["active_evidence"] if e["req_id"] == it.get("req_id")])
        it["stale_evidence_ids"] = ids.get("invalidated_evidence_ids") or [e["evidence_id"] for e in led["stale_evidence"] if e["req_id"] == it.get("req_id")]
    payload["vendor_request_list"] = [v for v in payload.get("vendor_request_list") or [] if v.get("status") == "not_received"]
    payload.update({"evidence_ledger": led, "registered_unread_files": unread_files, "db_materialized_vendor_files": materialized, "engine": "agent_local_readonly"})
    return payload

@vendors_app.command("reconcile")
def vendors_reconcile(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    vendor_dir: Path | None = typer.Option(None, "--vendor-dir"),
    bid_docx: Path | None = typer.Option(None, "--bid-docx"),
    user_checklist: Path | None = typer.Option(None, "--user-checklist"),
    out: Path | None = typer.Option(None, "--out"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    from core.services.workbench.vendor_reconcile import render_markdown_report

    rt = _rt()
    if rt.server:
        raise CliError("vendors reconcile 仅支持 --root 本地模式（0-LLM 只读）", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    scope = rt.scope(project, lot)
    target_out = out if out is not None else rt.out
    resolved_out: Path | None = None
    if target_out is not None:
        raw = str(target_out).strip()
        if not raw or "\x00" in raw or ".." in re.split(r"[\\/]+", raw) or target_out.is_symlink():
            raise CliError("--out 路径非法、含 .. 穿越或为符号链接", code="INVALID_INPUT", exit_code=EXIT_INPUT)
        resolved_out = target_out.expanduser().resolve()
        if resolved_out.is_dir():
            raise CliError("--out 指向目录而非文件", code="INVALID_INPUT", exit_code=EXIT_INPUT)
        protected = [p.expanduser().resolve() for p in (user_checklist, bid_docx) if p is not None]
        if vendor_dir is not None and vendor_dir.expanduser().is_dir():
            protected += [p.resolve() for p in vendor_dir.expanduser().rglob("*") if p.is_file()]
        protected.append((rt.root.expanduser().resolve() / scope.project_id / "project.db").resolve())
        if any(resolved_out == p or (resolved_out.exists() and p.exists() and resolved_out.samefile(p)) for p in protected):
            raise CliError("--out 不得覆盖自拟清单、投标稿、厂商材料或数据库（只查不改）", code="OUTPUT_OVERWRITE_FORBIDDEN", exit_code=EXIT_INPUT)
    payload = _reconcile_db_aware(rt, scope, vendor_dir, bid_docx, user_checklist)
    if resolved_out is not None:
        existed = resolved_out.exists()
        text = render_markdown_report(payload) if resolved_out.suffix.lower() in {".md", ".markdown", ".txt"} else json.dumps(payload, ensure_ascii=False, indent=2)
        info = atomic_write(resolved_out, text.encode("utf-8"))
        payload = {**payload, "out": info["path"], "report_path": info["path"], "overwritten": existed}
    _emit_payload(payload, read_only=True)


@vendors_app.command("audit-batch")
def vendors_audit_batch(
    incoming_dir: str = typer.Option(..., "--incoming-dir"),
    existing_dir: str | None = typer.Option(None, "--existing-dir"),
    bid_docx: str | None = typer.Option(None, "--bid-docx"),
    current_bidder: str | None = typer.Option(None, "--current-bidder"),
    current_brand: str | None = typer.Option(None, "--current-brand"),
    current_project_code: str | None = typer.Option(None, "--current-project-code"),
    current_lot: str | None = typer.Option(None, "--current-lot"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    from core.services.workbench.vendor_materials_ops import audit_materials_batch

    rt = _rt()
    if rt.server:
        raise CliError("vendors audit-batch 仅支持本地模式（0-LLM 只读）", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    _emit_payload(audit_materials_batch(incoming_dir=incoming_dir, existing_dir=existing_dir, bid_docx=bid_docx,
                                        current_bidder=current_bidder, current_brand=current_brand,
                                        current_project_code=current_project_code, current_lot=current_lot), read_only=True)


@vendors_app.command("fill-letters")
def vendors_fill_letters(
    templates: str = typer.Option(..., "--templates"),
    projects_json: str = typer.Option(..., "--projects-json"),
    out_dir: str = typer.Option(..., "--out-dir"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    from core.services.workbench.vendor_materials_ops import fill_vendor_letters

    rt = _rt()
    if rt.server:
        raise CliError("vendors fill-letters 仅支持本地模式（0-LLM）", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    _emit_payload(fill_vendor_letters(templates=templates, projects_json=projects_json, out_dir=out_dir))
