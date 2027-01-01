"""Workbench draft CLI commands: drafting, P2P and write-back."""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import typer

from core.contracts.workbench_documents import ChapterApplyBody, ChapterDraftBody
from interfaces.cli.client import CliError, EXIT_INPUT
from interfaces.cli.workbench.apps import draft_app
from interfaces.cli.workbench.outline import _outline_revision
from interfaces.cli.workbench.transport import (
    _dry_run, _emit_payload, _read_file, _resolve_task_payload, _rt, _wb_path,
)

def _draft_body(module_id: str, *, mode: str, custom_prompt: str | None,
                length_chars: int | None = None,
                t_origin: str | None = None) -> dict[str, Any]:
    rt = _rt()
    scope = rt.scope()
    if rt.server:
        outline = rt.request("GET", _wb_path(scope, "/document-modules/outline"))
        catalog = rt.request("GET", _wb_path(scope, "/document-modules"))
        editor = rt.request("GET", _wb_path(scope, f"/editor/module/{module_id}"))
    else:
        service = rt.local()
        outline = service.workbench.outline_view(scope, rt.actor())
        catalog = service.workbench.modules(scope, rt.actor())
        editor = service.workbench.editor(scope, rt.actor(), "module", module_id)
    modules = catalog.get("items") or []
    module = next((item for item in modules if str(item.get("module_id")) == module_id), {})
    body: dict[str, Any] = {
        "expected_baseline_revision": int(outline.get("baseline_revision") or 0),
        "expected_outline_revision": _outline_revision(outline),
        "expected_module_revision": int(module.get("revision") or 1),
        "expected_document_revision": int(editor.get("revision") or 0),
        "operation_key": rt.operation_key(),
        "writing_mode": mode,
        "custom_prompt": custom_prompt,
    }
    if length_chars is not None:
        body["length_target"] = {"unit": "characters", "value": int(length_chars)}
    if t_origin is not None:
        body["t_origin"] = str(t_origin)
    return body


_CHAPTER_APPLY_FIELDS = (
    "accept_blocking_for_edit", "expected_baseline_revision", "expected_outline_revision",
    "expected_module_revision", "expected_document_revision", "operation_key", "confirmation",
)


def _chapter_apply_body(body: dict[str, Any]) -> dict[str, Any]:
    """Keep only fields ChapterApplyBody accepts (draft-only fields are illegal here)."""
    return {key: body[key] for key in _CHAPTER_APPLY_FIELDS if key in body}


def _validate_replace_reason(confirm_replace: bool, reason: str | None) -> str:
    if not confirm_replace:
        return ""
    value = str(reason or "").strip()
    if len(value) < 4:
        raise CliError("--confirm-replace 需要至少 4 个字符的 --reason",
                       code="INVALID_INPUT", exit_code=EXIT_INPUT)
    return value


def _challenge_from_error(exc: Exception) -> dict[str, Any]:
    details = getattr(exc, "details", None) or {}
    if not isinstance(details, dict):
        return {}
    challenge = details.get("challenge")
    if isinstance(challenge, dict):
        return challenge
    nested = details.get("details")
    if isinstance(nested, dict) and isinstance(nested.get("challenge"), dict):
        return nested["challenge"]
    return {}


def _apply_with_replace_confirm(
    submit: Callable[[dict[str, Any]], dict[str, Any]],
    *, body: dict[str, Any], confirm_replace: bool, reason: str | None,
) -> dict[str, Any]:
    try:
        return submit(body)
    except Exception as exc:
        from core.services.workbench.overrides import OverrideRequired

        if not isinstance(exc, (OverrideRequired, CliError)):
            raise
        if isinstance(exc, CliError) and exc.code != "OVERRIDE_CONFIRMATION_REQUIRED":
            raise
        if not confirm_replace:
            raise
        challenge = _challenge_from_error(exc)
        challenge_id = str(challenge.get("challenge_id") or "")
        risks = challenge.get("risks") or []
        valid_risks = (isinstance(risks, list) and bool(risks)
                       and all(isinstance(item, dict) and bool(item.get("code"))
                               for item in risks))
        risk_codes = {str(item.get("code") or "") for item in risks if isinstance(item, dict)} if valid_risks else set()
        risk_text = json.dumps(risks, ensure_ascii=False).lower() if valid_risks else ""
        allowed = bool(
            challenge.get("action") == "replace_ai_text"
            and challenge_id
            and valid_risks and risk_codes == {"REPLACE_AI_TEXT"}
            and not any(token in risk_text for token in ("drift", "阻断", "红线"))
        )
        if not allowed:
            raise
        note = _validate_replace_reason(True, reason)
        confirmed = {
            **body,
            "confirmation": {"challenge_id": challenge_id, "acknowledged": True,
                             "note": note},
        }
        return submit(confirmed)


