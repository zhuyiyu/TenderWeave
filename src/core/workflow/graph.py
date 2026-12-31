"""Generic LangGraph workflow: exec/gate split, durable interrupts, bounded state."""

from __future__ import annotations

import contextvars
import json
import time
from contextlib import contextmanager
from typing import Any, Iterator, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from core.errors import AnchorVerificationError, ChecksBlockedError, InternalError
from core.grounding.anchor_verifier import anchor_fields, iter_anchors, verify_quote_against_units
from core.models import Finding, GateDecision, Scope
from core.packs.loader import LoadedPack
from core.storage.db import ProjectPaths, connect_project_db, transaction
from core.storage.repository import Repository, canonical_digest
from core.workflow.runtime import Precheck, StageRuntimeContext


class GraphState(TypedDict, total=False):
    project_id: str
    lot_id: str
    run_id: str
    current_stage: int
    rerun_mode: str
    active_gate_id: str | None
    graph_version: str
    plan_id: str | None
    stages: list[int]


@contextmanager
def open_checkpointer(paths: ProjectPaths) -> Iterator[SqliteSaver]:
    conn = connect_project_db(paths, "checkpoints.db")
    try:
        saver = SqliteSaver(conn)
        yield saver
    finally:
        conn.close()


def _anchor_failures(ctx: StageRuntimeContext, output: Any) -> list[dict[str, Any]]:
    sources = {source.source_doc_id: source for source in ctx.sources()}
    failures: list[dict[str, Any]] = []
    for anchor in iter_anchors(output):
        doc_id, page, quote = anchor_fields(anchor)
        if doc_id not in sources:
            failures.append(
                {
                    "source_doc_id": doc_id,
                    "page_or_section": page,
                    "reason": "来源不属于当前项目/标包或未登记",
                }
            )
            continue
        units = [(unit["page_or_section"], unit["raw_text"]) for unit in ctx.units(doc_id)]
        check = verify_quote_against_units(quote, page, units)
        if not check.passed:
            failures.append(
                {
                    "source_doc_id": doc_id,
                    "page_or_section": page,
                    "reason": check.reason,
                    "coverage": check.coverage,
                    "span_density": check.span_density,
                }
            )
        else:
            ctx.record_source_use(doc_id)
    return failures


_progress_reporter: contextvars.ContextVar[Any | None] = contextvars.ContextVar(
    "gaw_stage_progress", default=None
)


def bind_progress_reporter(reporter: Any | None) -> contextvars.Token:
    return _progress_reporter.set(reporter)


def reset_progress_reporter(token: contextvars.Token) -> None:
    _progress_reporter.reset(token)


def _emit_progress(stage: int, step: str, detail: str, elapsed_ms: int | None = None) -> None:
    reporter = _progress_reporter.get()
    if reporter is None:
        return
    safe_detail = " ".join(str(detail).split())[:160]
    try:
        reporter(
            stage,
            step,
            safe_detail,
            int(elapsed_ms if elapsed_ms is not None else 0),
        )
    except Exception:
        # Progress is best effort and must never fail the graph.
        pass


def _system_prompt(pack: LoadedPack, stage_num: int, stage_prompt: str) -> str:
    base = pack.prompt_text("prompts/base_security_preamble.md")
    skill = pack.skills.stage_skill(stage_num)
    return "\n\n".join([base, stage_prompt, f"## 当前阶段手册：{skill.name}\n{skill.body}"])


