"""Workbench draft delivery CLI commands: verification, chapter export and proof."""
from __future__ import annotations

from pathlib import Path

import typer

from interfaces.cli.client import CliError, EXIT_INPUT, guard_command
from interfaces.cli.workbench.apps import draft_app
from interfaces.cli.workbench.transport import _emit_payload, _rt

def _require_local_only(rt, name: str) -> None:
    """Offline file commands must never silently write locally in --server mode."""
    if rt.server:
        raise CliError(f"draft {name} 为离线文件命令，仅支持 --root 本地模式；--server 不落盘本地文件",
                       code="INVALID_INPUT", exit_code=EXIT_INPUT)

@draft_app.command("verify")
@guard_command
def draft_verify(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    module: str | None = typer.Option(None, "--module", "--module-id"),
    file: Path | None = typer.Option(None, "--file"),
    profile: str = typer.Option("working", "--profile"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    rt = _rt()
    scope = rt.scope(project, lot)
    _require_local_only(rt, "verify")
    _emit_payload(rt.local().workbench.verify_draft(
        scope, rt.actor(), module_id=module, file_path=file, profile=profile))


@draft_app.command("audit-rubric")
@guard_command
def draft_audit_rubric(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    module: str | None = typer.Option(None, "--module", "--module-id"),
    all_core: bool = typer.Option(False, "--all-core"),
    max_rounds: int = typer.Option(2, "--max-rounds"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    if max_rounds < 1 or max_rounds > 2:
        raise CliError("--max-rounds 仅允许 1 或 2", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    if not module and not all_core:
        raise CliError("请指定 --module 或 --all-core", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    rt = _rt()
    scope = rt.scope(project, lot)
    _require_local_only(rt, "audit-rubric")
    service = rt.local().workbench
    if module and not all_core:
        payload = service.audit_rubric_module(scope, rt.actor(), module, max_rounds=max_rounds,
                                              operation_key=rt.operation_key())
    else:
        ids = [module] if module else None
        payload = service.audit_rubric_core(scope, rt.actor(), module_ids=ids, max_rounds=max_rounds)
    _emit_payload(payload)


@draft_app.command("export-chapter")
@guard_command
def draft_export_chapter(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    module: str = typer.Option(..., "--module", "--module-id"),
    force_locked: bool = typer.Option(False, "--force-locked"),
) -> None:
    rt = _rt()
    scope = rt.scope(project, lot)
    _require_local_only(rt, "export-chapter")
    _emit_payload(rt.local().workbench.export_chapter_docx(
        scope, rt.actor(), module_id=module, force_locked=force_locked))


@draft_app.command("replace-chapter")
@guard_command
def draft_replace_chapter(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    module: str = typer.Option(..., "--module", "--module-id"),
    file: Path = typer.Option(..., "--file"),
) -> None:
    rt = _rt()
    scope = rt.scope(project, lot)
    _require_local_only(rt, "replace-chapter")
    _emit_payload(rt.local().workbench.replace_chapter_docx(
        scope, rt.actor(), module_id=module, file_path=file))


@draft_app.command("assemble")
@guard_command
def draft_assemble(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    modules: str | None = typer.Option(None, "--modules"),
    out: Path | None = typer.Option(None, "--out"),
    no_toc: bool = typer.Option(False, "--no-toc"),
    visual_qa: bool = typer.Option(False, "--visual-qa"),
    overwrite: bool = typer.Option(False, "--overwrite"),
) -> None:
    rt = _rt()
    scope = rt.scope(project, lot)
    _require_local_only(rt, "assemble")
    ids = [item.strip() for item in (modules or "").split(",") if item.strip()] or None
    payload = rt.local().workbench.assemble_docx(
        scope, rt.actor(), module_ids=ids, out_path=out, include_toc=not no_toc,
        visual_qa=visual_qa, overwrite=overwrite, allow_arbitrary_out_path=True)
    _emit_payload(payload)


@draft_app.command("pdf-book")
@guard_command
def draft_pdf_book(
    inputs_json: Path = typer.Option(..., "--inputs-json", help="PDF 清单 JSON 路径"),
    out: Path = typer.Option(..., "--out", help="输出 .docx 路径"),
    chapter: str | None = typer.Option(None, "--chapter", help="章节标题"),
    dpi: int = typer.Option(200, "--dpi", help="渲染 DPI（默认 200，验收 300；宽页面自动降 DPI）"),
    max_pages_warn: int = typer.Option(20, "--max-pages-warn", help="单份 PDF 未摘页告警阈值"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    _require_local_only(_rt(), "pdf-book")
    from core.services.workbench.proof_book import build_pdf_book
    _emit_payload(build_pdf_book(inputs_json, out, chapter=chapter, dpi=dpi, max_pages_warn=max_pages_warn))


@draft_app.command("tech-proof")
@guard_command
def draft_tech_proof(
    spec_json: Path = typer.Option(..., "--spec-json", help="指标举证请求 JSON 路径"),
    out: Path = typer.Option(..., "--out", help="输出 .docx 路径"),
    dpi: int = typer.Option(200, "--dpi", help="截图渲染 DPI（默认 200，验收 300）"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    _require_local_only(_rt(), "tech-proof")
    from core.services.workbench.proof_book import build_tech_proof
    _emit_payload(build_tech_proof(spec_json, out, dpi=dpi))