@draft_app.command("chapter")
def draft_chapter(
    module_id: str = typer.Option(..., "--module"),
    mode: str = typer.Option("standard_prose", "--mode"),
    custom_prompt: str | None = typer.Option(None, "--custom-prompt"),
    length_chars: int | None = typer.Option(None, "--length-chars"),
    t_origin: str | None = typer.Option(None, "--t-origin"),
    apply: bool = typer.Option(False, "--apply"),
    wait: bool = typer.Option(False, "--wait"),
    confirm_replace: bool = typer.Option(False, "--confirm-replace"),
    reason: str | None = typer.Option(None, "--reason"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    from interfaces.cli import commands_workbench as _facade

    _facade._run_draft(module_id, mode=mode, custom_prompt=custom_prompt, apply=apply, wait=wait,
                       confirm_replace=confirm_replace, reason=reason, project=project, lot=lot,
                       length_chars=length_chars, t_origin=t_origin)


@draft_app.command("p2p")
def draft_p2p(
    source_docx: Path = typer.Option(..., "--source-docx", help="原章/原表 Word 路径（必填，严格只读不覆盖）"),
    responses: Path = typer.Option(..., "--responses", help="点对点应答 JSON 路径（必填，含 paragraphs/tables）"),
    out: Path = typer.Option(..., "--out", help="输出 .docx 路径（必填，不得与 source-docx 相同）"),
    bidder_role: str | None = typer.Option(None, "--bidder-role", help="应答主体 bidder 或 tenderer；存在角色歧义时必填"),
    table_mode: str | None = typer.Option(None, "--table-mode", help="表格应答模式 row_by_row 或 table_end（默认 row_by_row）"),
    force_row_by_row: bool = typer.Option(False, "--force-row-by-row", help="招标强制逐行应答时置 True（与 table_end 互斥）"),
    project: str = typer.Option(..., "--project", "-p", help="项目编号（必填，如 PRJ-X；须已建项目并完成拆标范围确认）"),
    lot: str = typer.Option("LOT-01", "--lot", "-l", help="标包编号（默认 LOT-01；多标包请显式传 -l，如 LOT-01）"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    rt = _rt()
    rt.project_id, rt.lot_id = project, lot
    scope = rt.scope()
    if rt.server:
        raise CliError("draft p2p 当前仅支持 --root 本地模式", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    if _dry_run():
        _emit_payload({"ok": True, "dry_run": True, "planned_changes": [{"action": "draft.p2p", "out": str(out)}]})
        return
    payload = rt.local().workbench.export_chapter_p2p(scope, rt.actor(), {
        "source_docx": str(source_docx), "responses": str(responses), "out": str(out),
        "bidder_role": bidder_role, "table_mode": table_mode, "force_row_by_row": bool(force_row_by_row)})
    _emit_payload(payload)


@draft_app.command("commercial")
def draft_commercial(
    module_id: str = typer.Option(..., "--module"),
    custom_prompt: str | None = typer.Option(None, "--custom-prompt"),
    length_chars: int | None = typer.Option(None, "--length-chars"),
    t_origin: str | None = typer.Option(None, "--t-origin"),
    apply: bool = typer.Option(False, "--apply"),
    wait: bool = typer.Option(False, "--wait"),
    confirm_replace: bool = typer.Option(False, "--confirm-replace"),
    reason: str | None = typer.Option(None, "--reason"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    from interfaces.cli import commands_workbench as _facade

    _facade._run_draft(module_id, mode="commercial_draft", custom_prompt=custom_prompt, apply=apply, wait=wait,
                       confirm_replace=confirm_replace, reason=reason, project=project, lot=lot,
                       length_chars=length_chars, t_origin=t_origin)


def _run_draft(module_id: str, *, mode: str, custom_prompt: str | None, apply: bool, wait: bool,
               confirm_replace: bool = False, reason: str | None = None,
               project: str | None = None, lot: str | None = None,
               length_chars: int | None = None, t_origin: str | None = None) -> None:
    reason_value = _validate_replace_reason(confirm_replace, reason)
    rt = _rt()
    if project is not None:
        rt.project_id = project
    if lot is not None:
        rt.lot_id = lot
    rt.wait = rt.wait or wait or apply
    scope = rt.scope()
    body = _draft_body(module_id, mode=mode, custom_prompt=custom_prompt,
                       length_chars=length_chars, t_origin=t_origin)
    if rt.server:
        service = None
        payload = rt.request("POST", _wb_path(scope, f"/document-modules/{module_id}/drafts"),
                             json_body=body)
        payload = _resolve_task_payload(scope, payload, service=service, wait=rt.wait,
                                        default_timeout=600)
        task_id = str(payload.get("task_id") or "")
        if apply:
            task_id = task_id or str(payload.get("task_id") or "")
            if not task_id:
                raise CliError("草拟任务未返回 task_id", code="INVALID_RESPONSE", exit_code=1)
            apply_body = _chapter_apply_body({**body, "accept_blocking_for_edit": False})
            apply_body["operation_key"] = f"{body['operation_key']}-apply"
            payload = _apply_with_replace_confirm(
                lambda candidate: rt.request(
                    "POST", _wb_path(scope, f"/document-modules/{module_id}/drafts/{task_id}/apply"),
                    json_body=candidate),
                body=apply_body, confirm_replace=confirm_replace, reason=reason_value,
            )
    else:
        service = rt.local()
        payload = service.workbench.draft_chapter(
            scope, rt.actor(), module_id, ChapterDraftBody.model_validate(body))
        payload = _resolve_task_payload(scope, payload, service=service, wait=rt.wait,
                                        default_timeout=600)
        task_id = str(payload.get("task_id") or "")
        if apply:
            if not task_id:
                raise CliError("草拟任务未返回 task_id", code="INVALID_RESPONSE", exit_code=1)
            apply_body = _chapter_apply_body({**body, "accept_blocking_for_edit": False})
            apply_body["operation_key"] = f"{body['operation_key']}-apply"
            payload = _apply_with_replace_confirm(
                lambda candidate: service.workbench.apply_chapter(
                    scope, rt.actor(), module_id, task_id,
                    ChapterApplyBody.model_validate(candidate)),
                body=apply_body, confirm_replace=confirm_replace, reason=reason_value,
            )
    _emit_payload(payload)


@draft_app.command("import-edited")
def draft_import_edited(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    module: str = typer.Option(..., "--module", "--module-id"),
    file: Path = typer.Option(..., "--file"),
    lock_module: bool = typer.Option(False, "--lock-module"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if rt.server:
        raise CliError("draft import-edited 仅支持 --root 本地模式", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT)
    if _dry_run():
        _emit_payload({"ok": True, "dry_run": True, "planned_changes": [{
            "action": "draft.import_edited", "module_id": module, "file": str(file),
            "lock_module": lock_module}]})
        return
    from core.services.workbench.deviation.confirmation import require_answer_write_confirmation
    from core.services.workbench.slice3.agent import human_gate_actor
    service = rt.local()
    actor = human_gate_actor(service.workbench.repo, scope, rt.actor())
    require_answer_write_confirmation(service.workbench.repo, scope, actor)
    filename, data = _read_file(file)
    payload = service.workbench.import_edited_module(
        scope, actor, module, filename=filename, data=data, lock_module=lock_module)
    _emit_payload(payload)


@draft_app.command("rewrite")
def draft_rewrite(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    module_id: str = typer.Option(..., "--module"),
    block_id: str = typer.Option(..., "--block-id"),
    mode: str = typer.Option("de_fluff", "--mode"),
    custom_instruction: str | None = typer.Option(None, "--custom-instruction"),
    apply: bool = typer.Option(False, "--apply"),
    wait: bool = typer.Option(False, "--wait"),
    confirm_replace: bool = typer.Option(False, "--confirm-replace"),
    reason: str | None = typer.Option(None, "--reason"),
) -> None:
    reason_value = _validate_replace_reason(confirm_replace, reason)
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.wait = rt.wait or wait or apply
    scope = rt.scope()
    editor = (rt.request("GET", _wb_path(scope, f"/editor/module/{module_id}")) if rt.server
              else rt.local().workbench.editor(scope, rt.actor(), "module", module_id))
    block = next((item for item in editor.get("blocks") or []
                  if str(item.get("block_id")) == block_id), None)
    if block is None:
        raise CliError("章节块不存在", code="NOT_FOUND", exit_code=EXIT_INPUT,
                       details={"block_id": block_id})
    text = str(block.get("text") or "")
    body = {"expected_revision": int(editor.get("revision") or 1),
            "operation_key": rt.operation_key(), "rewrite_mode": mode,
            "selection": {"segments": [{"block_id": block_id, "start": 0, "end": len(text),
                                        "expected_text": text}]}}
    if custom_instruction is not None:
        body["custom_instruction"] = custom_instruction
    if rt.server:
        service = None
        payload = rt.request(
            "POST", _wb_path(scope, f"/editor/module/{module_id}/rewrite-suggestions"), json_body=body)
        payload = _resolve_task_payload(scope, payload, service=service, wait=rt.wait,
                                        default_timeout=600)
        if apply:
            suggestion_id, document_revision = _extract_rewrite_suggestion(payload)
            if not suggestion_id:
                raise CliError("改写任务未返回 suggestion_id", code="INVALID_RESPONSE", exit_code=1)
            apply_body = {"expected_revision": int(document_revision or body["expected_revision"]),
                          "operation_key": f"{body['operation_key']}-apply"}
            payload = _apply_with_replace_confirm(
                lambda candidate: rt.request(
                    "POST", _wb_path(scope,
                                     f"/editor/module/{module_id}/rewrite-suggestions/{suggestion_id}/apply"),
                    json_body=candidate),
                body=apply_body, confirm_replace=confirm_replace, reason=reason_value,
            )
    else:
        from core.contracts.workbench_documents import RewriteApplyBody, RewriteBody

        service = rt.local()
        payload = service.workbench.suggest_rewrite(
            scope, rt.actor(), "module", module_id, RewriteBody.model_validate(body))
        payload = _resolve_task_payload(scope, payload, service=service, wait=rt.wait,
                                        default_timeout=600)
        if apply:
            suggestion_id, document_revision = _extract_rewrite_suggestion(payload)
            if not suggestion_id:
                raise CliError("改写任务未返回 suggestion_id", code="INVALID_RESPONSE", exit_code=1)
            apply_body = {"expected_revision": int(document_revision or body["expected_revision"]),
                          "operation_key": f"{body['operation_key']}-apply"}
            payload = _apply_with_replace_confirm(
                lambda candidate: service.workbench.apply_rewrite(
                    scope, rt.actor(), "module", module_id, suggestion_id,
                    RewriteApplyBody.model_validate(candidate)),
                body=apply_body, confirm_replace=confirm_replace, reason=reason_value,
            )
    _emit_payload(payload)


def _extract_rewrite_suggestion(payload: Mapping[str, Any]) -> tuple[str, int | None]:
    result = payload.get("result") if isinstance(payload.get("result"), Mapping) else {}
    for source in (payload, result):
        suggestion_id = str(source.get("suggestion_id") or "")
        if suggestion_id:
            revision = source.get("document_revision")
            try:
                document_revision = int(revision) if revision is not None else None
            except (TypeError, ValueError):
                document_revision = None
            return suggestion_id, document_revision
    return "", None


@draft_app.command("apply")
def draft_apply(
    module: str = typer.Option(..., "--module", "--module-id"), task: str = typer.Option(..., "--task", "--task-id"),
    confirm_replace: bool = typer.Option(False, "--confirm-replace"), reason: str | None = typer.Option(None, "--reason"),
    project: str | None = typer.Option(None, "--project", "-p"), lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    reason_value = _validate_replace_reason(confirm_replace, reason)
    rt = _rt()
    rt.project_id, rt.lot_id = project, lot
    scope = rt.scope()
    if rt.server:
        raise CliError("draft apply 仅支持 --root 本地模式", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    from core.contracts.workbench_gaps import GapSyncBody
    from core.services.workbench.slice3.agent import human_gate_actor
    service = rt.local()
    actor = human_gate_actor(service.workbench.repo, scope, rt.actor())
    task_view = service.workbench.get_task(scope, actor, task)
    cand = ((task_view.get("result") or {}).get("chapter_candidate") if isinstance(task_view.get("result"), dict) else None) or {}
    if not isinstance(cand, dict) or not cand:
        raise CliError("任务未包含可采纳的章节候选", code="NOT_FOUND", exit_code=EXIT_INPUT)
    body = {"accept_blocking_for_edit": False, "expected_baseline_revision": int(cand.get("baseline_revision") or 0), "expected_outline_revision": int(cand.get("outline_revision") or 0), "expected_module_revision": int(cand.get("module_revision") or 1), "expected_document_revision": int(cand.get("document_revision") or 0), "operation_key": rt.operation_key()}
    payload = _apply_with_replace_confirm(lambda candidate: service.workbench.apply_chapter(scope, actor, module, task, ChapterApplyBody.model_validate(candidate)), body=body, confirm_replace=confirm_replace, reason=reason_value)
    gaps = service.workbench.sync_gaps(scope, actor, GapSyncBody.model_validate({"operation_key": f"{body['operation_key']}-gaps", "module_ids": [module]}))
    _emit_payload({**payload, "task_id": task, "module_id": module, "gaps_sync": gaps})


@draft_app.command("show")
def draft_show(module_id: str = typer.Option(..., "--module"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    payload = (rt.request("GET", _wb_path(scope, f"/editor/module/{module_id}")) if rt.server
               else rt.local().workbench.editor(scope, rt.actor(), "module", module_id))
    _emit_payload(payload)


# Imported after drafting commands so legacy draft subcommand order stays intact.
from interfaces.cli.workbench.draft_delivery import (  # noqa: E402
    draft_assemble as draft_assemble, draft_audit_rubric as draft_audit_rubric,
    draft_export_chapter as draft_export_chapter, draft_pdf_book as draft_pdf_book,
    draft_replace_chapter as draft_replace_chapter, draft_tech_proof as draft_tech_proof,
    draft_verify as draft_verify,
)
