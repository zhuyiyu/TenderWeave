"""Tender intake, view, patch and timeline commands for the workbench CLI."""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import typer

from core.contracts.tender_dto import TenderFieldPatchBody
from interfaces.cli.client import EXIT_INPUT, CliError, note_progress

from .apps import tender_app
from .transport import (
    _TERMINAL_STATES, _dry_run, _emit_payload, _local_task_view, _read_file, _resolve_task_payload, _rt,
    _wait_local_task, _wb_path,
)

@tender_app.command("ingest")
def tender_ingest(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    file: list[Path] = typer.Option(..., "--file", help="招标文件，可重复"),
    kind: str = typer.Option("procurement", "--kind"),
    expected_baseline_revision: int | None = typer.Option(None, "--expected-baseline-revision"),
    wait: bool = typer.Option(False, "--wait"),
    timeout: int = typer.Option(1800, "--timeout", help="等待任务上限（秒）"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.wait = rt.wait or wait
    scope = rt.scope()
    if kind not in {"procurement", "addendum"}:
        raise CliError("kind 仅支持 procurement / addendum", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    for item in file:
        if item.is_file() and item.stat().st_size == 0:
            raise CliError("招标文件为 0 字节空文件，不可作为招标依据，请重新上传有效文件", code="EMPTY_TENDER_FILE",
                           exit_code=EXIT_INPUT, details={"field": "file", "path": str(item), "quality_gate": "warn"})
    if rt.server:
        baseline = expected_baseline_revision
        if baseline is None:
            view = rt.request("GET", _wb_path(scope, "/tender"), params={"limit": 1})
            baseline = int(view.get("baseline_revision") or 0)
        promote = ("checkpoint_id", "source_ref", "source_doc_id", "batches",
                   "completed_batches", "total_batches", "cumulative_calls", "anomalies")
        base_op_key = rt.operation_key()
        multi = len(file) > 1
        resolved = []
        for index, item in enumerate(file):
            name, data = _read_file(item)
            op_key = f"{base_op_key}-{index}" if multi else base_op_key
            receipt = rt.upload(
                "POST", _wb_path(scope, "/tender/sources"),
                files=[("file", (name, data, "application/octet-stream"))],
                data={"kind": kind, "expected_baseline_revision": str(baseline),
                      "operation_key": op_key,
                      "bypass_cache": "true" if rt.bypass_cache else "false"},
            )
            resolved_item = _resolve_task_payload(
                scope, receipt, service=None, wait=rt.wait,
                default_timeout=max(1, timeout), promote_keys=promote)
            resolved.append(resolved_item)
            if (multi and index + 1 < len(file)
                    and (rt.wait or str(resolved_item.get("state") or "") in _TERMINAL_STATES)):
                view = rt.request("GET", _wb_path(scope, "/tender"), params={"limit": 1})
                baseline = int(view.get("baseline_revision") or baseline)
        if len(resolved) == 1:
            payload: dict[str, Any] = resolved[0]
        else:
            payload = {"receipts": resolved}
            for key in ("batches", "completed_batches", "total_batches", "cumulative_calls"):
                payload[key] = sum(int(item.get(key) or 0) for item in resolved
                                   if isinstance(item, Mapping))
        _emit_payload(payload)
        return
    service = rt.local()
    baseline = expected_baseline_revision
    if baseline is None:
        baseline = int(service.workbench.tender_view(scope, rt.actor()).get("baseline_revision") or 0)
    results = []
    for item in file:
        name, data = _read_file(item)
        results.append(service.workbench.ingest_tender(
            scope, rt.actor(), filename=name, data=data, kind=kind,
            expected_baseline_revision=baseline, operation_key=f"{rt.operation_key()}-{len(results)}",
            allow_rule_fallback=False, companion=None, bypass_cache=rt.bypass_cache,
        ))
        baseline = int(service.workbench.tender_view(scope, rt.actor()).get("baseline_revision") or baseline)
    if rt.wait:
        enriched = []
        for item in results:
            task_id = str(item.get("task_id") or "")
            if not task_id:
                enriched.append(item)
                continue
            task = _local_task_view(service, scope, task_id)
            if str(task.get("state") or "") not in _TERMINAL_STATES:
                task = _wait_local_task(service, scope, task_id,
                                        default_timeout=max(1, timeout))
            enriched.append(task)
        results = enriched
    promote = ("checkpoint_id", "source_ref", "source_doc_id", "batches",
               "completed_batches", "total_batches", "cumulative_calls", "anomalies")
    if len(results) == 1:
        payload = _resolve_task_payload(scope, results[0], service=service, wait=False,
                                        promote_keys=promote)
    else:
        resolved = [_resolve_task_payload(scope, item, service=service, wait=False,
                                          promote_keys=promote) for item in results]
        payload = {"receipts": resolved}
        for key in ("batches", "completed_batches", "total_batches", "cumulative_calls"):
            payload[key] = sum(int(item.get(key) or 0) for item in resolved
                               if isinstance(item, Mapping))
    _emit_payload(payload)


@tender_app.command("list")
def tender_list(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    tender_view(project, lot)


@tender_app.command("view")
def tender_view(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if rt.server:
        payload = rt.request("GET", _wb_path(scope, "/tender"))
        if not isinstance(payload.get("coverage_summary"), dict):
            from core.services.workbench.tender.view_and_patch import compute_coverage_summary
            payload = {**payload, "coverage_summary": compute_coverage_summary(payload.get("chapter_map") or [], payload.get("anomalies") or [])}
    else:
        payload = rt.local().workbench.tender_view(scope, rt.actor())
    items = payload.get("items") if isinstance(payload.get("items"), list) else []
    chapters = payload.get("chapter_map") if isinstance(payload.get("chapter_map"), list) else []
    dc = payload.get("domain_counts") if isinstance(payload.get("domain_counts"), dict) else {}
    req_total = int(dc.get("all", len(items)) or 0)
    if req_total == 0 or not chapters:
        payload = dict(payload)
        anomalies = list(payload.get("anomalies") or [])
        anomalies.append({
            "code": "TENDER_EMPTY_BASIS", "severity": "warning",
            "evidence": f"当前标段 {req_total} 条款 / {len(chapters)} 章节，空产物不可视为通过",
        })
        actions = list(payload.get("next_actions") or [])
        from core.services.outbound_http import active_engine
        actions.insert(0, {
            "action": "work_prepare" if active_engine() == "agent" else "tender_ingest",
            "command": (f"tw --root {rt.root} --json work prepare -p {scope.project_id} -l {scope.lot_id} --kind tender.extract --file <招标文件.docx>"
                        if active_engine() == "agent" else "tw --json tender ingest -p <PRJ> -l <LOT> --file <招标文件> --kind procurement --wait"),
            "reason": "查出 0 条款/0 章节；零 API 模式请用 work 任务包拆标" if active_engine() == "agent" else "查出 0 条款/0 章节，请先执行 tender ingest 拆标后再查看",
        })
        payload.update({"quality_gate": "warn", "anomalies": anomalies, "next_actions": actions})
    _emit_payload(payload, read_only=True)


@tender_app.command("intake")
def tender_intake(
    directory: Path = typer.Option(..., "--dir", help="待识别招标资料目录（严格只读，0-LLM）"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    from core.services.workbench.tender.intake import scan_tender_directory
    try:
        payload = scan_tender_directory(str(directory))
    except PermissionError as exc:
        warnings = [f"目录或文件权限受限不可读：{exc.filename or directory}"]
        note_progress(warnings[0])
        raise CliError("；".join(warnings) + "，未识别到可读取标书文件", code="INTAKE_SCAN_WARNINGS", exit_code=EXIT_INPUT,
                       details={"dir": str(directory), "warnings": warnings, "reason": "permission_denied"}) from exc
    if not payload.get("sources"):
        warnings = [str(w) for w in (payload.get("warnings") or []) if str(w).strip()]
        if warnings:
            note_progress("扫描告警：" + "；".join(warnings))
            raise CliError(f"目录未识别到可读取的标书文件，存在扫描告警（非空目录）：{'；'.join(warnings)}",
                           code="INTAKE_SCAN_WARNINGS", exit_code=EXIT_INPUT,
                           details={"dir": str(directory), "warnings": warnings, "anomalies": payload.get("anomalies") or [],
                                    "skipped_symlinks": payload.get("skipped_symlinks") or [], "reason": "warnings"})
        raise CliError("目录为空或未找到可识别的标书文件（符号链接不计入）", code="EMPTY_INTAKE_DIRECTORY",
                       exit_code=EXIT_INPUT, details={"dir": str(directory), "skipped_symlinks": payload.get("skipped_symlinks") or []})
    # 严格只读：不调用 rt.local()，避免初始化/写入 --root 数据库或改动输入目录
    _emit_payload(payload, read_only=True)


def _find_server_requirement(rt, scope, req_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """按 next_cursor 全量分页查找条款，绝不因单页 200 条截断误判不存在。"""
    from core.errors import NotFoundError
    cursor, seen_cursors, pages = None, set(), 0
    while True:
        params: dict[str, Any] = {"limit": 200}
        if cursor:
            params["cursor"] = cursor
        view = rt.request("GET", _wb_path(scope, "/tender"), params=params)
        pages += 1
        for item in view.get("items") or []:
            if str(item.get("req_id")) == req_id:
                return view, item
        cursor = view.get("next_cursor")
        if not cursor:
            break
        if cursor in seen_cursors or pages >= 200:
            raise CliError("服务端条款分页游标异常或超过安全页数上限，拒绝按不完整结果判断",
                           code="PAGINATION_INVALID", exit_code=EXIT_INPUT)
        seen_cursors.add(str(cursor))
    raise NotFoundError("条款不存在", field="req_id")


def _server_patch_requirement(rt, scope, req_id: str, field_name: str, norm_value: Any, reason: str, expected_base: int | None, expected_rev: int | None) -> dict[str, Any]:
    from core.services.workbench.tender.view_and_patch import _DOMAIN_PATCH_FIELDS, requirement_patch_warnings
    view, item = _find_server_requirement(rt, scope, req_id)
    if field_name not in _DOMAIN_PATCH_FIELDS:
        raise CliError(f"字段 {field_name} 的 --server 在线纠正暂未开放，请使用 --root 本地模式",
                       code="FIELD_PATCH_ROOT_ONLY", exit_code=EXIT_INPUT, details={"field": field_name, "req_id": req_id})
    before_domain, before_quote = str(item.get("requirement_domain") or "technical"), str(item.get("source_quote") or "")
    body = {"expected_baseline_revision": int(expected_base if expected_base is not None else (view.get("baseline_revision") or 0)),
            "expected_revision": int(expected_rev if expected_rev is not None else int(item["revision"])), "operation_key": rt.operation_key(), "requirement_domain": str(norm_value), "reason": reason}
    try:
        resp = rt.request("PATCH", _wb_path(scope, f"/tender/requirements/{req_id}"), json_body=body)
    except CliError as exc:
        if exc.code == "HTTP_422" or (exc.code in {"INVALID_INPUT", "VALIDATION_ERROR"} and "reason" in str(exc.message)):
            raise CliError("服务端接口不支持持久化 --reason（已拒绝静默丢弃），请使用 --root 本地模式执行纠正",
                           code="REASON_PERSIST_UNSUPPORTED", exit_code=EXIT_INPUT, details={"req_id": req_id}) from exc
        raise
    _, after_item = _find_server_requirement(rt, scope, req_id)
    after_domain, updated_dev = str(after_item.get("requirement_domain") or norm_value), int(resp.get("updated_deviation_rows") or 0)
    return {"req_id": req_id, "field": field_name, "before": {field_name: before_domain}, "after": {field_name: after_domain},
            "revision": int(after_item.get("revision") or body["expected_revision"]),
            "source_quote_" + "pre" + "served": str(after_item.get("source_quote") or "") == before_quote,
            "affected_deviation_rows": updated_dev, "stale_count": updated_dev,
            "warnings": requirement_patch_warnings(field_name, norm_value, level=str(item.get("requirement_level") or "normal"), marker=item.get("original_marker"), quote=before_quote),
            "reason": reason, "baseline_revision": int(resp.get("baseline_revision") or view.get("baseline_revision") or 0),
            "deviation_revision": int(resp.get("deviation_revision") or 0),
            "updated_requirements": 1 if before_domain != after_domain else 0, "updated_deviation_rows": updated_dev}


@tender_app.command("patch")
def tender_patch(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    req_id: str | None = typer.Option(None, "--req-id", help="条款编号；merge 可用逗号分隔多个"),
    field: str | None = typer.Option(None, "--field"),
    value: str | None = typer.Option(None, "--value"),
    reason: str = typer.Option(..., "--reason"),
    action: str = typer.Option("modify", "--action", "--op", help="modify/add/split/merge"),
    quote: str | None = typer.Option(None, "--quote", "--source-quote", help="原文引文（add 必填；split/merge 可选）"),
    title: str | None = typer.Option(None, "--title"),
    domain: str | None = typer.Option(None, "--domain"),
    level: str | None = typer.Option(None, "--level"),
    clause_label: str | None = typer.Option(None, "--clause-label"),
    items_json: str | None = typer.Option(None, "--items-json", help="split 多条目 JSON 数组（或 @文件路径）"),
    input_file: Path | None = typer.Option(None, "--input", "--file", help="结构动作 JSON 规格文件（可选）"),
    expected_baseline_revision: int | None = typer.Option(None, "--expected-baseline-revision"),
    expected_revision: int | None = typer.Option(None, "--expected-revision"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    from core.services.workbench.tender.view_and_patch import _ACTION_ALIAS, normalize_requirement_patch
    action_norm = _ACTION_ALIAS.get(str(action or "modify").strip().lower(), str(action or "modify").strip().lower())
    if action_norm not in {"modify", "add", "split", "merge"}:
        raise CliError("--action 仅支持 modify/add/split/merge", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    spec: dict[str, Any] = {}
    if input_file is not None:
        fp = input_file.expanduser()
        if fp.is_symlink() or not fp.is_file():
            raise CliError("--input 规格文件不存在或为符号链接", code="INVALID_INPUT", exit_code=EXIT_INPUT)
        try:
            loaded = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CliError("--input 规格文件不是合法 JSON", code="INVALID_INPUT", exit_code=EXIT_INPUT) from exc
        if not isinstance(loaded, dict):
            raise CliError("--input 规格文件顶层须为对象", code="INVALID_INPUT", exit_code=EXIT_INPUT)
        spec = loaded
    items: Any = spec.get("items", spec.get("values"))
    if items_json:
        raw_items = items_json.strip()
        candidate = Path(raw_items[1:] if raw_items.startswith("@") else raw_items).expanduser()
        if raw_items.startswith("@") or (not raw_items.startswith("[") and candidate.is_file()):
            try:
                items = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise CliError("--items-json 文件不是合法 JSON", code="INVALID_INPUT", exit_code=EXIT_INPUT) from exc
        else:
            try:
                items = json.loads(raw_items)
            except ValueError as exc:
                raise CliError("--items-json 不是合法 JSON", code="INVALID_INPUT", exit_code=EXIT_INPUT) from exc
    req_ids: list[str] = []
    raw_ids = spec.get("req_ids") if isinstance(spec.get("req_ids"), list) else None
    if raw_ids:
        req_ids = [str(x).strip() for x in raw_ids if str(x).strip()]
    elif req_id:
        req_ids = [x.strip() for x in re.split(r"[,，;；\s]+", req_id) if x.strip()]
    quote_val = quote if quote is not None else spec.get("source_quote", spec.get("quote"))
    domain_val = domain if domain is not None else spec.get("domain", spec.get("requirement_domain"))
    level_val = level if level is not None else spec.get("level", spec.get("requirement_level"))
    title_val = title if title is not None else spec.get("title")
    clause_val = clause_label if clause_label is not None else spec.get("clause_label")
    rt = _rt()
    rt.project_id, rt.lot_id = project, lot
    scope = rt.scope()
    if action_norm == "modify":
        if not req_id or len(req_ids) != 1:
            raise CliError("modify 需提供单个 --req-id", code="INVALID_INPUT", exit_code=EXIT_INPUT)
        field_name, norm_value, clean_reason = normalize_requirement_patch(field, value, reason)
        if rt.server:
            payload = _server_patch_requirement(rt, scope, req_id, field_name, norm_value, clean_reason, expected_baseline_revision, expected_revision)
        else:
            body = TenderFieldPatchBody(field=field_name, value=norm_value, reason=clean_reason, operation_key=rt.operation_key(),
                                        expected_baseline_revision=expected_baseline_revision, expected_revision=expected_revision,
                                        action="modify")
            payload = rt.local().workbench.patch_tender_requirement(scope, rt.actor(), req_id, body)
        _emit_payload(payload)
        return
    if rt.server:
        raise CliError("结构纠正（add/split/merge）仅支持 --root 本地模式", code="STRUCTURAL_PATCH_ROOT_ONLY", exit_code=EXIT_INPUT)
    clean_reason = str(reason or "").strip()
    if not clean_reason or len(clean_reason) > 500:
        raise CliError("人工纠正原因 --reason 不能为空且不超过 500 字", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    if action_norm == "split" and len(req_ids) != 1:
        raise CliError("split 需提供单个 --req-id", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    if action_norm == "merge" and len(req_ids) < 2:
        raise CliError("merge 需提供至少 2 个 --req-id（逗号分隔）或 --req-ids", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    if action_norm == "add" and not str(quote_val or "").strip():
        raise CliError("add 需提供 --quote/--source-quote 原文引文", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    body = TenderFieldPatchBody(
        reason=clean_reason, operation_key=rt.operation_key(),
        expected_baseline_revision=expected_baseline_revision, expected_revision=expected_revision,
        action=action_norm, source_quote=str(quote_val) if quote_val is not None else None,
        items=items if isinstance(items, list) else None, req_ids=req_ids if len(req_ids) > 1 else None,
        title=str(title_val) if title_val is not None else None,
        domain=str(domain_val) if domain_val is not None else None,
        level=str(level_val) if level_val is not None else None,
        clause_label=str(clause_val) if clause_val is not None else None,
    )
    payload = rt.local().workbench.patch_tender_requirement(scope, rt.actor(), req_ids[0] if req_ids else "", body)
    _emit_payload(payload)


@tender_app.command("timeline")
def tender_timeline(set_json: str | None = typer.Option(None, "--set-json"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if not set_json:
        payload = (rt.request("GET", _wb_path(scope, "/tender")) if rt.server
                   else rt.local().workbench.tender_view(scope, rt.actor()))
        _emit_payload(payload.get("timeline", {}))
        return
    try:
        changes = json.loads(set_json)
    except ValueError as exc:
        raise CliError("--set-json 必须是合法 JSON", code="INVALID_INPUT", exit_code=EXIT_INPUT) from exc
    body = {"expected_baseline_revision": 0, "operation_key": rt.operation_key(),
            "changes": changes, "clear_overrides": []}
    if rt.server:
        payload = rt.request("PATCH", _wb_path(scope, "/tender/timeline"), json_body=body)
    else:
        from core.contracts.workbench_documents import TimelineFieldsPatch, TimelinePatchBody

        payload = rt.local().workbench.patch_timeline(scope, rt.actor(), TimelinePatchBody(
            expected_baseline_revision=int(body["expected_baseline_revision"]),
            operation_key=str(body["operation_key"]),
            changes=TimelineFieldsPatch.model_validate(changes), clear_overrides=[],
        ))
    _emit_payload(payload)



def _read_external_pack(path: Path) -> Any:
    if not path.is_file():
        raise CliError("外部查证事实文件不存在", code="INVALID_INPUT", exit_code=EXIT_INPUT, details={"field": "input", "path": str(path)})
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise CliError("无法读取外部查证事实文件", code="INVALID_INPUT", exit_code=EXIT_INPUT, details={"field": "input", "reason": type(exc).__name__}) from exc
    except ValueError as exc:
        raise CliError("外部查证事实文件不是合法 JSON", code="INVALID_INPUT", exit_code=EXIT_INPUT, details={"field": "input"}) from exc


def _external_compare_payload(report: Mapping[str, Any], scope: Any) -> dict[str, Any]:
    accepted = bool(report.get("accepted"))
    exit_code = int(report.get("recommended_exit_code") or (0 if accepted else 2))
    payload: dict[str, Any] = {
        "accepted": accepted, "dry_run": bool(report.get("dry_run")), "receipt_version": int(report.get("receipt_version") or 1),
        "baseline_revision": report.get("baseline_revision"), "current_baseline_revision": report.get("current_baseline_revision"),
        "has_conflicts": bool(report.get("has_conflicts")), "pending_verify_count": int(report.get("pending_verify_count") or 0),
        "summary": report.get("summary") or {"matched": 0, "conflict": 0, "not_found": 0, "undetermined": 0},
        "comparisons": report.get("comparisons") or [], "evidence_ids": report.get("evidence_ids") or [],
        "rejected_reasons": report.get("rejected_reasons") or [], "writes_performed": report.get("writes_performed") or [],
        "next_actions": report.get("next_actions") or [],
        "bound": {"project": scope.project_id, "lot": scope.lot_id, "baseline_revision": report.get("current_baseline_revision")},
    }
    if accepted and exit_code == 0:
        payload.update(ok=True, exit_code=0, quality_gate="pass")
    elif accepted:
        payload.update(ok=True, exit_code=5, quality_gate="warn")
    else:
        code = "BASELINE_MUTATION_FORBIDDEN" if exit_code == 3 else "INVALID_INPUT"
        reasons = [str(item) for item in (report.get("rejected_reasons") or [])]
        payload.update(ok=False, exit_code=exit_code, quality_gate="fail", code=code, error_code=code, message="；".join(reasons) or "外部查证比对被拒绝")
    return payload


@tender_app.command("compare-external")
def tender_compare_external(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    input_file: Path = typer.Option(..., "--input", help="外部查证事实 JSON 文件"),
    operation_key: str = typer.Option(..., "--operation-key", help="幂等操作编号"),
) -> None:
    rt = _rt()
    rt.project_id, rt.lot_id = project, lot
    scope = rt.scope()
    if rt.server:
        raise CliError("tender compare-external 仅支持 --root 本地模式（绝不联网）", code="LOCAL_ONLY", exit_code=EXIT_INPUT)
    raw_pack, dry_run = _read_external_pack(input_file), _dry_run()
    if dry_run:
        from core.services.core import CoreService

        service = CoreService(projects_root=rt.root)
    else:
        service = rt.local()
    report = service.workbench.compare_tender_external(scope, rt.actor(), pack=raw_pack, operation_key=operation_key, dry_run=dry_run)
    _emit_payload(_external_compare_payload(report, scope))


@tender_app.command("confirm-scope")
def tender_confirm_scope(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    scope: str = typer.Option("all", "--scope"),
    confirmed_by: str | None = typer.Option(None, "--confirmed-by"),
    table_kind: str = typer.Option("both", "--table-kind"),
    operation_key: str | None = typer.Option(None, "--operation-key"),
    status: bool = typer.Option(False, "--status"),
    confirmation_id: str | None = typer.Option(None, "--confirmation-id"),
) -> None:
    from core.models import ActorContext
    from core.services.workbench.deviation.confirmation import confirm_tender_scope, get_tender_scope_confirmation
    from core.services.workbench.repository import WorkbenchRepository

    rt = _rt()
    if rt.server:
        raise CliError("tender confirm-scope 仅支持 --root 本地模式", code="LOCAL_ONLY", exit_code=EXIT_INPUT)
    sc = rt.scope(project, lot)
    repo = WorkbenchRepository(rt.root)
    if status:
        payload = get_tender_scope_confirmation(repo, sc, rt.actor())
        by = confirmed_by
    else:
        by = (confirmed_by or "").strip()
        if not by or by == "local_user":
            raise CliError("范围确认须由具名自然人执行：请传 --confirmed-by <真实姓名/工号>（不可使用默认 local_user）",
                           code="CONFIRMATION_REQUIRED", exit_code=3)
        actor = ActorContext(operator=by, approver=by, actor_type="human", request_id="cli")
        rec = confirm_tender_scope(repo, sc, actor, {"scope": scope, "confirmed_by": by, "table_kind": table_kind,
                                                     "operation_key": operation_key or rt.operation_key()})
        payload = {**get_tender_scope_confirmation(repo, sc, actor), "just_confirmed": rec}
    rec = payload.get("confirmation") or {}
    cid = payload.get("confirmation_id")
    _emit_payload({
        **payload,
        "scope_credential": cid,
        "queried_confirmation_id": confirmation_id,
        "credential_match": (confirmation_id == cid) if confirmation_id else None,
        "requirement_digest": rec.get("requirement_digest"),
        "basis": {"baseline_revision": payload.get("baseline_revision"), "confirmed_baseline_revision": payload.get("confirmed_baseline_revision"),
                  "requirement_digest": rec.get("requirement_digest"), "req_count": len(rec.get("req_revs") or {})},
        "confirmed_by_name": by,
        "readback_command": f"tw --root {rt.root} --json tender confirm-scope -p {sc.project_id} -l {sc.lot_id} --status --confirmation-id {cid}",
    })