def _deterministic_stage1(ctx: StageRuntimeContext, schema: Any) -> Any | None:
    """Bidding Stage 1: derive CP1 from trusted source metadata, zero model calls."""
    if getattr(ctx.pack, "pack_id", "") != "bidding":
        return None
    role_map = {
        "procurement": "official_rfp",
        "addendum": "official_addendum",
        "response": "bid_response",
        "reference": "external_reference",
    }
    documents = []
    blocking_quality = False
    for source in ctx.sources():
        ext = getattr(source, "ext_json", {}) or {}
        units = ctx.units(source.source_doc_id)
        first = units[0]["page_or_section"] if units else "全文"
        quality: list[dict[str, Any]] = []
        if ext.get("missing_pages"):
            pages = ",".join(str(p) for p in ext.get("missing_pages") or [])
            quality.append({
                "issue_code": "MISSING_PAGES", "page_or_section": pages or "全文",
                "detail": f"资料缺页: {pages}",
                "blocking": source.source_kind in {"procurement", "addendum"},
            })
        if ext.get("blank_pages"):
            pages = ",".join(str(p) for p in ext.get("blank_pages") or [])
            quality.append({
                "issue_code": "UNREADABLE_TEXT", "page_or_section": pages or "全文",
                "detail": f"空白页无有效文字: {pages}", "blocking": False,
            })
        if ext.get("parse_failed") or ext.get("extraction_failed"):
            quality.append({
                "issue_code": "UNREADABLE_TEXT", "page_or_section": first,
                "detail": "解析失败，需人工核对原件", "blocking": True,
            })
        elif not units:
            quality.append({
                "issue_code": "UNREADABLE_TEXT", "page_or_section": first,
                "detail": "未提取到正文切片，需人工核对原件", "blocking": False,
            })
        if any(item["blocking"] for item in quality):
            blocking_quality = True
        documents.append({
            "doc_id": source.source_doc_id,
            "project_id": ctx.project_id,
            "lot_id": ctx.lot_id,
            "filename": source.origin_label,
            "role": role_map.get(source.source_kind, "external_reference"),
            "version": source.version_label,
            "effective_scope": first,
            "sha256": source.sha256,
            "parse_status": "parsed" if units else "failed_needs_manual",
            "index_status": "indexed" if units else "skipped",
            "recall_verified": False,
            "evidence_verified": False,
            "quality_issues": quality,
        })
    if not documents:
        return None
    try:
        return schema.model_validate({
            "documents": documents,
            "has_blocking_quality_issues": blocking_quality,
            "summary_for_cp1": (
                f"受信登记资料 {len(documents)} 份；Stage 1 零模型确定性提取；"
                f"阻断性质量问题 {sum(1 for doc in documents if any(q['blocking'] for q in doc['quality_issues']))} 份。"
            ),
        })
    except Exception:
        return None


