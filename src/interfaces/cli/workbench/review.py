"""Workbench review CLI commands: upload, run, report, resume and audit tools."""
from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import typer

from core.contracts.workbench_documents import (
    ReviewChecklistExportBody, ReviewRunV12Body, ReviewSanitizeBody, ReviewTargetV12,
)
from interfaces.cli.client import CliError, EXIT_INPUT, atomic_write, guard_command
from interfaces.cli.workbench.apps import review_app
from interfaces.cli.workbench.transport import (
    _emit_payload, _local_export_bytes, _read_file, _resolve_task_payload, _rt,
    _server_export_bytes, _wb_path, _write_export,
)

@review_app.command("upload")
def review_upload(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    role: str = typer.Option(..., "--role"),
    file: Path = typer.Option(..., "--file"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if rt.server:
        service = None
        name, data = _read_file(file)
        payload = rt.upload("POST", _wb_path(scope, "/check/uploads"),
                            files=[("file", (name, data, "application/octet-stream"))],
                            data={"role": role, "operation_key": rt.operation_key()})
    else:
        service = rt.local()
        if file.is_file() and file.stat().st_size > 4 * 1024 * 1024:
            # Stream large local files directly from disk; never Path.read_bytes().
            payload = service.workbench.enqueue_check_upload_path(
                scope, rt.actor(), filename=file.name, path=file, role=role,
                operation_key=rt.operation_key())
            _emit_payload(payload)
            return
        name, data = _read_file(file)
        payload = service.workbench.upload_check(
            scope, rt.actor(), filename=name, data=data, role=role,
            operation_key=rt.operation_key())
    payload = _resolve_task_payload(
        scope, payload, service=service, wait=True,
        promote_keys=("source_ref", "source_doc_id", "sha256", "role"))
    ref = payload.get("source_ref") if isinstance(payload.get("source_ref"), Mapping) else {}
    if not ref.get("source_doc_id"):
        raise CliError("体检上传任务未返回 source_ref.source_doc_id",
                       code="INVALID_RESPONSE", exit_code=EXIT_INPUT)
    _emit_payload(payload)


@review_app.command("run")
def review_run(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    mode: str = typer.Option("technical", "--mode"),
    standalone: bool = typer.Option(False, "--standalone"),
    visual_strategy: str = typer.Option("sensitive_first", "--visual-strategy"),
    inputs_json: str | None = typer.Option(None, "--inputs-json", help="ReviewTargetV12 JSON 数组"),
    wait: bool = typer.Option(False, "--wait"),
    omit_visual_strategy: bool = typer.Option(False, "--omit-visual-strategy"),
) -> None:
    if mode not in {"technical", "full"}:
        raise CliError("mode 仅支持 technical / full", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    if visual_strategy not in {"sensitive_first", "all"}:
        raise CliError("visual-strategy 仅支持 sensitive_first / all", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT)
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.wait = rt.wait or wait
    scope = rt.scope()
    if not inputs_json:
        raise CliError("review run 需要 --inputs-json（体检目标 JSON 数组）", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT)
    try:
        inputs = json.loads(inputs_json)
    except ValueError as exc:
        raise CliError("--inputs-json 必须是合法 JSON", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT) from exc
    expected_baseline = _review_baseline(scope, inputs, standalone=standalone)
    body: dict[str, Any] = {
        "mode": "whole_bid" if mode == "full" else "technical",
        "inputs": inputs, "standalone_quick": standalone,
        "operation_key": rt.operation_key(), "bypass_cache": rt.bypass_cache,
    }
    if not omit_visual_strategy:
        body["visual_strategy"] = visual_strategy
    if expected_baseline is not None:
        body["expected_baseline_revision"] = expected_baseline
    if rt.server:
        service = None
        payload = rt.request("POST", _wb_path(scope, "/review-runs"), json_body=body)
    else:
        service = rt.local()
        targets = [ReviewTargetV12.model_validate(item) for item in inputs]
        payload = service.workbench.create_review_v12(
            scope, rt.actor(), ReviewRunV12Body.model_validate({**body, "inputs": targets}))
    payload = _resolve_task_payload(scope, payload, service=service, wait=rt.wait,
                                    default_timeout=900,
                                    promote_keys=("report_id", "revision"))
    report_id = _review_report_id(payload, scope)
    if report_id:
        payload = {**payload, "report_id": report_id}
        if rt.wait:
            payload = {**payload, **_review_flags(_review_report(scope, report_id))}
    _emit_payload(payload)


def _review_baseline(scope, inputs: Any, *, standalone: bool) -> int | None:
    roles = {str(item.get("role") or "") for item in inputs if isinstance(item, dict)}
    if standalone or "tender" in roles:
        return None
    rt = _rt()
    view = (rt.request("GET", _wb_path(scope, "")) if rt.server
            else rt.local().workbench.view(scope, rt.actor()))
    baseline = int(view.get("baseline_revision") or 0)
    return baseline or None


def _review_report(scope, report_id: str) -> dict[str, Any]:
    rt = _rt()
    if rt.server:
        return rt.request("GET", _wb_path(scope, f"/review-runs/{report_id}"))
    return rt.local().workbench.review_v12(scope, rt.actor(), report_id)


def _review_report_id(payload: dict[str, Any], scope) -> str:
    direct = str(payload.get("report_id") or "")
    if direct:
        return direct
    result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    nested = str(result.get("report_id") or "")
    if nested:
        return nested
    subject = payload.get("subject") if isinstance(payload.get("subject"), dict) else {}
    subject_id = str(subject.get("id") or "")
    subject_type = str(subject.get("type") or "")
    if subject_id and (subject_type == "review_report" or subject_id.startswith("RPT-")):
        return subject_id
    zone_id = str(payload.get("zone_id") or "")
    prefix = "check:review:"
    if zone_id.startswith(prefix):
        return zone_id[len(prefix):]
    return ""


def _review_flags(report: dict[str, Any]) -> dict[str, Any]:
    from core.services.workbench.review_ops import review_warning_flags

    return review_warning_flags(report)


@review_app.command("report")
def review_report(report_id: str = typer.Option(..., "--report-id"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    payload = (rt.request("GET", _wb_path(scope, f"/review-runs/{report_id}")) if rt.server
               else rt.local().workbench.review_v12(scope, rt.actor(), report_id))
    _emit_payload(payload, read_only=True)


@review_app.command("resume")
def review_resume(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    report_id: str = typer.Option(..., "--report-id"),
    wait: bool = typer.Option(False, "--wait"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.wait = rt.wait or wait
    scope = rt.scope()
    report = (rt.request("GET", _wb_path(scope, f"/review-runs/{report_id}")) if rt.server
              else rt.local().workbench.review_v12(scope, rt.actor(), report_id))
    body = {"expected_report_revision": int(report.get("revision") or 1),
            "expected_task_id": str(report.get("task_id") or ""),
            "operation_key": rt.operation_key()}
    if rt.server:
        service = None
        payload = rt.request("POST", _wb_path(scope, f"/review-runs/{report_id}/resume"), json_body=body)
    else:
        from core.contracts.workbench_documents import ReviewResumeBody

        service = rt.local()
        payload = service.workbench.resume_review_v12(
            scope, rt.actor(), report_id, ReviewResumeBody.model_validate(body))
    payload = _resolve_task_payload(scope, payload, service=service, wait=rt.wait,
                                    default_timeout=900,
                                    promote_keys=("report_id", "revision"))
    _emit_payload(payload)


@review_app.command("export-checklist")
def review_export_checklist(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    report_id: str = typer.Option(..., "--report-id"),
    out: Path = typer.Option(..., "--out"),
    fmt: str = typer.Option("xlsx", "--format"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.out = out
    scope = rt.scope()
    report = (rt.request("GET", _wb_path(scope, f"/review-runs/{report_id}")) if rt.server
              else rt.local().workbench.review_v12(scope, rt.actor(), report_id))
    body = {"format": fmt, "expected_report_revision": int(report.get("revision") or 1),
            "operation_key": rt.operation_key()}
    if rt.server:
        payload = rt.request("POST", _wb_path(scope, f"/review-runs/{report_id}/exports"), json_body=body)
        data, artifact_id = _server_export_bytes(scope, payload)
    else:
        service = rt.local()
        payload = service.workbench.export_review_checklist(
            scope, rt.actor(), report_id, ReviewChecklistExportBody.model_validate(body))
        data, artifact_id = _local_export_bytes(service, scope, payload)
    _emit_payload(_write_export(data, artifact_id))


@review_app.command("sanitize-docx")
def review_sanitize_docx(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    report_id: str = typer.Option(..., "--report-id"),
    out: Path = typer.Option(..., "--out"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.out = out
    scope = rt.scope()
    report = (rt.request("GET", _wb_path(scope, f"/review-runs/{report_id}")) if rt.server
              else rt.local().workbench.review_v12(scope, rt.actor(), report_id))
    refs = report.get("input_refs") or report.get("target_files") or []
    source_ref = next((item.get("source_ref") for item in refs if item.get("source_ref")), None)
    if not source_ref:
        raise CliError("体检报告没有可脱敏的源文件", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    body = {"source_ref": source_ref, "expected_report_revision": int(report.get("revision") or 1),
            "operation_key": rt.operation_key()}
    if rt.server:
        payload = rt.request("POST", _wb_path(scope, f"/review-runs/{report_id}/sanitized-copies"),
                             json_body=body)
        data, artifact_id = _server_export_bytes(scope, payload)
    else:
        service = rt.local()
        payload = service.workbench.sanitize_review_docx(
            scope, rt.actor(), report_id, ReviewSanitizeBody.model_validate(body))
        data, artifact_id = _local_export_bytes(service, scope, payload)
    _emit_payload(_write_export(data, artifact_id))



@review_app.command("fresh-check")
@guard_command
def review_fresh_check(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    scope_kind: str = typer.Option("chapter", "--scope"),
    module: str | None = typer.Option(None, "--module", "--module-id"),
    file: Path | None = typer.Option(None, "--file"),
    max_rounds: int = typer.Option(2, "--max-rounds"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    if max_rounds < 1 or max_rounds > 2:
        raise CliError("--max-rounds 仅允许 1 或 2", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    rt = _rt()
    scope = rt.scope(project, lot)
    if rt.server:
        raise CliError("review fresh-check 仅支持 --root 本地模式", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT)
    payload = rt.local().workbench.run_fresh_check(
        scope, rt.actor(), review_scope=scope_kind, module_id=module,
        file_path=file, max_rounds=max_rounds)
    _emit_payload(payload)
def _review_agent_prepare(kind: str, file: Path, project: str | None, lot: str | None) -> None:
    rt = _rt()
    rt.project_id, rt.lot_id = project, lot
    if rt.server:
        raise CliError(f"{kind} 仅支持 --root 本地模式", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    from core.services.workbench.agent_work import prepare_work
    from interfaces.cli.envelope import dry_run_enabled
    out = prepare_work(rt.root, rt.scope(), rt.actor(), engine=rt.engine, kind=kind, file=file,
                       idempotency_key=rt.idempotency_key, dry_run=dry_run_enabled())
    if rt.out is not None and out.get("packet") is not None:
        if dry_run_enabled():
            out["out_planned"] = str(rt.out)
        else:
            out["out_file"] = atomic_write(rt.out, (json.dumps(out["packet"], ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    _emit_payload(out)


@review_app.command("blind")
@guard_command(dry_run_plan=False)
def review_blind(file: Path = typer.Option(..., "--file", help="盲审规格 JSON 或待审终稿 .docx"),
                 project: str | None = typer.Option(None, "--project", "-p"),
                 lot: str | None = typer.Option(None, "--lot", "-l")) -> None:
    _review_agent_prepare("review.blind", file, project, lot)


@review_app.command("recheck")
@guard_command(dry_run_plan=False)
def review_recheck(file: Path = typer.Option(..., "--file", help="复审规格 JSON（含 prev_findings 与修订稿）"),
                   project: str | None = typer.Option(None, "--project", "-p"),
                   lot: str | None = typer.Option(None, "--lot", "-l")) -> None:
    _review_agent_prepare("review.recheck", file, project, lot)


@review_app.command("scoped-audit")
def review_scoped_audit(
    bid_docx: Path = typer.Option(..., "--bid-docx", help="技术稿 .docx 路径（严格只读 0-LLM）"),
    commercial_docx: Path | None = typer.Option(None, "--commercial-docx", help="商务稿 .docx（跨文件对账）"),
    deviation_xlsx: Path | None = typer.Option(None, "--deviation-xlsx", help="偏离表 .xlsx（跨文件对账）"),
    contracts_json: Path | None = typer.Option(None, "--contracts-json", help="合同业绩清单 .json"),
    prev_findings: Path | None = typer.Option(None, "--prev-findings", help="上轮问题清单 .json（六态复审）"),
    include_chapters: list[str] = typer.Option([], "--include-chapters", help="仅审章节，可逗号分隔或重复传"),
    exclude_vendors: list[str] = typer.Option([], "--exclude-vendors", help="排除厂商并记入未审范围，可逗号分隔或重复传"),
    only_disqualifiers: bool = typer.Option(False, "--only-disqualifiers", help="仅输出废标红线项"),
    has_tender_basis: bool = typer.Option(True, "--has-tender-basis/--no-tender-basis", help="是否具备招标依据"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    from core.services.workbench.review_ops import scoped_audit
    payload = scoped_audit(bid_docx, commercial_docx=commercial_docx, deviation_xlsx=deviation_xlsx,
                           contracts_json=contracts_json, prev_findings=prev_findings,
                           include_chapters=include_chapters, exclude_vendors=exclude_vendors,
                           only_disqualifiers=only_disqualifiers, has_tender_basis=has_tender_basis)
    _emit_payload(payload, read_only=True)


@review_app.command("diff")
def review_diff(
    old_docx: Path = typer.Option(..., "--old", help="旧稿 .docx 路径（只读）"),
    new_docx: Path = typer.Option(..., "--new", help="新稿 .docx 路径（只读）"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    from core.services.workbench.review_ops import diff_docx
    _emit_payload(diff_docx(old_docx, new_docx), read_only=True)
