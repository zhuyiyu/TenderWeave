from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from typing import Any, cast
from core.errors import InvalidInputError
from core.grounding.anchor_verifier import compact
from core.models import ActorContext, Scope
from core.services.workbench.repository import json_dump
from .batching import _extract_word_covered, _locate_span_in_text, _render_body_batch, _star_slice_covered
from .chapter_map import _domain_for_requirement, _page_number
from .cleaning import _looks_like_noise
from .normalize import _ai_envelope, _merge_ai_timelines, _verified_unit_product, _verified_vendor_scope
from .schemas import BODY_ATTEMPT_SECONDS, HALF_ATTEMPT_SECONDS, MAX_BATCH_CHARS, MAX_TIMEOUT_SPLIT_DEPTH, SINGLE_UNIT_RETRY_SECONDS, _AIEnvelope, _AIRequirement, _BodyEnvelope, _LOGGER, _SupplementalBodyEnvelope, _TENDER_SUPPLEMENTAL_INSTRUCTION, _TenderBase, _normalize_quote, _slice_key_for, _strip_page_noise, _tender_error, _tender_instruction, _unit_coord_signature

class _TenderBatchRunnerMixin(_TenderBase):
    def _validate_and_hydrate_batch_result(
        self,
        raw_value: _BodyEnvelope | _AIEnvelope,
        *,
        kind: str,
        is_pdf_doc: bool,
        parsed: Any,
        units_in_batch: Sequence[Any],
        sent_units: dict[str, Any],
        one_logs: Sequence[str] = (),
    ) -> _AIEnvelope:
        from core.errors import DomainError

        if isinstance(raw_value, _BodyEnvelope):
            try:
                skipped_units = [
                    item for item in getattr(raw_value, "skipped_units", [])
                    if str(getattr(item, "unit_id", "")) in sent_units
                ]
                validated_reqs: list[_AIRequirement] = []
                for item in raw_value.requirements:
                    cleaned_ids = [str(v) for v in item.unit_ids if str(v)]
                    if not cleaned_ids or any(uid not in sent_units for uid in cleaned_ids):
                        raise InvalidInputError("模型引用了本批未发送的原文单元", field="unit_ids")
                    validated_reqs.append(_AIRequirement(
                        unit_ids=cleaned_ids,
                        importance_level=item.importance_level,
                        owner=item.owner,
                        hidden_commercial_item=item.hidden_commercial_item,
                        product_group=item.product_group,
                        vendor_scope=item.vendor_scope,
                    ))
                raw_value = _AIEnvelope(requirements=validated_reqs, skipped_units=skipped_units)
            except DomainError as val_exc:
                existing = list((val_exc.details or {}).get("invocation_log_ids") or [])
                merged = list(dict.fromkeys([*one_logs, *existing]))
                val_exc.details = {**(val_exc.details or {}), "invocation_log_ids": merged}
                cast(Any, val_exc)._invocation_log_ids = merged
                raise
        if isinstance(raw_value, _AIEnvelope):
            try:
                if kind == "addendum" and raw_value.addendum_diffs:
                    raw_value.addendum_diffs = self._validate_addendum_diffs(
                        raw_value.addendum_diffs, units_in_batch, sent_units=sent_units,
                    )
                filled: list[_AIRequirement] = []
                for requirement in raw_value.requirements:
                    if str(requirement.source_quote or "").strip():
                        unit_id = next((str(value) for value in requirement.unit_ids if value in sent_units), None)
                        if requirement.unit_ids and unit_id is None:
                            raise InvalidInputError("模型引用了本批未发送的原文单元", field="unit_ids")
                        sent_unit = sent_units.get(unit_id) if unit_id else next(
                            (u for u in units_in_batch
                             if compact(requirement.source_quote or "") in compact(str(getattr(u, "raw_text", "") or ""))
                             and (not requirement.section_path
                                  or getattr(u, "chapter_path", None) == requirement.section_path
                                  or getattr(u, "section_path", None) == requirement.section_path)),
                            None,
                        )
                        if sent_unit is not None:
                            is_word_sent = bool(getattr(sent_unit, "is_word_structured", False))
                            raw_quote = str(getattr(sent_unit, "raw_text", "") or "")
                            if not is_word_sent and int(getattr(sent_unit, "slice_total", 1) or 1) <= 1:
                                raw_quote = raw_quote.strip()
                            is_comp_only = bool(getattr(sent_unit, "is_companion_only", False))
                            verified_page = None
                            if is_pdf_doc and not is_comp_only:
                                page = _page_number(getattr(sent_unit, "page_or_section", None))
                                if page is not None and any(
                                    _page_number(getattr(primary, "page_or_section", None)) == page
                                    and (
                                        compact(requirement.source_quote) in compact(str(getattr(primary, "raw_text", "") or ""))
                                        or compact(requirement.source_quote) in compact(_strip_page_noise(str(getattr(primary, "raw_text", "") or "")))
                                    )
                                    for primary in parsed.units
                                ):
                                    verified_page = page
                            base_s = int(getattr(sent_unit, "slice_start", 0) or 0)
                            base_e = int(getattr(sent_unit, "slice_end", len(raw_quote)))
                            if not is_word_sent and int(getattr(sent_unit, "slice_total", 1) or 1) <= 1:
                                sub_span = _locate_span_in_text(
                                    requirement.source_quote, raw_quote, base_offset=base_s,
                                )
                                if sub_span is not None:
                                    base_s, base_e = sub_span
                            product_group = _verified_unit_product(sent_unit, requirement.product_group)
                            coords = getattr(sent_unit, "source_cell_coords", None)
                            filled.append(requirement.model_copy(update={
                                "section_path": (getattr(sent_unit, "chapter_path", None)
                                                 or getattr(sent_unit, "section_path", None)
                                                 or requirement.section_path),
                                "source_chapter_id": getattr(sent_unit, "chapter_id", None),
                                "source_chapter_path": getattr(sent_unit, "chapter_path", None),
                                "requirement_domain": _domain_for_requirement(requirement, sent_unit),
                                "source_unit_text": raw_quote,
                                "source_unit_id": unit_id,
                                "source_unit_ordinal": getattr(sent_unit, "ordinal", None),
                                "product_group": product_group,
                                "vendor_scope": _verified_vendor_scope(
                                    sent_unit, requirement.vendor_scope, product_group),
                                "verified_source_page": verified_page,
                                "evidence_spans": list(
                                    requirement.evidence_spans
                                    or getattr(sent_unit, "evidence_spans", ())
                                    or ()
                                ),
                                "source_cell_coords": dict(coords) if coords else None,
                                "is_word_structured": is_word_sent,
                                "source_physical_index": getattr(sent_unit, "physical_index", None),
                                "source_slice_start": base_s,
                                "source_slice_end": base_e,
                                "source_slice_index": getattr(sent_unit, "slice_index", 1),
                                "source_slice_total": getattr(sent_unit, "slice_total", 1),
                                "source_segments": list(getattr(sent_unit, "source_segments", ()) or ()),
                                "word_req_cell_mode": bool(getattr(sent_unit, "word_req_cell_mode", False)),
                                "is_companion_only": is_comp_only,
                            }))
                        else:
                            filled.append(requirement)
                        continue
                    matched = False
                    for unit_id in dict.fromkeys(str(value) for value in requirement.unit_ids if value):
                        if unit_id not in sent_units:
                            raise InvalidInputError("模型引用了本批未发送的原文单元", field="unit_ids")
                        sent_unit = sent_units[unit_id]
                        is_word_sent = bool(getattr(sent_unit, "is_word_structured", False))
                        is_split_slice = int(getattr(sent_unit, "slice_total", 1) or 1) > 1
                        raw_quote = str(getattr(sent_unit, "raw_text", "") or "")
                        if not is_word_sent and not is_split_slice:
                            raw_quote = raw_quote.strip()
                        if not raw_quote.strip():
                            continue
                        is_comp_only = bool(getattr(sent_unit, "is_companion_only", False))
                        verified_page = None
                        if is_pdf_doc and not is_comp_only:
                            page = _page_number(getattr(sent_unit, "page_or_section", None))
                            if page is not None and any(
                                _page_number(getattr(primary, "page_or_section", None)) == page
                                and (
                                    raw_quote in str(getattr(primary, "raw_text", "") or "")
                                    or compact(raw_quote) in compact(str(getattr(primary, "raw_text", "") or ""))
                                    or compact(raw_quote) in compact(_strip_page_noise(str(getattr(primary, "raw_text", "") or "")))
                                )
                                for primary in parsed.units
                            ):
                                verified_page = page
                        product_group = _verified_unit_product(sent_unit, requirement.product_group)
                        coords = getattr(sent_unit, "source_cell_coords", None)
                        filled.append(requirement.model_copy(update={
                            "source_quote": raw_quote,
                            "title": requirement.title or re.sub(r"^(?:★|▲)?\s*", "", raw_quote)[:28],
                            "unit_ids": [unit_id],
                            "source_unit_id": unit_id,
                            "source_unit_ordinal": getattr(sent_unit, "ordinal", None),
                            "section_path": (getattr(sent_unit, "chapter_path", None)
                                             or getattr(sent_unit, "section_path", None)),
                            "source_chapter_id": getattr(sent_unit, "chapter_id", None),
                            "source_chapter_path": getattr(sent_unit, "chapter_path", None),
                            "requirement_domain": _domain_for_requirement(requirement, sent_unit),
                            "source_unit_text": raw_quote,
                            "product_group": product_group,
                            "vendor_scope": _verified_vendor_scope(
                                sent_unit, requirement.vendor_scope, product_group),
                            "verified_source_page": verified_page,
                            "evidence_spans": list(
                                getattr(sent_unit, "evidence_spans", ()) or ()
                            ),
                            "source_cell_coords": dict(coords) if coords else None,
                            "is_word_structured": is_word_sent,
                            "source_physical_index": getattr(sent_unit, "physical_index", None),
                            "source_slice_start": getattr(sent_unit, "slice_start", 0),
                            "source_slice_end": getattr(sent_unit, "slice_end", len(raw_quote)),
                            "source_slice_index": getattr(sent_unit, "slice_index", 1),
                            "source_slice_total": getattr(sent_unit, "slice_total", 1),
                            "source_segments": list(getattr(sent_unit, "source_segments", ()) or ()),
                            "word_req_cell_mode": bool(getattr(sent_unit, "word_req_cell_mode", False)),
                            "is_companion_only": is_comp_only,
                        }))
                        matched = True
                    if not matched:
                        raise InvalidInputError("模型未返回本批已发送的原文单元", field="unit_ids")
                raw_value.requirements = filled
            except DomainError as val_exc:
                existing = list((val_exc.details or {}).get("invocation_log_ids") or [])
                merged = list(dict.fromkeys([*one_logs, *existing]))
                val_exc.details = {**(val_exc.details or {}), "invocation_log_ids": merged}
                cast(Any, val_exc)._invocation_log_ids = merged
                raise
        return raw_value
    def _parse_one_batch(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        operation_key: str,
        context_task_id: str,
        kind: str,
        is_pdf_doc: bool,
        parsed: Any,
        addendum_context: str,
        tender_model: Any,
        parse_deadline: float,
        assert_active: Callable[[], None] | None,
        attempt_hook: Callable[[], None] | None,
        units_in_batch: Sequence[Any],
        budget: Any,
        supplemental: bool = False,
        allow_split: bool = True,
        call_kind_override: str | None = None,
        attempt_seconds: float = BODY_ATTEMPT_SECONDS,
        split_timeout: bool = False,
        min_output_tokens: int = 0,
        bypass_cache: bool = False,
        allow_unit_retry: bool = True,
        split_depth: int = 0,
        single_unit_retry: bool = True,
    ) -> Any:
        from types import SimpleNamespace
        from core.errors import DomainError
        from core.services.workbench.llm_client import CallContext, ChatMessage, WorkbenchLLMError

        self._assert_tender_live(assert_active, parse_deadline)
        page_text = _render_body_batch(units_in_batch)
        instruction = (
            _TENDER_SUPPLEMENTAL_INSTRUCTION if supplemental else _tender_instruction(kind)
        )
        system_msg = "只输出严格 JSON，不编造事实。\n" + instruction
        base_user_msg = addendum_context + _ai_envelope(page_text)
        if min_output_tokens < 0:
            raise AssertionError("min_output_tokens must not be negative")
        if len(page_text) > MAX_BATCH_CHARS:
            raise _tender_error(
                "TENDER_CONTEXT_LIMIT",
                "正文超过可处理批数，系统已自动分批处理；如仍失败请稍后重试。",
                details={"reason": "too_many_batches", "total_chars": len(page_text)},
            )
        call_kind = call_kind_override or ("addendum" if kind == "addendum" else "body")
        schema = (
            _SupplementalBodyEnvelope if supplemental
            else (_AIEnvelope if kind == "addendum" else _BodyEnvelope)
        )
        if supplemental:
            prompt_version = "tender-supplement-v2"
            schema_version = "tender_supplement_v3"
        elif kind == "addendum":
            prompt_version = "tender-addendum-v1"
            schema_version = "tender_addendum_v2"
        else:
            prompt_version = "tender-body-v2"
            schema_version = "tender_procurement_v3"
        cache_key_value: str | None = None
        cache_model = tender_model
        cache_cls: Any = None
        if cache_model is not None:
            try:
                from core.services.workbench.result_cache import (
                    WorkbenchResultCache as cache_cls, cache_key as build_cache_key,
                    text_sha as _tender_text_sha,
                )
                cache_key_value = build_cache_key(
                    namespace="tender_batch", scope=scope,
                    provider_id=str(getattr(cache_model, "provider_id", "") or ""),
                    model_id=str(getattr(cache_model, "model_id", "") or ""),
                    thinking="none", schema_version=schema_version,
                    prompt_version=prompt_version, prompt_override_sha12="",
                    context_fp=_tender_text_sha(f"{kind}|{addendum_context}|{prompt_version}"),
                    input_sha256=_tender_text_sha(page_text),
                )
            except Exception as exc:
                _LOGGER.warning("tender_batch_cache_key_failed %s", type(exc).__name__)
                cache_key_value = None
            if cache_key_value is not None and cache_cls is not None and not bypass_cache:
                try:
                    with self.core.workbench.repo.transaction(scope, actor) as (_p, _c, _r):
                        cached = cache_cls(_c, scope).fetch("tender_batch", cache_key_value)
                    if cached is not None:
                        hydrated_cached: _AIEnvelope | None = None
                        try:
                            raw_cached = schema.model_validate(cached["result"])
                            sent_units = {f"U{index:03d}": unit
                                          for index, unit in enumerate(units_in_batch, start=1)}
                            hydrated_cached = self._validate_and_hydrate_batch_result(
                                raw_cached, kind=kind, is_pdf_doc=is_pdf_doc, parsed=parsed,
                                units_in_batch=units_in_batch, sent_units=sent_units,
                            )
                        except Exception:
                            with self.core.workbench.repo.transaction(scope, actor) as (_p, _c, _r):
                                cache_cls(_c, scope).invalidate("tender_batch", cache_key_value)
                            hydrated_cached = None
                        if hydrated_cached is not None:
                            audit_ctx = CallContext(
                                scope, actor, operation_key, task_id=context_task_id,
                                purpose="regular", thinking="none", task_call_kind=call_kind)
                            from core.services.workbench.repository import iso as _iso
                            cached_log_id = self.core.workbench.llm._write_log(
                                audit_ctx, cache_model, status="ok", error_code=None,
                                input_tokens=0, output_tokens=0, latency_ms=1,
                                created_at=_iso(), cache_hit=True,
                                cached_input_tokens=0,
                                origin_log_id=str(cached["origin_log_id"]),
                            )
                            return SimpleNamespace(
                                value=hydrated_cached,
                                invocation=SimpleNamespace(
                                    log_id=cached_log_id, slot="tender_parse",
                                    provider_id=str(getattr(cache_model, "provider_id", "") or ""),
                                    model_id=str(getattr(cache_model, "model_id", "") or ""),
                                    input_tokens=0, output_tokens=0, latency_ms=1,
                                    created_at=_iso(),
                                ),
                                invocation_log_ids=[cached_log_id],
                            )
                except Exception as exc:
                    _LOGGER.warning("tender_batch_cache_read_failed %s", type(exc).__name__)
        caught_exc: WorkbenchLLMError | None = None
        max_unit_attempts = 2 if allow_unit_retry else 1
        unit_attempt = 0
        prior_unit_logs: list[str] = []
        last_unit_exc: InvalidInputError | None = None
        try:
            while True:
                unit_attempt += 1
                attempt_user_msg = base_user_msg
                if unit_attempt > 1:
                    unit_count = len(units_in_batch)
                    uid_range = "U001" if unit_count == 1 else f"U001~U{unit_count:03d}"
                    attempt_user_msg = base_user_msg + (
                        "\n\n[校验纠正] 上次输出的 unit_ids 含有无效或缺失的单元编号。"
                        f"本批仅发送了 {uid_range}（共 {unit_count} 个单元）。"
                        "请重新输出严格 JSON，requirements 中每条的 unit_ids 必须非空且严格属于"
                        "本批已发送的 [Uxxx] 编号，严禁编造或跨批引用。"
                    )
                try:
                    result = self.core.workbench.llm.chat_json_sync(
                        "tender_parse",
                        [ChatMessage("system", system_msg),
                         ChatMessage("user", attempt_user_msg)],
                        schema,
                        context=CallContext(
                            scope, actor, operation_key, task_id=context_task_id, purpose="regular",
                            thinking="none", task_call_kind=call_kind,
                            model_override=tender_model, call_budget=budget,
                            allow_format_retry=(allow_split if unit_attempt == 1 else False),
                            deadline_monotonic=min(parse_deadline, time.monotonic() + attempt_seconds),
                            before_attempt=attempt_hook,
                            assert_active=lambda: self._assert_tender_live(assert_active, parse_deadline),
                            bypass_cache=(bypass_cache or unit_attempt > 1),
                        ),
                        max_output_tokens=None,
                    )
                except WorkbenchLLMError as retry_exc:
                    if unit_attempt == 1:
                        raise
                    if retry_exc.code == "LLM_CALL_BUDGET_EXCEEDED" and last_unit_exc is not None:
                        merged_exc_logs = list(dict.fromkeys([
                            *prior_unit_logs,
                            *((last_unit_exc.details or {}).get("invocation_log_ids") or []),
                        ]))
                        last_unit_exc.details = {
                            **(last_unit_exc.details or {}),
                            "invocation_log_ids": merged_exc_logs,
                        }
                        cast(Any, last_unit_exc)._invocation_log_ids = merged_exc_logs
                        raise last_unit_exc from None
                    merged_err_logs = list(dict.fromkeys([
                        *prior_unit_logs,
                        *((retry_exc.details or {}).get("invocation_log_ids") or []),
                    ]))
                    retry_exc.details = {
                        **(retry_exc.details or {}),
                        "invocation_log_ids": merged_err_logs,
                    }
                    cast(Any, retry_exc)._invocation_log_ids = merged_err_logs
                    cast(Any, retry_exc)._no_recover = True
                    raise
                one_logs = [
                    item for item in (
                        getattr(result, "invocation_log_ids", None)
                        or getattr(result, "attempt_log_ids", None)
                        or [getattr(getattr(result, "invocation", None), "log_id", None)]
                    ) if item
                ]
                sent_units = {f"U{index:03d}": unit
                              for index, unit in enumerate(units_in_batch, start=1)}
                raw_payload = result.value.model_dump(mode="json")
                try:
                    hydrated = self._validate_and_hydrate_batch_result(
                        result.value, kind=kind, is_pdf_doc=is_pdf_doc, parsed=parsed,
                        units_in_batch=units_in_batch, sent_units=sent_units,
                        one_logs=one_logs,
                    )
                except InvalidInputError as val_exc:
                    if (val_exc.field == "unit_ids"
                            and unit_attempt < max_unit_attempts
                            and len(units_in_batch) >= 1
                            and parse_deadline - time.monotonic() >= 10.0
                            and int(getattr(budget, "remaining", 1)) >= 1):
                            prior_unit_logs.extend(one_logs)
                            last_unit_exc = val_exc
                            _LOGGER.warning("tender_batch_unit_ids_retry %s", json_dump({
                                "task_id": context_task_id,
                                "kind": kind,
                                "call_kind": call_kind,
                                "sent_unit_count": len(units_in_batch),
                                "prior_log_ids": list(dict.fromkeys(prior_unit_logs)),
                                "reason": "unit_ids_invalid",
                            }))
                            self._assert_tender_live(assert_active, parse_deadline)
                            # The retry chat_json_sync consumes exactly one budget
                            # slot in llm_client; never reserve a second time here.
                            continue
                    merged_val_logs = list(dict.fromkeys([
                        *prior_unit_logs,
                        *one_logs,
                        *((val_exc.details or {}).get("invocation_log_ids") or []),
                    ]))
                    val_exc.details = {
                        **(val_exc.details or {}),
                        "invocation_log_ids": merged_val_logs,
                    }
                    cast(Any, val_exc)._invocation_log_ids = merged_val_logs
                    raise
                except DomainError:
                    raise
                result = SimpleNamespace(
                    value=hydrated,
                    invocation=result.invocation,
                    attempt_log_ids=getattr(result, "attempt_log_ids", ()),
                    invocation_log_ids=list(dict.fromkeys([*prior_unit_logs, *one_logs])),
                )
                if cache_key_value is not None:
                    try:
                        from core.services.workbench.result_cache import WorkbenchResultCache
                        with self.core.workbench.repo.transaction(scope, actor) as (_p, _c, _r):
                            WorkbenchResultCache(_c, scope).store(
                                "tender_batch", cache_key_value,
                                raw_payload,
                                provider_id=str(getattr(cache_model, "provider_id", "") or ""),
                                model_id=str(getattr(cache_model, "model_id", "") or ""),
                                thinking="none", schema_version=f"tender_{kind}_v2",
                                prompt_version=prompt_version, prompt_override_sha12="",
                                origin_log_id=str(result.invocation.log_id),
                            )
                    except Exception as exc:
                        _LOGGER.warning("tender_batch_cache_write_failed %s", type(exc).__name__)
                return result
        except WorkbenchLLMError as exc:
            if getattr(exc, "_no_recover", False):
                raise
            caught_exc = exc
        if caught_exc is None:
            raise RuntimeError("unexpected batch parse state")
        exc = caught_exc
        if exc.code == "LLM_CALL_BUDGET_EXCEEDED":
            raise exc
        def _as_log_id_seq(raw_ids: Any) -> list[Any]:
            return list(raw_ids) if isinstance(raw_ids, (list, tuple)) else []

        def _single_valid_log_id(raw_ids: Any) -> str | None:
            if not isinstance(raw_ids, (list, tuple)) or len(raw_ids) != 1:
                return None
            candidate = raw_ids[0]
            if not isinstance(candidate, str) or not candidate.strip():
                return None
            return candidate

        attempts = _as_log_id_seq((exc.details or {}).get("invocation_log_ids"))

        def _sleep_backoff(seconds: float) -> None:
            if seconds <= 0:
                return
            remaining = seconds
            deadline = time.monotonic() + seconds
            while remaining > 0:
                self._assert_tender_live(assert_active, parse_deadline)
                step = min(0.25, remaining)
                before = time.monotonic()
                time.sleep(step)
                after = time.monotonic()
                progressed = after - before
                remaining = (deadline - after) if progressed > 0 else (remaining - step)
            self._assert_tender_live(assert_active, parse_deadline)

        def _dispatch_half(
            half_units: Sequence[Any],
            half_budget: Any,
            half_seconds: float,
            *,
            min_remaining_seconds: float = 0.0,
            timeout_exc: WorkbenchLLMError | None = None,
            allow_half_timeout_retry: bool = False,
            min_output_tokens: int = 0,
            split_depth: int = 0,
        ) -> Any:
            def _call_half() -> Any:
                return self._parse_one_batch(
                    scope, actor, operation_key=operation_key, context_task_id=context_task_id,
                    kind=kind, is_pdf_doc=is_pdf_doc, parsed=parsed, addendum_context=addendum_context,
                    tender_model=tender_model, parse_deadline=parse_deadline, assert_active=assert_active,
                    attempt_hook=attempt_hook, units_in_batch=half_units, budget=half_budget,
                    allow_split=(len(half_units) >= 8
                                 and split_depth < MAX_TIMEOUT_SPLIT_DEPTH),
                    call_kind_override=call_kind_override,
                    attempt_seconds=half_seconds, split_timeout=True,
                    min_output_tokens=min_output_tokens, bypass_cache=bypass_cache,
                    allow_unit_retry=False, split_depth=split_depth + 1,
                    single_unit_retry=True,
                )

            def _try_half() -> tuple[Any, WorkbenchLLMError | None]:
                try:
                    return _call_half(), None
                except WorkbenchLLMError as half_exc:
                    return None, half_exc

            self._assert_tender_live(assert_active, parse_deadline)
            if min_remaining_seconds > 0 and parse_deadline - time.monotonic() < min_remaining_seconds:
                raise timeout_exc if timeout_exc is not None else RuntimeError("split deadline remaining guard")
            half_result, caught_half = _try_half()
            if caught_half is None:
                return half_result
            backoff_rounds = ((2.0, 12.0), (6.0, 16.0)) if allow_half_timeout_retry else ()
            for backoff_seconds, entry_min_seconds in backoff_rounds:
                half_log_id = _single_valid_log_id((caught_half.details or {}).get("invocation_log_ids"))
                seen_log_ids = {
                    item.strip() for item in attempts
                    if isinstance(item, str) and item.strip()
                }
                if (caught_half.code != "SETTINGS_PROBE_TIMEOUT"
                        or half_log_id is None
                        or half_log_id.strip() in seen_log_ids):
                    raise caught_half
                attempts.append(half_log_id)
                self._assert_tender_live(assert_active, parse_deadline)
                effective_entry_min = (
                    max(entry_min_seconds, min_remaining_seconds + backoff_seconds)
                    if min_remaining_seconds > 0 else entry_min_seconds
                )
                if parse_deadline - time.monotonic() < effective_entry_min:
                    raise caught_half
                _sleep_backoff(backoff_seconds)
                dispatch_min = max(min_remaining_seconds, 10.0) if min_remaining_seconds > 0 else 10.0
                if parse_deadline - time.monotonic() < dispatch_min:
                    raise caught_half
                half_result, caught_half = _try_half()
                if caught_half is None:
                    return half_result
            raise caught_half

        def _recover_by_split(
            half_seconds: float,
            *,
            min_remaining_seconds: float = 0.0,
            timeout_exc: WorkbenchLLMError | None = None,
            allow_half_timeout_retry: bool = False,
            min_output_tokens: int = 0,
            split_depth: int = 0,
        ) -> Any:
            middle = len(units_in_batch) // 2
            first_half = list(units_in_batch[:middle])
            second_half = list(units_in_batch[middle:])
            try:
                self._assert_tender_live(assert_active, parse_deadline)
                first_budget, second_budget = budget.reserve_pair()
                first = _dispatch_half(
                    first_half, first_budget, half_seconds,
                    min_remaining_seconds=min_remaining_seconds,
                    timeout_exc=timeout_exc,
                    allow_half_timeout_retry=allow_half_timeout_retry,
                    min_output_tokens=min_output_tokens, split_depth=split_depth,
                )
                attempts.extend(
                    getattr(first, "invocation_log_ids", None)
                    or getattr(first, "attempt_log_ids", None)
                    or [first.invocation.log_id]
                )
                second = _dispatch_half(
                    second_half, second_budget, half_seconds,
                    min_remaining_seconds=min_remaining_seconds,
                    timeout_exc=timeout_exc,
                    allow_half_timeout_retry=allow_half_timeout_retry,
                    min_output_tokens=min_output_tokens, split_depth=split_depth,
                )
            except Exception as split_exc:
                merged_logs = list(dict.fromkeys(
                    item for item in [
                        *attempts,
                        *_as_log_id_seq((getattr(split_exc, "details", None) or {}).get("invocation_log_ids")),
                        *_as_log_id_seq(getattr(split_exc, "_invocation_log_ids", None)),
                    ]
                    if isinstance(item, str) and item.strip()
                ))
                if isinstance(split_exc, DomainError) and merged_logs:
                    split_exc.details = {**(split_exc.details or {}), "invocation_log_ids": merged_logs}
                if merged_logs:
                    cast(Any, split_exc)._invocation_log_ids = merged_logs
                raise
            return SimpleNamespace(
                value=_AIEnvelope(
                    timeline=_merge_ai_timelines([first.value.timeline, second.value.timeline]),
                    requirements=[*first.value.requirements, *second.value.requirements],
                    addendum_diffs=[*first.value.addendum_diffs, *second.value.addendum_diffs],
                ),
                invocation=first.invocation,
                invocation_log_ids=list(dict.fromkeys(
                    item for item in [
                        *attempts,
                        *(getattr(second, "invocation_log_ids", None)
                          or getattr(second, "attempt_log_ids", None)
                          or [second.invocation.log_id]),
                    ]
                    if isinstance(item, str) and item.strip()
                )),
            )

        if exc.code == "SETTINGS_PROBE_TIMEOUT" and split_timeout:
            parent_log_id = _single_valid_log_id((exc.details or {}).get("invocation_log_ids"))
            remaining = parse_deadline - time.monotonic()
            if (len(units_in_batch) == 1 and single_unit_retry
                    and split_depth >= 2 and remaining >= 30.0):
                retry_seconds = min(SINGLE_UNIT_RETRY_SECONDS, remaining - 5.0)
                try:
                    retried = self._parse_one_batch(
                        scope, actor, operation_key=operation_key,
                        context_task_id=context_task_id, kind=kind, is_pdf_doc=is_pdf_doc,
                        parsed=parsed, addendum_context=addendum_context,
                        tender_model=tender_model, parse_deadline=parse_deadline,
                        assert_active=assert_active, attempt_hook=attempt_hook,
                        units_in_batch=units_in_batch, budget=budget, allow_split=False,
                        call_kind_override=call_kind_override,
                        attempt_seconds=retry_seconds, split_timeout=False,
                        min_output_tokens=min_output_tokens, bypass_cache=bypass_cache,
                        allow_unit_retry=False, split_depth=split_depth,
                        single_unit_retry=False,
                    )
                except WorkbenchLLMError as retry_exc:
                    retry_exc.details = {
                        **(retry_exc.details or {}),
                        "invocation_log_ids": list(dict.fromkeys([
                            *attempts,
                            *((retry_exc.details or {}).get("invocation_log_ids") or []),
                        ])),
                    }
                    raise
                return SimpleNamespace(
                    value=retried.value, invocation=retried.invocation,
                    invocation_log_ids=list(dict.fromkeys([
                        *attempts, *(getattr(retried, "invocation_log_ids", None)
                                     or getattr(retried, "attempt_log_ids", None)
                                     or [retried.invocation.log_id]),
                    ])),
                )
            if (parent_log_id is None or not allow_split or len(units_in_batch) < 2
                    or remaining < 10.0 or split_depth >= MAX_TIMEOUT_SPLIT_DEPTH):
                raise exc
            return _recover_by_split(
                HALF_ATTEMPT_SECONDS,
                min_remaining_seconds=10.0,
                timeout_exc=exc,
                allow_half_timeout_retry=True,
                split_depth=split_depth,
            )
        if (exc.code in {"SETTINGS_PROBE_TIMEOUT", "SETTINGS_UPSTREAM_UNREACHABLE", "UPSTREAM_RATE_LIMITED"}
                and allow_split and len(attempts) <= 1
                and parse_deadline - time.monotonic() >= 10.0):
            try:
                retry = self._parse_one_batch(
                    scope, actor, operation_key=operation_key, context_task_id=context_task_id,
                    kind=kind, is_pdf_doc=is_pdf_doc, parsed=parsed, addendum_context=addendum_context,
                    tender_model=tender_model, parse_deadline=parse_deadline, assert_active=assert_active,
                    attempt_hook=attempt_hook, units_in_batch=units_in_batch, budget=budget,
                    allow_split=False, call_kind_override=call_kind_override,
                    attempt_seconds=HALF_ATTEMPT_SECONDS if split_timeout else attempt_seconds,
                    split_timeout=False, bypass_cache=bypass_cache, allow_unit_retry=False,
                    split_depth=split_depth, single_unit_retry=False,
                )
            except WorkbenchLLMError as retry_exc:
                retry_exc.details = {
                    **(retry_exc.details or {}),
                    "invocation_log_ids": list(dict.fromkeys([
                        *attempts, *((retry_exc.details or {}).get("invocation_log_ids") or []),
                    ])),
                }
                raise
            return SimpleNamespace(
                value=retry.value,
                invocation=retry.invocation,
                invocation_log_ids=[
                    *(exc.details.get("invocation_log_ids") or []),
                    *(getattr(retry, "invocation_log_ids", None)
                      or getattr(retry, "attempt_log_ids", None)
                      or [retry.invocation.log_id]),
                ],
            )
        if (not allow_split
                or exc.code not in {"OUTPUT_TOKEN_LIMIT_EXCEEDED", "LLM_SCHEMA_VALIDATION_FAILED"}
                or len(units_in_batch) <= 1 or len(attempts) > 1
                or parse_deadline - time.monotonic() < 10.0):
            raise exc
        return _recover_by_split(
            HALF_ATTEMPT_SECONDS if split_timeout else attempt_seconds,
            min_remaining_seconds=10.0,
            timeout_exc=exc,
            min_output_tokens=0,
            split_depth=split_depth,
        )
    def _collect_supplement_targets(
        self,
        source_for_missing: Sequence[Any],
        covered_lines: Sequence[_AIRequirement],
    ) -> tuple[list[Any], list[tuple[str, Any, str, tuple[int, int] | None]]]:
        from types import SimpleNamespace

        supplemental_units: list[Any] = []
        required_checks: list[tuple[str, Any, str, tuple[int, int] | None]] = []
        seen_supp_keys: set[tuple[Any, ...]] = set()
        seen_split_unit_ids: set[int] = set()
        for unit in source_for_missing:
            skey = _slice_key_for(unit)
            sig = _unit_coord_signature(getattr(unit, "source_cell_coords", None))
            is_split_req_cell = bool(
                getattr(unit, "is_word_structured", False)
                and getattr(unit, "word_req_cell_mode", False)
                and int(getattr(unit, "slice_total", 1) or 1) > 1
            )
            is_word_must = bool(
                getattr(unit, "is_word_structured", False) and getattr(unit, "must_extract", False)
            )
            if is_word_must or is_split_req_cell:
                required_checks.append(("word", unit, "", None))
                if _extract_word_covered(unit, covered_lines):
                    continue
                supp_key = ("word", sig, skey, compact(str(getattr(unit, "raw_text", "") or "")))
                if supp_key in seen_supp_keys:
                    continue
                seen_supp_keys.add(supp_key)
                supplemental_units.append(unit)
                continue
            is_split_unit = int(getattr(unit, "slice_total", 1) or 1) > 1
            raw_unit_text = str(getattr(unit, "raw_text", "") or "")
            unit_base = int(getattr(unit, "slice_start", 0) or 0)
            line_cursor = 0
            for raw_line in raw_unit_text.splitlines():
                found_at = raw_unit_text.find(raw_line, line_cursor)
                if found_at >= 0:
                    line_cursor = found_at + len(raw_line)
                    t_start = unit_base + found_at
                    t_end = t_start + len(raw_line)
                else:
                    t_start = unit_base
                    t_end = unit_base + len(raw_line)
                stripped_line = _strip_page_noise(raw_line)
                clean = _normalize_quote([stripped_line])
                if "★" not in clean or _looks_like_noise(clean, set()):
                    continue
                target_span: tuple[int, int] | None = None if is_split_unit else (t_start, t_end)
                required_checks.append(("star", unit, clean, target_span))
                if _star_slice_covered(
                    unit, clean, covered_lines, is_split_unit=is_split_unit, target_span=target_span,
                ):
                    continue
                star_key = (
                    "star",
                    str(getattr(unit, "chapter_id", "") or ""),
                    str(getattr(unit, "page_or_section", "") or ""),
                    sig,
                    getattr(unit, "physical_index", None),
                    t_start,
                    t_end,
                    compact(clean),
                )
                if star_key in seen_supp_keys:
                    continue
                seen_supp_keys.add(star_key)
                if is_split_unit and id(unit) in seen_split_unit_ids:
                    # A split unit carrying several uncovered ★ lines is
                    # re-dispatched once; repeat line hits are covered by the
                    # unit-level extraction.
                    continue
                if is_split_unit:
                    seen_split_unit_ids.add(id(unit))
                supplemental_units.append(unit if is_split_unit else SimpleNamespace(
                    raw_text=stripped_line or clean,
                    verification_method=getattr(unit, "verification_method", ""),
                    table_product_header=getattr(unit, "table_product_header", None),
                    chapter_id=getattr(unit, "chapter_id", None),
                    chapter_path=getattr(unit, "chapter_path", ""),
                    chapter_classification=getattr(unit, "chapter_classification", None),
                    requirement_domain=getattr(unit, "requirement_domain", "technical"),
                    section_path=(
                        getattr(unit, "chapter_path", None)
                        or getattr(unit, "section_path", None)
                        or getattr(unit, "page_or_section", "")
                    ),
                    page_or_section=getattr(unit, "page_or_section", ""),
                    product_candidates=list(getattr(unit, "product_candidates", ()) or ()),
                    evidence_spans=list(getattr(unit, "evidence_spans", ()) or ()),
                    source_cell_coords=(
                        dict(coords)
                        if isinstance((coords := getattr(unit, "source_cell_coords", None)), dict)
                        else None
                    ),
                    source_segments=list(getattr(unit, "source_segments", ()) or ()),
                    is_word_structured=bool(getattr(unit, "is_word_structured", False)),
                    word_req_cell_mode=bool(getattr(unit, "word_req_cell_mode", False)),
                    is_companion_only=bool(getattr(unit, "is_companion_only", False)),
                    must_extract=bool(getattr(unit, "must_extract", False)),
                    physical_index=getattr(unit, "physical_index", None),
                    slice_start=t_start,
                    slice_end=t_end,
                    slice_index=getattr(unit, "slice_index", 1),
                    slice_total=getattr(unit, "slice_total", 1),
                    parent_unit=getattr(unit, "parent_unit", None),
                    ordinal=getattr(unit, "ordinal", len(supplemental_units) + 1),
                ))
        return supplemental_units, required_checks