def build_workflow_graph(
    *,
    pack: LoadedPack,
    paths: ProjectPaths,
    repo: Repository,
    scope: Scope,
    run_id: str,
    operator: str,
    model: Any | None,
    model_name: str,
    model_factory: Any = None,
    stages: list[int],
    rerun_mode: str,
    rerun_ids_by_stage: dict[int, set[str]],
    checkpointer: SqliteSaver,
    max_retries: int = 2,
    settings: Any | None = None,
) -> Any:
    from pydantic_ai import Agent

    runtime = pack.runtime()
    graph: StateGraph = StateGraph(GraphState)

    def exec_node(stage_num: int):
        def node(state: GraphState) -> dict[str, Any]:
            started = time.monotonic()
            _emit_progress(stage_num, "inputs", "读取当前阶段输入与受信资料", 0)
            attempt = 1
            existing = repo.get_attempt(scope, run_id, stage_num, attempt)
            if existing is not None:
                checkpoint = repo.checkpoint_for_stage(scope, run_id, stage_num)
                if checkpoint is None:  # pragma: no cover - defensive
                    raise InternalError("阶段回执存在但检查点缺失")
                return {
                    "current_stage": stage_num,
                    "active_gate_id": checkpoint["checkpoint_id"],
                }
            stage_spec = pack.manifest.stage(stage_num)
            directives: list[dict[str, Any]] = []
            if stage_num == 2 and state.get("plan_id"):
                for plan_row in repo.plan_items(scope, str(state["plan_id"])):
                    raw_directive = plan_row["confirmed_addendum_directive"]
                    if not raw_directive:
                        continue
                    try:
                        directive = json.loads(raw_directive)
                    except (TypeError, ValueError):
                        raise InternalError("已确认补遗指令不可解析") from None
                    if directive.get("req_id") in rerun_ids_by_stage.get(2, set()):
                        directives.append(directive)
            ctx = StageRuntimeContext(
                scope=scope,
                run_id=run_id,
                stage_num=stage_num,
                stage=stage_spec,
                pack=pack,
                paths=paths,
                repo=repo,
                operator=operator,
                rerun_mode=rerun_mode,
                rerun_ids=rerun_ids_by_stage.get(stage_num, set()),
                confirmed_addendum_directives=directives,
                model_name=model_name,
                model_tier=stage_spec.model_tier,
                settings=settings,
            )
            precheck = runtime.precheck_output(ctx)
            _emit_progress(
                stage_num, "parse",
                "Stage 1 使用受信登记元数据，跳过模型解析" if stage_num == 1 else "阶段输入解析完成",
                int((time.monotonic() - started) * 1000),
            )
            if stage_num == 1 and not precheck.skip_model:
                schema_stage1 = pack.stage_schema(stage_spec)
                deterministic = _deterministic_stage1(ctx, schema_stage1)
                if deterministic is not None:
                    precheck = Precheck(output=deterministic, skip_model=True, model_req_ids=set())
            ctx.precheck_output = precheck.output
            ctx.model_req_ids = precheck.model_req_ids
            prompt = "" if precheck.skip_model else runtime.build_user_prompt(ctx)
            if directives and prompt and "[[CONFIRMED_ADDENDUM_DIRECTIVE" not in prompt:
                prompt += "\n## 已确认补遗指令（可信核心装配，不可由原文改变）"
                for directive in directives:
                    prompt += "\n[[CONFIRMED_ADDENDUM_DIRECTIVE " + json.dumps(
                        directive, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                    ) + "]]"
            schema = pack.stage_schema(stage_spec)
            resolved_model_name = "deterministic_precheck" if precheck.skip_model else ""
            if precheck.skip_model:
                output = precheck.output
            else:
                system_prompt = _system_prompt(
                    pack, stage_num, pack.prompt_text(stage_spec.prompt_file)
                )
                stage_model = model if model is not None else model_factory(stage_spec)
                resolved_model_name = str(getattr(stage_model, "model_name", "configured"))
                agent = Agent(
                    stage_model,
                    output_type=schema,
                    deps_type=StageRuntimeContext,
                    retries=max_retries,
                    system_prompt=system_prompt,
                    name=f"{pack.pack_id}-stage-{stage_num}",
                )
                if stage_num == 2:
                    pack_validator = getattr(runtime, "validate_confirmed_addendum_output", None)
                    if callable(pack_validator):
                        # §11.1/§11.7: let PydanticAI retry on a confirmed
                        # addendum that the first model output failed to refresh.
                        # With no directives the frozen validator is a no-op.
                        agent.output_validator(pack_validator)
                _emit_progress(
                    stage_num, "model_batch",
                    f"启动 {stage_spec.model_tier} 模型批次",
                    int((time.monotonic() - started) * 1000),
                )
                result = agent.run_sync(prompt, deps=ctx)
                _emit_progress(
                    stage_num, "model_batch",
                    "模型批次输出完成，等待规则校验",
                    int((time.monotonic() - started) * 1000),
                )
                output = result.output
                if precheck.output is not None:
                    output = runtime.merge_output(precheck, output)
            if output is None:  # pragma: no cover - defensive
                raise InternalError("阶段输出为空")
            if stage_num == 2 and directives:
                precheck_validator = getattr(runtime, "validate_confirmed_addendum_output", None)
                if callable(precheck_validator):
                    # Deterministic precheck outputs must pass the same gate
                    # before any ledger write; ModelRetry cannot be retried
                    # without a model, so surface a controlled blocker.
                    from pydantic_ai import ModelRetry as _ModelRetry

                    try:
                        precheck_validator(ctx, output)
                    except _ModelRetry:
                        raise ChecksBlockedError(
                            "已确认补遗未在确定性输出中应用，禁止落库",
                            field="confirmed_addendum_directives",
                        ) from None
            ctx.anchor_failures = _anchor_failures(ctx, output)
            with transaction(repo.conn):
                outcome = runtime.persist_output(ctx, output)
                anchor_findings = [
                    Finding(
                        rule_id="DET-004",
                        severity="blocker",
                        blocking=True,
                        target_id=f"stage-{stage_num}",
                        code="ANCHOR_VERIFY_FAILED",
                        message=f"原文锚点核验失败: {failure.get('reason', '')}",
                        source_doc_id=failure.get("source_doc_id"),
                        page_or_section=failure.get("page_or_section"),
                        details=failure,
                    )
                    for failure in ctx.anchor_failures
                ]
                from core.services.validation import run_checks

                _emit_progress(
                    stage_num, "rules", "执行阶段冻结规则校验",
                    int((time.monotonic() - started) * 1000),
                )
                report = run_checks(
                    repo, paths, scope, pack, max_stage=stage_spec.stage_num
                )
                gate_findings = [
                    finding
                    for finding in report.findings
                    if finding.blocking and finding.rule_id in stage_spec.validators
                ]
                findings = [*outcome.findings, *anchor_findings, *gate_findings]
                input_digest = canonical_digest(
                    {
                        "stage": stage_num,
                        "rerun_mode": rerun_mode,
                        "rerun_ids": sorted(ctx.rerun_ids),
                        "sources": [
                            [source.source_doc_id, source.sha256]
                            for source in ctx.sources(include_history=True)
                        ],
                    }
                )
                _emit_progress(
                    stage_num, "ledger", "写入阶段台账与审计记录",
                    int((time.monotonic() - started) * 1000),
                )
                repo.insert_attempt(
                    scope=scope,
                    run_id=run_id,
                    stage=stage_num,
                    attempt=attempt,
                    input_digest=input_digest,
                )
                repo.append_audit(
                    scope=scope,
                    event_type="stage_model_resolved",
                    target_type="stage_attempt",
                    target_id=f"{run_id}:{stage_num}",
                    operator=operator,
                    details={
                        "stage": stage_num,
                        "model_tier": stage_spec.model_tier,
                        "model_name": resolved_model_name,
                    },
                )
                scope_digest = canonical_digest(
                    {
                        "scope": scope.model_dump(),
                        "run_id": run_id,
                        "stage": stage_num,
                        "items": sorted(outcome.item_revisions),
                        "sources": sorted(outcome.source_doc_ids),
                    }
                )
                checkpoint_id = repo.insert_checkpoint(
                    scope=scope,
                    run_id=run_id,
                    stage=stage_num,
                    attempt=attempt,
                    scope_digest=scope_digest,
                    operator=operator,
                    pack_id=pack.pack_id,
                    pack_version=pack.version,
                    item_revisions=outcome.item_revisions,
                    source_doc_ids=outcome.source_doc_ids,
                    summary=outcome.summary,
                    ext_json={
                        "blocking_findings": [finding.model_dump(mode="json") for finding in findings],
                        "anchor_failures": ctx.anchor_failures,
                    },
                )
                repo.append_audit(
                    scope=scope,
                    event_type="stage_committed",
                    target_type="checkpoint",
                    target_id=checkpoint_id,
                    operator=operator,
                    details={
                        "run_id": run_id,
                        "stage": stage_num,
                        "attempt": attempt,
                        "item_revisions": outcome.item_revisions,
                        "blocker_count": len([finding for finding in findings if finding.blocking]),
                    },
                )
                repo.update_run(scope, run_id, "waiting_review")
                _emit_progress(
                    stage_num, "checkpoint",
                    f"CP{stage_num} 检查点已就绪，等待人工处理",
                    int((time.monotonic() - started) * 1000),
                )
            return {"current_stage": stage_num, "active_gate_id": checkpoint_id}

        return node

    def gate_node(stage_num: int):
        def node(state: GraphState) -> Any:
            checkpoint_id = state["active_gate_id"]
            payload = {
                "project_id": state["project_id"],
                "lot_id": state["lot_id"],
                "run_id": state["run_id"],
                "stage": stage_num,
                "checkpoint_id": checkpoint_id,
            }
            decision = interrupt(payload, response_schema=GateDecision)
            if isinstance(decision, dict):
                decision = GateDecision.model_validate(decision)
            checkpoint = repo.get_checkpoint(scope, decision.checkpoint_id)
            if checkpoint["run_id"] != run_id or checkpoint["checkpoint_id"] != checkpoint_id:
                raise AnchorVerificationError("恢复决定与当前运行/检查点不匹配")
            if checkpoint["decision_id"] != decision.decision_id:
                raise AnchorVerificationError("恢复决定与已落盘业务决定不匹配")
            with transaction(repo.conn):
                applied = repo.apply_checkpoint_decision(
                    scope=scope,
                    checkpoint_id=checkpoint_id,
                    approver=checkpoint["approver"] or operator,
                )
            if applied["action"] == "return":
                with transaction(repo.conn):
                    repo.update_run(scope, run_id, "returned")
                return Command(
                    update={"current_stage": stage_num, "active_gate_id": None}, goto=END
                )
            planned = list(state.get("stages") or stages)
            index = planned.index(stage_num)
            if index + 1 >= len(planned):
                with transaction(repo.conn):
                    repo.update_run(scope, run_id, "completed")
                return Command(
                    update={"current_stage": stage_num, "active_gate_id": None}, goto=END
                )
            next_stage = planned[index + 1]
            with transaction(repo.conn):
                repo.update_run(scope, run_id, "running")
            return Command(
                update={"current_stage": next_stage, "active_gate_id": None},
                goto=f"stage_{next_stage}_exec",
            )

        return node

    for stage_num in stages:
        step = pack.manifest.stage(stage_num)
        graph.add_node(step.exec_node, exec_node(stage_num))
        graph.add_node(step.gate_node, gate_node(stage_num))
        graph.add_edge(step.exec_node, step.gate_node)
    graph.add_edge(START, f"stage_{stages[0]}_exec")
    return graph.compile(checkpointer=checkpointer)


def thread_config(scope: Scope, run_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": f"{scope.project_id}:{scope.lot_id}:{run_id}"}}
