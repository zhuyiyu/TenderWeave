"""CLI adapter for host-driven task packets (`tw work prepare/status/apply/finish`)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import typer

from core.errors import InvalidInputError
from core.services.workbench.agent_work import apply_work, finish_work, prepare_work, status_work
from core.services.workbench.tender import agent as _tender_work_domains
from interfaces.cli.client import EXIT_INPUT, CliError, atomic_write, emit, guard_command, runtime
from interfaces.cli.envelope import dry_run_enabled

_ = _tender_work_domains
work_app = typer.Typer(help="零 API 任务包（prepare/status/apply/finish）")
_MAX_INPUT_BYTES = 4 * 1024 * 1024

def _ctx(project: str | None, lot: str | None) -> tuple[Any, Any, Any, bool]:
    rt = runtime()
    if rt.server:
        raise CliError("work 任务包当前仅支持本地 --root 模式，未协商远程服务端零 API 协议，未调用旧端点", code="LOCAL_ONLY", exit_code=EXIT_INPUT)
    return rt, rt.scope(project, lot), rt.actor(), dry_run_enabled()

def _unique_obj(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"duplicate key: {k}")
        obj[k] = v
    return obj

def _read_result(input_path: Path | None) -> tuple[dict[str, Any], int]:
    if input_path is None or str(input_path) == "-":
        raw = sys.stdin.buffer.read(_MAX_INPUT_BYTES + 1)
    else:
        fp = input_path.expanduser()
        if not fp.is_file() or fp.is_symlink():
            raise InvalidInputError("--input 结果文件不存在或为符号链接", field="input")
        raw = fp.read_bytes()
    if len(raw) > _MAX_INPUT_BYTES:
        raise InvalidInputError("结果 JSON 超过 4 MiB 上限")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_obj)
    except (UnicodeDecodeError, ValueError) as exc:
        raise InvalidInputError("结果不是合法 UTF-8 JSON 或含重复键") from exc
    if not isinstance(data, dict):
        raise InvalidInputError("结果 JSON 顶层必须为对象")
    return data, len(raw)

@work_app.command("prepare")
@guard_command(dry_run_plan=False)
def work_prepare(project: str | None = typer.Option(None, "--project", "-p"), lot: str | None = typer.Option(None, "--lot", "-l"),
                 kind: str | None = typer.Option(None, "--kind"), run: str | None = typer.Option(None, "--run"), part: str | None = typer.Option(None, "--part"),
                 file: Path | None = typer.Option(None, "--file"), source_doc_id: str | None = typer.Option(None, "--source-doc-id"),
                 parts: int | None = typer.Option(None, "--parts", min=1, max=200), units_per_part: int | None = typer.Option(None, "--units-per-part", min=1, max=500),
                 supplement_run: str | None = typer.Option(None, "--supplement-run"),
                 merge_mode: str = typer.Option("replace", "--merge-mode", help="tender.extract 发布模式：replace 替换整版（默认）/ merge 并入其他来源现行条款")) -> None:
    if merge_mode not in {"replace", "merge"}:
        raise InvalidInputError("--merge-mode 仅支持 replace / merge", field="merge_mode")
    rt, scope, actor, dry = _ctx(project, lot)
    out = prepare_work(rt.root, scope, actor, engine=rt.engine, kind=kind, run=run, part=part, file=file,
                       source_doc_id=source_doc_id, parts_count=parts, units_per_part=units_per_part,
                       idempotency_key=rt.idempotency_key, dry_run=dry, supplement_run=supplement_run,
                       merge_mode=merge_mode)
    if rt.out is not None and out.get("packet") is not None:
        if dry:
            out["out_planned"] = str(rt.out)
        else:
            data = (json.dumps(out["packet"], ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            out["out_file"] = atomic_write(rt.out, data)
    emit(out)

@work_app.command("status")
@guard_command(dry_run_plan=False)
def work_status(project: str | None = typer.Option(None, "--project", "-p"), lot: str | None = typer.Option(None, "--lot", "-l"), run: str | None = typer.Option(None, "--run")) -> None:
    rt, scope, actor, _ = _ctx(project, lot)
    emit(status_work(rt.root, scope, actor, run_id=run, engine=rt.engine))

@work_app.command("apply")
@guard_command(dry_run_plan=False)
def work_apply(project: str | None = typer.Option(None, "--project", "-p"), lot: str | None = typer.Option(None, "--lot", "-l"),
               input: Path | None = typer.Option(None, "--input", help="结果 JSON 文件，或 - 表示标准输入"),
               run: str | None = typer.Option(None, "--run"), part: str | None = typer.Option(None, "--part")) -> None:
    rt, scope, actor, dry = _ctx(project, lot)
    result, raw_bytes = _read_result(input)
    emit(apply_work(rt.root, scope, actor, result=result, raw_bytes=raw_bytes, engine=rt.engine,
                    idempotency_key=rt.idempotency_key, cli_run=run, cli_part=part, dry_run=dry))

@work_app.command("finish")
@guard_command(dry_run_plan=False)
def work_finish(project: str | None = typer.Option(None, "--project", "-p"), lot: str | None = typer.Option(None, "--lot", "-l"), run: str = typer.Option(..., "--run")) -> None:
    rt, scope, actor, dry = _ctx(project, lot)
    emit(finish_work(rt.root, scope, actor, run_id=run, engine=rt.engine,
                     idempotency_key=rt.idempotency_key, dry_run=dry))

def register(app: typer.Typer) -> None:
    app.add_typer(work_app, name="work")
