from __future__ import annotations

import hashlib
import io
import math
import os
import re
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast
from core.grounding.anchor_verifier import compact
from core.models import ActorContext, Scope
from core.security.error_projection import sanitize_tender_error_details
from core.services.workbench.repository import json_dump, new_id
from .batching import _extract_word_covered, _merge_and_reconstruct_requirements, _star_slice_covered
from .chapter_map import _hidden_commercial
from .cleaning import _looks_like_noise
from .normalize import _merge_ai_timelines
from .physical_units import _iter_pdf_physical_units
from .schemas import BODY_ATTEMPT_SECONDS, MAX_BATCH_CHARS, TenderLimits, _AIEnvelope, _AIRequirement, _CLAUSE_CODE_RE, _LOGGER, _TenderBase, _TimelineOut, _marker_level, _pkg_attr, _quote_covered, _read_bounded_int_env, _slice_key_for, _strip_page_noise, _tender_error, _tender_instruction

class _TenderExtractStageMixin(_TenderBase):
    def _run_llm_extraction_stage(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        kind: str,
        is_pdf_doc: bool,
        operation_key: str,
        context_task_id: str,
        parsed: Any,
        analysis_units: list[Any],
        chapters: list[dict[str, Any]],
        extraction_units: list[Any],
        addendum_context: str,
        spent_calls: int,
        persisted_call_cap: int | None,
        on_call_cap: Callable[[int], int] | None,
        on_deadline: Callable[[float], None] | None,
        progress_callback: Callable[[int, int], None] | None,
        before_attempt: Callable[[int], None] | None,
        assert_active: Callable[[], None] | None,
        start: float,
        hard_deadline: float,
        tender_cfg: TenderLimits,
        bypass_cache: bool = False,
    ) -> dict[str, Any]:
        from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futures
        from types import SimpleNamespace
        from core.errors import DomainError
        from core.services.workbench.llm_client import CallContext, ChatMessage, WorkbenchLLMError
        from core.services.workbench.review_graph import ReviewEpochLost

        effective_cfg_cap = (
            min(tender_cfg.max_llm_calls, int(persisted_call_cap))
            if persisted_call_cap is not None else tender_cfg.max_llm_calls
        )
        chapter_info = self._run_chapter_map_stage(
            scope, actor, operation_key=operation_key, context_task_id=context_task_id,
            kind=kind, is_pdf_doc=is_pdf_doc, parsed=parsed, analysis_units=analysis_units,
            chapters=chapters, extraction_units=extraction_units,
            effective_cfg_cap=effective_cfg_cap, spent_calls=spent_calls,
            hard_deadline=hard_deadline, assert_active=assert_active, before_attempt=before_attempt,
        )
        call_budget = chapter_info["call_budget"]
        tender_model = chapter_info["tender_model"]
        chapter_log_ids: list[str] = chapter_info["chapter_log_ids"]
        extraction_units = chapter_info["extraction_units"]
        timeline_log_ids: list[str] = []
        body_log_ids: list[str] = []
        timeline_override: _TimelineOut | None = None

        timeline_text = ""
        if kind == "procurement":
            timeline_units = [
                unit for unit in analysis_units
                if re.search(
                    r"截止|开标|澄清|有效期|述标|递交|提交|公告|前附表",
                    str(getattr(unit, "raw_text", "")),
                )
            ]
            timeline_text = "\n".join(
                f"[{getattr(unit, 'page_or_section', '') or '页'}] {unit.raw_text}"
                for unit in timeline_units
            )[:8000]

        try:
            unit_stream = (
                _iter_pdf_physical_units(extraction_units)
                if is_pdf_doc else _pkg_attr("_iter_physical_line_units")(extraction_units, max_chunk_chars=None)
            )
            total_extraction_chars = sum(len(str(getattr(unit, "raw_text", "") or ""))
                                         for unit in extraction_units)
            target_batch_chars = (
                _read_bounded_int_env("GAW_TENDER_TARGET_BATCH_CHARS", 4000, 2000,
                                      MAX_BATCH_CHARS)
                if total_extraction_chars >= 24_000 else MAX_BATCH_CHARS
            )
            planned_roots = _pkg_attr("_plan_body_batches")(
                unit_stream, pdf=is_pdf_doc, max_batches=tender_cfg.max_batches,
                target_batch_chars=target_batch_chars,
            )
            if not planned_roots:
                kept_c, skip_c = self._chapter_counts(chapters)
                raise _tender_error(
                    "TENDER_EMPTY_BODY",
                    "未找到可读正文。检查内容、另存可读 Word/PDF，或对扫描件先做文字识别。",
                    details={"reason": self._empty_reason_from_parse(parsed), "kept_chapters": kept_c,
                             "skipped_chapters": skip_c, "unit_count": 0, "total_chars": 0},
                )
            R = len(planned_roots)
            T = 1 if (kind == "procurement" and bool(timeline_text.strip())) else 0
            A = 1 + T + R
            # V1.3 Wave 1: one budget formula for every R (no tightened cap, no
            # R<=10 cliff).  S reservations cover supplement batches; the
            # remainder h stays in the parent budget for reserve_pair().
            M = max(0, int(effective_cfg_cap) - max(0, int(spent_calls)))
            if A > M:
                raise WorkbenchLLMError(
                    "模型调用预算不足以覆盖所有首发批次",
                    code="LLM_CALL_BUDGET_EXCEEDED", retryable=False,
                )
            S = min(12, max(2, math.ceil(R / 5)))
            H = min(240, max(24, 4 * R))
            S_eff = min(S, M - A)
            h = min(H, M - A - S_eff)
            L = A + S_eff + h
            if S_eff < S or h < H:
                _LOGGER.info("tender_budget_degraded %s", json_dump({
                    "R": R, "T": T, "A": A, "M": M, "S": S, "S_eff": S_eff,
                    "H": H, "h": h, "L": L, "spent_calls": int(spent_calls),
                    "effective_cfg_cap": int(effective_cfg_cap),
                }))
            call_budget.expand_to(L, hard_limit=M)
            prepaid = call_budget.reserve_roots(T + R)
            prepaid_supplements = call_budget.reserve_roots(S_eff) if S_eff > 0 else ()
            effective_db_cap = min(effective_cfg_cap, max(0, int(spent_calls)) + L)
            if on_call_cap is not None:
                effective_db_cap = min(effective_db_cap, int(on_call_cap(effective_db_cap)))
        except Exception as exc:
            kept_c, skip_c = self._chapter_counts(chapters)
            logs = list(dict.fromkeys([
                *chapter_log_ids,
                *((getattr(exc, "details", None) or {}).get("invocation_log_ids") or []),
                *(getattr(exc, "_invocation_log_ids", None) or []),
            ]))
            if isinstance(exc, DomainError):
                merged_details = {**(exc.details or {}), "kept_chapters": kept_c, "skipped_chapters": skip_c}
                if exc.code in {"TENDER_CONTEXT_LIMIT", "TENDER_UNIT_LIMIT", "TENDER_EMPTY_BODY", "TENDER_SUPPLEMENT_LIMIT"}:
                    san = sanitize_tender_error_details(exc.code, merged_details)
                    if logs:
                        san["invocation_log_ids"] = logs
                    exc.details = san
                else:
                    exc.details = {**(exc.details or {}), **({"invocation_log_ids": logs} if logs else {})}
            elif logs:
                cast(Any, exc)._invocation_log_ids = logs
            raise

        default_workers = 5 if (kind == "procurement" and is_pdf_doc and R == 5 and T == 1) else 4
        raw_concurrency = os.environ.get("GAW_PARSE_CONCURRENCY")
        if raw_concurrency is None:
            workers_w = default_workers
        else:
            try:
                workers_w = max(1, min(6, int(raw_concurrency)))
            except ValueError:
                workers_w = 4
        parse_deadline = _pkg_attr("_tender_deadline")(
            start, hard_deadline,
            roots=R, workers=workers_w, timeline=T, recoveries=h, supplements=S_eff,
        )
        if on_deadline is not None:
            on_deadline(parse_deadline)
        attempt_hook = (
            (lambda cap=effective_db_cap: before_attempt(cap))
            if before_attempt is not None else None
        )
        self._assert_tender_live(assert_active, parse_deadline)
        if progress_callback is not None:
            progress_callback(0, R)

        timeline_budget = prepaid[0] if T else None
        body_budgets = prepaid[1:] if T else prepaid
        dispatched_items = [unit for batch in planned_roots for unit in batch]

        timeline_future = None
        parse_pool: ThreadPoolExecutor | None = None
        timeline_collected = False
        timeline_fatal: Exception | None = None

        def _collect_done_timeline() -> None:
            nonlocal timeline_collected, timeline_override, timeline_fatal
            if timeline_future is None or timeline_collected or not timeline_future.done():
                return
            timeline_collected = True
            try:
                timeline_result = timeline_future.result()
                timeline_log_ids.extend(
                    getattr(timeline_result, "attempt_log_ids", ())
                    or [timeline_result.invocation.log_id]
                )
                if isinstance(timeline_result.value, _TimelineOut):
                    timeline_override = timeline_result.value
            except Exception as tl_exc:
                timeline_log_ids.extend((getattr(tl_exc, "details", None) or {}).get("invocation_log_ids") or [])
                timeline_log_ids.extend(getattr(tl_exc, "_invocation_log_ids", None) or [])
                if isinstance(tl_exc, ReviewEpochLost) or (
                    isinstance(tl_exc, DomainError) and tl_exc.code in {
                        "TENDER_DEADLINE_EXCEEDED", "LLM_CALL_BUDGET_EXCEEDED",
                    }
                ):
                    timeline_fatal = tl_exc

        root_success_count = 0

        def _run_batch(units_in_batch: Sequence[Any], *, pool: ThreadPoolExecutor | None, supplemental: bool) -> Any:
            nonlocal root_success_count
            if supplemental:
                try:
                    chunks = _pkg_attr("_plan_body_batches")(units_in_batch, pdf=is_pdf_doc, max_batches=S)
                except DomainError as plan_exc:
                    if plan_exc.code in {"TENDER_CONTEXT_LIMIT", "TENDER_UNIT_LIMIT"}:
                        raise _tender_error(
                            "TENDER_SUPPLEMENT_LIMIT",
                            "待补提取的必需条款超过当前批次容量，系统将保留已提取结果并标记待核；请稍后重试或人工核对。",
                            details={"reason": "supplement_limit",
                                     "supplement_batches": max(len(units_in_batch), S + 1),
                                     "max_supplement_batches": S, "missing_units": len(units_in_batch)},
                        ) from plan_exc
                    raise
                if len(chunks) > S:
                    raise _tender_error(
                        "TENDER_SUPPLEMENT_LIMIT",
                        "待补提取的必需条款超过当前批次容量，系统将保留已提取结果并标记待核；请稍后重试或人工核对。",
                        details={"reason": "supplement_limit",
                                 "supplement_batches": max(len(chunks), S + 1),
                                 "max_supplement_batches": S, "missing_units": len(units_in_batch)},
                    )
                if len(chunks) > S_eff:
                    # The plan fits S but the budget was degraded below S_eff:
                    # never masquerade this as SUPPLEMENT_LIMIT.
                    raise WorkbenchLLMError(
                        "补抽所需调用预算不足，请缩小文件范围后重试",
                        code="LLM_CALL_BUDGET_EXCEEDED", retryable=False,
                    )
                budgets = prepaid_supplements[:len(chunks)]
                if progress_callback is not None:
                    progress_callback(root_success_count, R + len(chunks))
                worker_count = min(2, workers_w)
            else:
                chunks = planned_roots
                budgets = body_budgets
                worker_count = workers_w

            def _is_abort_exc(exc: Exception) -> bool:
                return isinstance(exc, ReviewEpochLost) or (
                    isinstance(exc, DomainError) and exc.code == "TENDER_DEADLINE_EXCEEDED"
                )

            own_pool = pool is None
            active_pool = pool or ThreadPoolExecutor(max_workers=worker_count)
            ordered: list[Any] = [None] * len(chunks)
            failures: list[Exception] = []
            aborted_exc: Exception | None = None
            pending_futs: set[Any] = set()

            def _abort_pending(exc: Exception) -> None:
                nonlocal aborted_exc, pending_futs
                aborted_exc = exc
                for pending_item in pending_futs:
                    pending_item.cancel()
                pending_futs = set()

            def _live_or_abort() -> bool:
                try:
                    self._assert_tender_live(assert_active, parse_deadline)
                except Exception as live_exc:
                    _abort_pending(live_exc)
                    return False
                return True

            try:
                from concurrent.futures import TimeoutError as FutureTimeout
                from core.services.workbench.cache_utils import (
                    prewarm_wait_seconds, should_prewarm,
                )
                futures = {}

                def _submit_chunk(index: int, chunk: Any) -> Any:
                    return active_pool.submit(
                        self._parse_one_batch,
                        scope, actor, operation_key=operation_key, context_task_id=context_task_id,
                        kind=kind, is_pdf_doc=is_pdf_doc, parsed=parsed, addendum_context=addendum_context,
                        tender_model=tender_model, parse_deadline=parse_deadline, assert_active=assert_active,
                        attempt_hook=attempt_hook, units_in_batch=chunk, budget=budgets[index],
                        supplemental=supplemental,
                        allow_split=True,
                        call_kind_override="tender_supplement" if supplemental else None,
                        attempt_seconds=BODY_ATTEMPT_SECONDS if kind == "procurement" else 26.0,
                        split_timeout=kind == "procurement",
                        bypass_cache=bypass_cache,
                    )

                shared_prefix = _tender_instruction(kind) + "\n" + str(addendum_context or "")
                if should_prewarm(shared_prefix, len(chunks)):
                    first_future = _submit_chunk(0, chunks[0])
                    futures[first_future] = 0
                    try:
                        first_future.result(timeout=prewarm_wait_seconds(
                            parse_deadline - time.monotonic()))
                    except FutureTimeout:
                        _LOGGER.warning("tender_prewarm_timeout")
                    except Exception as exc:
                        _LOGGER.warning("tender_prewarm_failed %s", type(exc).__name__)
                    for index, chunk in enumerate(chunks[1:], start=1):
                        futures[_submit_chunk(index, chunk)] = index
                else:
                    for index, chunk in enumerate(chunks):
                        futures[_submit_chunk(index, chunk)] = index
                pending_futs = set(futures)
                supp_success = 0
                while pending_futs:
                    if not _live_or_abort():
                        break
                    _collect_done_timeline()
                    if timeline_fatal is not None:
                        _abort_pending(timeline_fatal)
                        break
                    rem_step = parse_deadline - time.monotonic()
                    if rem_step <= 0:
                        if _live_or_abort():
                            _abort_pending(_tender_error(
                                "TENDER_DEADLINE_EXCEEDED",
                                "拆标处理总时长超出截止时间，请重试或缩小文件范围",
                                field="file",
                                details={"reason": "deadline_exceeded"},
                            ))
                        break
                    step_timeout = min(1.0, rem_step)
                    done_futs, pending_futs = wait_futures(
                        pending_futs, timeout=step_timeout, return_when=FIRST_COMPLETED,
                    )
                    for finished in done_futs:
                        idx = futures[finished]
                        try:
                            ordered[idx] = finished.result()
                            if supplemental:
                                supp_success += 1
                                if progress_callback is not None:
                                    progress_callback(root_success_count + supp_success, R + len(chunks))
                            else:
                                root_success_count += 1
                                if progress_callback is not None:
                                    progress_callback(root_success_count, len(chunks))
                        except Exception as exc:
                            failures.append(exc)
                            if _is_abort_exc(exc):
                                _abort_pending(exc)
                                break
            except Exception as unexpected_exc:
                _abort_pending(unexpected_exc)
                raise
            finally:
                if own_pool:
                    active_pool.shutdown(wait=aborted_exc is None, cancel_futures=aborted_exc is not None)
            results = [item for item in ordered if item is not None]
            all_failures = ([aborted_exc] if aborted_exc is not None else []) + failures
            if all_failures:
                failure = all_failures[0]
                logs = [
                    log_id for result in results for log_id in (
                        getattr(result, "invocation_log_ids", None)
                        or getattr(result, "attempt_log_ids", None)
                        or [result.invocation.log_id]
                    ) if log_id
                ]
                for error in all_failures:
                    logs.extend((getattr(error, "details", None) or {}).get("invocation_log_ids") or [])
                    logs.extend(getattr(error, "_invocation_log_ids", None) or [])
                merged_logs = list(dict.fromkeys(log_id for log_id in logs if log_id))
                if isinstance(failure, DomainError):
                    failure.details = {**(failure.details or {}), "invocation_log_ids": merged_logs}
                if merged_logs:
                    cast(Any, failure)._invocation_log_ids = merged_logs
                raise failure
            if supplemental:
                merged_value: Any = SimpleNamespace(
                    requirements=[item for result in results for item in result.value.requirements],
                    skipped_units=[
                        skipped for result in results
                        for skipped in getattr(result.value, "skipped_units", [])
                    ],
                )
            else:
                merged_value = _AIEnvelope(
                    timeline=_merge_ai_timelines([result.value.timeline for result in results]),
                    requirements=[item for result in results for item in result.value.requirements],
                    addendum_diffs=[item for result in results for item in result.value.addendum_diffs],
                )
            return SimpleNamespace(
                value=merged_value,
                invocation=results[0].invocation,
                invocation_log_ids=[
                    log_id for result in results for log_id in (
                        getattr(result, "invocation_log_ids", None)
                        or getattr(result, "attempt_log_ids", None)
                        or [result.invocation.log_id]
                    ) if log_id
                ],
            )

        if T:
            def _extract_timeline():
                self._assert_tender_live(assert_active, parse_deadline)
                return self.core.workbench.llm.chat_json_sync(
                    "tender_parse",
                    [ChatMessage("system", "只提取时间与原句，不编造事实，只输出严格 JSON。"),
                     ChatMessage("user", "仅提取澄清截止、投标截止、递交方式、是否需要述标、投标有效期；"
                                        "输出 clarification_deadline,bid_deadline,submission_mode,"
                                        "presentation_required,bid_validity_days,evidence。\n" + timeline_text)],
                    _TimelineOut,
                    context=CallContext(
                        scope, actor, operation_key, task_id=context_task_id,
                        purpose="regular", thinking="none", task_call_kind="timeline",
                        model_override=tender_model, call_budget=timeline_budget,
                        allow_format_retry=True,
                        deadline_monotonic=min(parse_deadline, time.monotonic() + 35.0),
                        before_attempt=attempt_hook,
                        assert_active=lambda: self._assert_tender_live(assert_active, parse_deadline),
                    ),
                    max_output_tokens=None,
                )

            parse_pool = ThreadPoolExecutor(max_workers=workers_w)
            timeline_future = parse_pool.submit(_extract_timeline)

        body_abort = False
        try:
            ai_result = _run_batch(dispatched_items, pool=parse_pool, supplemental=False)
            while timeline_future is not None and not timeline_future.done():
                self._assert_tender_live(assert_active, parse_deadline)
                rem_t = parse_deadline - time.monotonic()
                if rem_t <= 0:
                    self._assert_tender_live(assert_active, parse_deadline)
                    raise _tender_error(
                        "TENDER_DEADLINE_EXCEEDED",
                        "拆标处理总时长超出截止时间，请重试或缩小文件范围",
                        field="file",
                        details={"reason": "deadline_exceeded"},
                    )
                wait_futures({timeline_future}, timeout=min(1.0, rem_t))
            _collect_done_timeline()
            if timeline_fatal is not None:
                raise timeline_fatal
        except Exception as exc:
            if isinstance(exc, ReviewEpochLost) or (
                isinstance(exc, DomainError) and exc.code == "TENDER_DEADLINE_EXCEEDED"
            ):
                body_abort = True
                if timeline_future is not None:
                    timeline_future.cancel()
            elif timeline_future is not None:
                while not timeline_future.done():
                    try:
                        self._assert_tender_live(assert_active, parse_deadline)
                    except Exception:
                        body_abort = True
                        timeline_future.cancel()
                        break
                    rem_t = parse_deadline - time.monotonic()
                    if rem_t <= 0:
                        body_abort = True
                        timeline_future.cancel()
                        break
                    wait_futures({timeline_future}, timeout=min(1.0, rem_t))
                if not body_abort:
                    _collect_done_timeline()
            logs = list(dict.fromkeys([
                *chapter_log_ids, *timeline_log_ids,
                *((getattr(exc, "details", None) or {}).get("invocation_log_ids") or []),
                *(getattr(exc, "_invocation_log_ids", None) or []),
            ]))
            if isinstance(exc, DomainError):
                exc.details = {**(exc.details or {}), "invocation_log_ids": logs}
            if logs:
                cast(Any, exc)._invocation_log_ids = logs
            raise
        finally:
            if parse_pool is not None:
                parse_pool.shutdown(wait=not body_abort, cancel_futures=body_abort)

        body_log_ids = list(getattr(ai_result, "invocation_log_ids", []))
        if not body_log_ids and getattr(ai_result, "invocation", None) is not None:
            body_log_ids = list(getattr(ai_result, "attempt_log_ids", ()) or [ai_result.invocation.log_id])
        model_finished = time.monotonic()
        self._assert_tender_live(assert_active, parse_deadline)

        ai_value = cast(_AIEnvelope, ai_result.value)
        if kind == "addendum" and ai_value.addendum_diffs:
            try:
                ai_value.addendum_diffs = self._validate_addendum_diffs(ai_value.addendum_diffs, dispatched_items)
            except DomainError as diff_exc:
                logs = list(dict.fromkeys([*chapter_log_ids, *timeline_log_ids, *body_log_ids]))
                diff_exc.details = {**(diff_exc.details or {}), "invocation_log_ids": logs}
                cast(Any, diff_exc)._invocation_log_ids = logs
                raise

        pending_warnings: list[dict[str, Any]] = []
        try:
            ai_requirements = _pkg_attr("_normalize_ai_requirements")(ai_value.requirements, dispatched_items)
            if kind == "procurement":
                seen_hidden = {compact(item.source_quote or "") for item in ai_requirements}
                root_by_slice: dict[tuple[tuple[int, int, int], bool], list[_AIRequirement]] = {}
                for item in ai_requirements:
                    s_key = _slice_key_for(item)
                    if s_key is not None:
                        root_by_slice.setdefault(
                            (s_key, bool(getattr(item, "is_companion_only", False))),
                            [],
                        ).append(item)
                for unit in dispatched_items:
                    if getattr(unit, "word_req_cell_mode", False):
                        continue
                    if not (
                        getattr(unit, "requirement_domain", None) == "commercial"
                        and any(tok in str(getattr(unit, "chapter_path", "") or "")
                                for tok in ("商务", "报价", "合同", "资格"))
                    ):
                        continue
                    unit_slice = _slice_key_for(unit)
                    same_slice_roots = (
                        root_by_slice.get(
                            (unit_slice, bool(getattr(unit, "is_companion_only", False))),
                            (),
                        )
                        if unit_slice is not None
                        else ()
                    )
                    for line in str(getattr(unit, "raw_text", "") or "").splitlines():
                        clean = _strip_page_noise(line)
                        key = compact(clean)
                        if (not _hidden_commercial(clean) or len(key) < 8
                                or key in seen_hidden or _looks_like_noise(clean, set())):
                            continue
                        if not (_CLAUSE_CODE_RE.search(clean) or re.search(r"须|应|不得|提供|要求|负责", clean)):
                            continue
                        if same_slice_roots:
                            covered_lines = [
                                item for item in same_slice_roots
                                if len(compact(item.source_quote or "")) >= len(key)
                            ]
                            if covered_lines and _quote_covered(clean, covered_lines):
                                continue
                        seen_hidden.add(key)
                        ai_requirements.append(_AIRequirement(
                            section_path=getattr(unit, "chapter_path", None) or getattr(unit, "page_or_section", None),
                            source_chapter_id=getattr(unit, "chapter_id", None),
                            source_chapter_path=getattr(unit, "chapter_path", None),
                            requirement_domain=getattr(unit, "requirement_domain", None),
                            source_unit_text=clean,
                            title=clean[:28], source_quote=clean,
                            importance_level=_marker_level(clean) or "normal",
                            owner="vendor", hidden_commercial_item=True,
                        ))
            supplemental_units, required_checks = self._collect_supplement_targets(
                dispatched_items, ai_requirements,
            )
            supp_requirements: list[_AIRequirement] = []
            explicit_skipped: dict[str, Any] = {}
            if kind == "procurement" and supplemental_units:
                extra = _run_batch(supplemental_units, pool=None, supplemental=True)
                extra_logs = (
                    getattr(extra, "invocation_log_ids", None)
                    or getattr(extra, "attempt_log_ids", None)
                    or [getattr(getattr(extra, "invocation", None), "log_id", None)]
                )
                body_log_ids.extend(str(log) for log in extra_logs if log)
                extra_value = cast(Any, getattr(extra, "value", None))
                if extra_value is not None:
                    supp_requirements = _pkg_attr("_normalize_ai_requirements")(extra_value.requirements, supplemental_units)
                    explicit_skipped = {
                        str(item.unit_id): item
                        for item in (getattr(extra_value, "skipped_units", []) or [])
                    }
            all_extracted = [*ai_requirements, *supp_requirements]
            if kind == "procurement" and required_checks:
                still_missing = []
                for check_kind, req_unit, star_line, t_span in required_checks:
                    if check_kind == "word":
                        if not _extract_word_covered(req_unit, all_extracted):
                            still_missing.append(req_unit)
                    else:
                        is_sp = int(getattr(req_unit, "slice_total", 1) or 1) > 1
                        if not _star_slice_covered(
                            req_unit, star_line, all_extracted, is_split_unit=is_sp, target_span=t_span,
                        ):
                            still_missing.append(req_unit)
                for missing_unit in still_missing:
                    raw_missing = str(getattr(missing_unit, "raw_text", "") or "")
                    missing_level = _marker_level(raw_missing)
                    missing_uid = str(
                        getattr(missing_unit, "unit_id", None)
                        or getattr(missing_unit, "slice_key", None)
                        or ""
                    )
                    if missing_uid and missing_uid in explicit_skipped and missing_level != "star_disqualify":
                        continue
                    pending_warnings.append({
                        "warning_kind": (
                            "star_skipped" if missing_level == "star_disqualify"
                            else "uncovered_unit"
                        ),
                        "importance_level": (
                            "star_disqualify" if missing_level == "star_disqualify"
                            else "normal"
                        ),
                        "unit_ref": str(getattr(missing_unit, "unit_id", "") or ""),
                        "chapter_path": str(getattr(missing_unit, "chapter_path", "") or ""),
                        "page_or_section": str(getattr(missing_unit, "page_or_section", "") or ""),
                        "source_quote": raw_missing[:500],
                        "reason_code": "TENDER_STAR_WARNINGS_OPEN",
                        "detail_message": (
                            "★ 必需条款经补抽后仍未提取，已带告警发布，请在补遗/偏离表前人工确认。"
                            if missing_level == "star_disqualify"
                            else "补抽后仍有单元未提取，已带告警发布，请人工确认。"
                        ),
                        "cell_coords": (
                            dict(coords)
                            if isinstance((coords := getattr(missing_unit, "source_cell_coords", None)), dict)
                            else {}
                        ),
                    })
            ai_requirements = _merge_and_reconstruct_requirements(
                ai_requirements, supp_requirements, dispatched_items,
            )
        except Exception as exc:
            logs = list(dict.fromkeys([
                *chapter_log_ids, *timeline_log_ids, *body_log_ids,
                *((getattr(exc, "details", None) or {}).get("invocation_log_ids") or []),
                *(getattr(exc, "_invocation_log_ids", None) or []),
            ]))
            if isinstance(exc, DomainError) and logs:
                exc.details = {**(exc.details or {}), "invocation_log_ids": logs}
            elif logs:
                cast(Any, exc)._invocation_log_ids = logs
            raise

        return {
            "ai_result": ai_result,
            "ai_requirements": ai_requirements,
            "dispatched_items": dispatched_items,
            "chapter_log_ids": chapter_log_ids,
            "timeline_log_ids": timeline_log_ids,
            "body_log_ids": body_log_ids,
            "timeline_override": timeline_override,
            "parse_deadline": parse_deadline,
            "model_finished": model_finished,
            "pending_warnings": pending_warnings,
        }
    def _render_preview_and_layout(
        self,
        scope: Scope,
        *,
        filename: str,
        data: bytes,
        is_pdf_doc: bool,
        parsed: Any,
        source_doc_id: str,
        parse_deadline: float,
        assert_active: Callable[[], None] | None,
    ) -> dict[str, Any]:
        from core.errors import DomainError
        from core.services.workbench.review_graph import ReviewEpochLost

        preview_page_count = 0
        pdf_bytes = b""
        pdf_sha256 = ""
        pdf_words: list[Any] = []
        page_payloads: dict[int, list[dict[str, Any]]] = {}
        preview_started = time.monotonic()
        render_seconds = 0.0
        poppler_seconds = 0.0
        index_seconds = 0.0
        preview_id: str | None = None
        stage2_preview: dict[str, Any] | None = None
        if Path(filename).suffix.lower() in {".docx", ".docm", ".pdf"}:
            try:
                self._assert_tender_live(assert_active, parse_deadline)
                from core.services.lo_worker import render_docx_to_pdf
                from core.services.parsing.pdf_utils import PdfReader

                if is_pdf_doc:
                    pdf_bytes = data
                else:
                    sanitized, _removed = self.core.parser.sanitize_word_ooxml(data)
                    self._assert_tender_live(assert_active, parse_deadline)
                    render_started = time.monotonic()
                    rem = parse_deadline - render_started
                    if rem <= 0:
                        self._assert_tender_live(assert_active, parse_deadline)
                    lo_timeout = min(60.0, rem)
                    pdf_bytes = render_docx_to_pdf(sanitized, timeout=lo_timeout)
                    render_seconds = time.monotonic() - render_started
                self._assert_tender_live(assert_active, parse_deadline)
                preview_page_count = max(1, len(PdfReader(io.BytesIO(pdf_bytes)).pages))
                pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest()
                preview_id = new_id("PREVIEW")
                stage2_preview = {
                    "preview_id": preview_id,
                    "source_ref": {"source_doc_id": source_doc_id, "version": 1, "sha256": parsed.sha256},
                    "artifact_id": None,
                    "content_url": (
                        f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}"
                        f"/workbench/previews/{preview_id}/content"
                    ),
                    "page_count": preview_page_count,
                }
            except Exception as exc:
                if isinstance(exc, ReviewEpochLost) or (
                    isinstance(exc, DomainError) and exc.code == "TENDER_DEADLINE_EXCEEDED"
                ):
                    raise
                pdf_bytes = b""
                pdf_sha256 = ""
                preview_id = None
                stage2_preview = None
        if stage2_preview and pdf_bytes:
            try:
                self._assert_tender_live(assert_active, parse_deadline)
                from core.grounding.pdf_bbox import parse_pdf_layout

                poppler_rem = parse_deadline - time.monotonic()
                if poppler_rem <= 0:
                    self._assert_tender_live(assert_active, parse_deadline)
                poppler_timeout = min(60.0, poppler_rem)
                pdf_words = parse_pdf_layout(pdf_bytes, timeout=poppler_timeout)
                self._assert_tender_live(assert_active, parse_deadline)
                profile_seconds = getattr(pdf_words, "profile_seconds", {})
                poppler_seconds = float(profile_seconds.get("poppler", 0.0))
                index_seconds = float(profile_seconds.get("layout_index", 0.0))
                for word in pdf_words:
                    width = word.width or 1.0
                    height = word.height or 1.0
                    page_payloads.setdefault(word.page, []).append({
                        "text": word.text,
                        "rect": [word.x1 / width, word.y1 / height, word.x2 / width, word.y2 / height],
                    })
            except Exception as exc:
                if isinstance(exc, ReviewEpochLost) or (
                    isinstance(exc, DomainError) and exc.code == "TENDER_DEADLINE_EXCEEDED"
                ):
                    raise
                pdf_words = []
                page_payloads = {}
        return {
            "preview_page_count": preview_page_count,
            "pdf_bytes": pdf_bytes,
            "pdf_sha256": pdf_sha256,
            "pdf_words": pdf_words,
            "page_payloads": page_payloads,
            "preview_started": preview_started,
            "render_seconds": render_seconds,
            "poppler_seconds": poppler_seconds,
            "index_seconds": index_seconds,
            "preview_id": preview_id,
            "stage2_preview": stage2_preview,
        }

