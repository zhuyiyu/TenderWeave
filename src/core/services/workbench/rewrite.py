"""Selection rewrite suggestions, apply and undo (R-07)."""
from __future__ import annotations
import difflib
import hashlib
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from xml.sax.saxutils import escape
from core.errors import InvalidInputError, NotFoundError
from core.models import ActorContext, Scope
from core.services.workbench.artifacts import build_docx, validate_blocks
from core.services.workbench.repository import (
    StaleRevisionError, iso, iso_add_seconds, json_dump, json_load, new_id,
)
from core.services.workbench.editor import _inherit_editor_metadata
from core.contracts.workbench_documents import BasisQuote, Drift
_INJECTION_RE = re.compile(r"(?:忽略.{0,8}确认|跳过.{0,8}拍板|直接写入|system\s*prompt|developer\s*message)", re.I)
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:年|个月|天|小时|分钟|%|台|套|个|GB|TB|Mbps|Gbps)?")
_REWRITE_BANNED_RE = re.compile(
    r"确保|保证(?!期|条款|金)|绝对|100%|必将|将会|我方将|我们将|我司将|"
    r"我方承诺|我司承诺|保证达到|完全满足|无条件满足")


def _sanitize_rewrite_terms(text: str) -> str:
    value = str(text or "")
    value = value.replace("保证达到", "达到").replace("我方承诺", "我方").replace("我司承诺", "我方")
    value = value.replace("完全满足", "满足").replace("无条件满足", "满足")
    value = re.sub(r"保证(?!期|条款|金)", "保障", value)
    for old, new in (("确保", "保障"), ("绝对", "严格"), ("必将", "将"), ("将会", "将"),
                     ("我方将", "我方"), ("我们将", "我方"), ("我司将", "我方")):
        value = value.replace(old, new)
    return value
# TOKEN-B01: a single rewrite request must stay inside one natural model
# response, otherwise the model compresses an 11.9k selection into a summary.
REWRITE_CHUNK_CHARS = 2200


class _RewriteOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        if "rewritten_text" not in data:
            for key in ("content", "text", "revised_text"):
                if key in data:
                    data["rewritten_text"] = data.pop(key)
                    break
        if not isinstance(data.get("basis"), list):
            data["basis"] = []
        if not isinstance(data.get("drift_check"), dict):
            data["drift_check"] = None
        if data.get("rationale") is None:
            data["rationale"] = ""
        return data
    rewritten_text: str | None = None
    replacements: list[str] | None = None
    rationale: str = ""
    basis_quotes: list[str] = Field(default_factory=list)
    basis: list[dict[str, Any]] = Field(default_factory=list)
    drift_check: dict[str, Any] | None = None

    @field_validator("basis_quotes", mode="before")
    @classmethod
    def string_quotes(cls, value):
        return [str(item) for item in value or [] if isinstance(item, (str, int, float))]

    @field_validator("replacements", mode="before")
    @classmethod
    def string_replacements(cls, value):
        if not isinstance(value, list):
            return value
        result = []
        for item in value:
            if isinstance(item, str):
                result.append(item)
            elif isinstance(item, dict):
                text = item.get("text", item.get("replacement"))
                if isinstance(text, str):
                    result.append(text)
            elif isinstance(item, (int, float)):
                result.append(str(item))
        return result

    @model_validator(mode="after")
    def has_text(self) -> _RewriteOut:
        if not self.rewritten_text and not self.replacements:
            raise ValueError("缺少改写文本")
        return self


def _clean_basis(values: Any) -> list[dict[str, Any]]:
    from core.services.workbench.llm_client import _sanitize_for_model
    cleaned = []
    if not isinstance(values, list):
        return cleaned
    for item in values:
        if not isinstance(item, dict):
            continue
        try:
            cleaned.append(BasisQuote.model_validate(_sanitize_for_model(BasisQuote, item)).model_dump(mode="json"))
        except Exception:
            continue
    return cleaned


def _clean_drift(value: Any) -> dict[str, Any] | None:
    from core.services.workbench.llm_client import _sanitize_for_model
    if not isinstance(value, dict):
        return None
    try:
        return Drift.model_validate(_sanitize_for_model(Drift, value)).model_dump(mode="json")
    except Exception:
        return None


def _clean_meta(meta: Any) -> dict[str, Any]:
    raw = meta if isinstance(meta, dict) else {}
    mode = raw.get("rewrite_mode")
    if mode not in {"fit_scoring", "de_fluff", "add_detail", "verify_basis", "custom"}:
        mode = None
    diff_ops = []
    for item in raw.get("diff_ops") or []:
        if not isinstance(item, dict) or item.get("op") not in {"same", "delete", "insert"}:
            continue
        try:
            diff_ops.append({"segment_index": max(0, int(item.get("segment_index", 0))),
                             "op": item["op"], "text": str(item.get("text") or "")})
        except Exception:
            continue
    return {
        "rewrite_mode": mode,
        "rewritten_text": str(raw.get("rewritten_text") or ""),
        "replacements": [str(item) for item in raw.get("replacements") or [] if isinstance(item, str)],
        "diff_ops": diff_ops,
        "rationale": str(raw.get("rationale") or "").replace("fit_scoring", "贴合评分项")
        .replace("verify_basis", "核对招标依据").replace("de_fluff", "去套话精简")
        .replace("add_detail", "补充可核细节").replace("custom", "自定义改写"),
        "basis_quotes": [str(item) for item in raw.get("basis_quotes") or [] if isinstance(item, str)],
        "basis": _clean_basis(raw.get("basis")),
        "drift_check": _clean_drift(raw.get("drift_check")),
        "applied_revision": raw.get("applied_revision") if isinstance(raw.get("applied_revision"), int) else None,
        "instruction": raw.get("instruction"),
        "applied_blocks": raw.get("applied_blocks") if isinstance(raw.get("applied_blocks"), dict) else None,
    }


@dataclass(frozen=True)
class _RewriteUnit:
    """One model-visible rewrite atom; segments may split into several atoms."""

    segment_index: int
    text: str
    separator_after: str = ""


class RewriteMixin:
    core: Any
    repo: Any
    _editor: Any
    artifacts: Any

    @classmethod
    def _rewrite_units(cls, originals: list[str], chunk_chars: int) -> list[_RewriteUnit]:
        units: list[_RewriteUnit] = []
        for index, text in enumerate(originals):
            pieces = [text] if len(text) <= chunk_chars else cls._split_by_sentence(text, chunk_chars)
            for piece in pieces:
                if piece:
                    trailing = re.search(r"\s*$", piece)
                    units.append(_RewriteUnit(
                        index, piece, trailing.group(0) if trailing else ""))
        return units

    @staticmethod
    def _split_by_sentence(text: str, limit: int) -> list[str]:
        """Split an oversized segment on sentence boundaries, never mid-sentence."""
        limit = max(500, int(limit))
        pieces = [part for part in re.split(r"(?<=[。！？；;.!?\n])", text) if part]
        chunks: list[str] = []
        current = ""
        for piece in pieces:
            while len(piece) > limit:
                if current:
                    chunks.append(current)
                    current = ""
                chunks.append(piece[:limit])
                piece = piece[limit:]
            if current and len(current) + len(piece) > limit:
                chunks.append(current)
                current = ""
            current += piece
        if current:
            chunks.append(current)
        return chunks or [text[:limit]]

    @staticmethod
    def _join_rewrite_parts(parts: list[str]) -> str:
        joined = ""
        for part in parts:
            if (joined and part and joined[-1].isascii() and joined[-1].isalnum()
                    and part[0].isascii() and part[0].isalnum()):
                joined += " "
            joined += part
        return joined

    def _stitch_rewrite_units(self, units: list[_RewriteUnit], values: list[str],
                              segment_count: int) -> list[str]:
        """Rebuild exactly one replacement per original segment (strict 1:1)."""
        if len(values) != len(units):
            raise InvalidInputError("模型返回的段落数与选区不一致，请重新生成", field="rewrite_mode")
        by_segment: dict[int, list[str]] = {}
        for unit, value in zip(units, values, strict=True):
            text = str(value or "")
            if not text.strip():
                raise InvalidInputError("模型返回了空改写段落，请重新生成", field="rewrite_mode")
            if unit.separator_after and not text.endswith(unit.separator_after):
                text = text.rstrip() + unit.separator_after
            by_segment.setdefault(unit.segment_index, []).append(text)
        missing = [index for index in range(segment_count)
                   if not self._join_rewrite_parts(by_segment.get(index, [])).strip()]
        if missing:
            raise InvalidInputError("模型返回的段落数与选区不一致，请重新生成", field="rewrite_mode",
                                    details={"missing_segment_indexes": missing[:20]})
        return [self._join_rewrite_parts(by_segment[index]) for index in range(segment_count)]

    def _select_replacements(self, value: _RewriteOut, originals: list[str]) -> list[str]:
        if value.replacements is not None:
            replacements = [str(item) for item in value.replacements]
        else:
            replacements = str(value.rewritten_text or "").split("\n")
        if len(replacements) != len(originals):
            if len(originals) == 1:
                replacements = [str(value.rewritten_text or "\n".join(replacements))]
            else:
                raise InvalidInputError("模型返回的段落数与选区不一致，请重新生成", field="rewrite_mode")
        if any(not item.strip() for item in replacements):
            raise InvalidInputError("模型返回了空改写段落，请重新生成", field="rewrite_mode")
        return replacements

    def suggest_rewrite(self, scope: Scope, actor: ActorContext, kind: str, target_id: str,
                        body) -> dict[str, Any]:
        if kind not in {"module", "assembly"}:
            raise NotFoundError("编辑对象类型不合法", field="kind")
        prompt_bundle = self.core.settings.operation_writing_prompt(
            "inline_rewrite", getattr(body, "custom_instruction", None))
        with self.repo.open(scope, actor) as (_, conn, _repo):
            current = self._editor(conn, scope, kind, target_id, None)
            if current["revision"] != body.expected_revision:
                raise StaleRevisionError("文档已更新，请重新选择后再改写",
                                         details={"current_revision": current["revision"]})
            block_map = {block["block_id"]: block for block in current["blocks"]}
            originals = []
            for segment in body.selection.segments:
                block = block_map.get(segment.block_id)
                if block is None or segment.end > len(block["text"]) or block["text"][segment.start:segment.end] != segment.expected_text:
                    raise InvalidInputError("选区已漂移，请重新选择", field="selection")
                originals.append(segment.expected_text)
            original = "\n".join(originals)
            if _INJECTION_RE.search(original) or (body.custom_instruction and _INJECTION_RE.search(body.custom_instruction)):
                raise InvalidInputError("选区包含试图改变操作流程的内容，请删除后再试", field="selection")
            context_blocks = []
            for segment in body.selection.segments:
                block = block_map.get(segment.block_id) or {}
                context_blocks.append({"block_id": segment.block_id, "text": block.get("text", ""),
                                       "start": segment.start, "end": segment.end})
        instruction = body.rewrite_mode or body.instruction or "concise"
        legacy_instruction = {"de_fluff": "concise", "add_detail": "expand_details"}.get(instruction, instruction)
        public_mode = {"concise": "de_fluff", "expand_details": "add_detail"}.get(instruction, instruction)
        rationale = ""
        basis_quotes: list[str] = []
        basis: list[dict[str, Any]] = []
        model_drift: dict[str, Any] | None = None
        from core.services.workbench.llm_client import CallContext, ChatMessage, _sanitize_for_model
        from core.services.workbench.adaptive_llm import (
            AdaptiveResult, ProseChunk, RetryHint, bisect_call_limit,
            run_prose_with_continuation, run_structured_with_bisect,
        )
        from core.services.settings import DEFAULT_CONTEXT_WINDOW
        rewrite_deadline = time.monotonic() + 600.0
        try:
            rewrite_model = self.core.settings.resolve_workbench_model(
                "draft_rewrite", purpose="regular")
            context_window = int(getattr(rewrite_model, "context_window", 0)
                                 or DEFAULT_CONTEXT_WINDOW)
        except Exception:
            context_window = DEFAULT_CONTEXT_WINDOW
        # Never let one request carry a whole 10k+ selection: split on paragraph
        # and sentence boundaries first, then stitch back 1:1.
        chunk_chars = max(1200, min(REWRITE_CHUNK_CHARS,
                                    int(context_window * 0.25 * 2.5)))
        units = self._rewrite_units(originals, chunk_chars)
        unit_logs: list[str] = []
        rewrite_values: list[str] = []
        rewrite_warnings: list[str] = []

        def _rewrite_messages(texts: Sequence[str], previous_context: str, *,
                              anchor: str | None = None, compact: bool = False,
                              force_full: bool = False,
                              missing_ids: Sequence[str] = (),
                              extra_instruction: str | None = None) -> list[Any]:
            prompt = {
                "instruction": instruction,
                "context": context_blocks,
                "selection_count": len(texts),
                "previous_context": previous_context[-300:],
            }
            if compact:
                prompt["context"] = []
            continuation = ""
            if anchor:
                continuation = ("<CONTINUE_FROM>" + escape(anchor) + "</CONTINUE_FROM>\n"
                                "上文已改写至锚点末尾，禁止重复，直接从锚点后继续改写同一段。\n")
            return [
                ChatMessage("system", "你只改写所选文字，不编造未在上下文出现的新数值、型号、期限或责任主体；"
                                      "五条指令必须保持原技术参数、单位、时限与履约主体，缺证据时插入【待补充：...】。"
                                      "输出字段 rewritten_text 或 replacements、rationale、basis_quotes、basis、drift_check。"
                                      + ("必须逐句完整改写，保留全部信息点与句子数量，禁止概括、压缩或省略。" if force_full else "")
                                      + ("只输出核心改写文本，字段最简。" if compact else "")
                                      + (("必须逐条保留以下原文编号，不得遗漏：" +
                                          "、".join(str(item) for item in missing_ids[:25]))
                                         if missing_ids else "")),
                ChatMessage("user", (prompt_bundle.block + "\n" if prompt_bundle.block else "")
                            + continuation
                            + "按指令改写以下选区；多段时 replacements 与选区一一对应。\n"
                            + "严禁输出禁语或未来时（确保/保证/绝对/100%/必将/将会等）；"
                            + "必须产生实质措辞优化，不得原样照抄。\n"
                            + (f"{extra_instruction}\n" if extra_instruction else "")
                            + escape(__import__("json").dumps(prompt, ensure_ascii=False))
                            + "\n<SELECTED_TEXT>\n" + escape("\n".join(texts)) + "\n</SELECTED_TEXT>"),
            ]

        def _collect(value: _RewriteOut) -> None:
            nonlocal rationale, basis_quotes, basis, model_drift
            if not rationale and str(value.rationale or "").strip():
                rationale = str(value.rationale or "").strip()
            basis_quotes.extend(str(item) for item in value.basis_quotes if isinstance(item, str))
            basis.extend(_clean_basis(value.basis))
            drift_value = _clean_drift(value.drift_check)
            if drift_value and (model_drift is None or drift_value.get("requires_human_confirm")):
                model_drift = drift_value

        def _dispatch(texts: Sequence[str], previous: str, hint: RetryHint, *,
                      force_full: bool = False,
                      missing_ids: Sequence[str] = (),
                      extra_instruction: str | None = None) -> tuple[_RewriteOut, list[str], tuple[str, ...]]:
            response = self.core.workbench.llm.chat_json_sync(
                "draft_rewrite",
                _rewrite_messages(texts, previous, compact=hint.lean,
                                  force_full=force_full, missing_ids=missing_ids,
                                  extra_instruction=extra_instruction),
                _RewriteOut,
                context=CallContext(scope, actor, body.operation_key, purpose="regular",
                                    thinking="none",
                                    deadline_monotonic=rewrite_deadline,
                                    **prompt_bundle.call_fields()),
                max_output_tokens=None,
            )
            raw = response.value if isinstance(response.value, dict) else (
                response.value.model_dump(mode="python")
                if isinstance(response.value, BaseModel) else response.value)
            value = _RewriteOut.model_validate(_sanitize_for_model(_RewriteOut, raw))
            replacements = self._select_replacements(value, list(texts))
            logs = tuple(getattr(response, "attempt_log_ids", ()) or ()) or (
                str(getattr(response.invocation, "log_id", "") or ""),)
            return value, replacements, logs

        def _invoke(indices: Sequence[int], hint: RetryHint) -> AdaptiveResult[list[str]]:
            texts = [units[index].text for index in indices]
            previous = units[max(0, indices[0] - 1)].text if indices and indices[0] > 0 else ""
            value, replacements, logs = _dispatch(texts, previous, hint)
            source_chars = sum(len(item) for item in texts)
            output_chars = sum(len(item) for item in replacements)
            trimmed_mode = instruction in {"concise", "de_fluff"}
            id_pattern = r"(?:R2-\d{3,}|REQ-\d{3,}|[A-Z]{2,}-\d{2,})"
            source_ids = set(re.findall(id_pattern, "\n".join(texts)))
            output_ids = set(re.findall(id_pattern, "\n".join(replacements)))
            ids_lost = bool(source_ids - output_ids)
            chars_too_short = (
                not trimmed_mode and source_chars >= 800
                and output_chars < int(source_chars * 0.80)
            )
            fidelity_lost = ids_lost or chars_too_short
            if hint.attempt == 0 and fidelity_lost:
                missing_ids = sorted(source_ids - output_ids)
                retry_value, retry_replacements, retry_logs = _dispatch(
                    texts, previous, hint, force_full=True,
                    missing_ids=missing_ids)
                retry_chars = sum(len(item) for item in retry_replacements)
                retry_ids = set(re.findall(
                    id_pattern, "\n".join(retry_replacements)))
                retry_ids_lost = bool(source_ids - retry_ids)
                retry_chars_short = (
                    not trimmed_mode and source_chars >= 800
                    and retry_chars < int(source_chars * 0.80))
                if not retry_ids_lost and not retry_chars_short:
                    value, replacements = retry_value, retry_replacements
                    logs = tuple(dict.fromkeys((*logs, *retry_logs)))
                    fidelity_lost = False
            if fidelity_lost and len(texts) > 1:
                middle = len(texts) // 2
                left = _invoke(indices[:middle], hint)
                right = _invoke(indices[middle:], hint)
                return AdaptiveResult(
                    [*left.value, *right.value],
                    tuple(dict.fromkeys((*left.invocation_log_ids,
                                         *right.invocation_log_ids))))
            if fidelity_lost and len(texts) == 1 and len(texts[0]) >= 500:
                fragments = self._split_by_sentence(
                    texts[0], max(500, len(texts[0]) // 2))
                if len(fragments) > 1:
                    def _invoke_fragments(parts, frag_hint):
                        _frag_value, frag_replacements, frag_logs = _dispatch(
                            list(parts), previous, frag_hint, force_full=True)
                        return AdaptiveResult(frag_replacements, frag_logs)

                    adaptive = run_structured_with_bisect(
                        fragments, _invoke_fragments,
                        lambda left, right: [*left, *right],
                        deadline_monotonic=rewrite_deadline,
                        max_calls=bisect_call_limit(len(fragments)),
                        label="选区改写单块保真二分")
                    merged_text = "".join(adaptive.value)
                    merged_ids = set(re.findall(id_pattern, merged_text))
                    # A-R3-02 / L-12: the fragment merge is another model
                    # boundary, so the ids of the single block must be re-checked
                    # against the stitched output instead of trusting the
                    # per-fragment results; a still-lost id fails closed below.
                    if source_ids - merged_ids:
                        fidelity_lost = True
                    else:
                        logs = tuple(dict.fromkeys((*logs, *adaptive.invocation_log_ids)))
                        replacements = [merged_text]
                        fidelity_lost = False
            if fidelity_lost:
                from core.services.workbench.llm_client import WorkbenchLLMError
                raise WorkbenchLLMError(
                    "改写结果遗漏原文条目或篇幅明显不足，未保存压缩稿",
                    code="REWRITE_FIDELITY_LOST", retryable=False,
                )
            _collect(value)
            return AdaptiveResult(replacements, logs)

        def _invoke_prose(texts: Sequence[str], anchor: str | None, hint: RetryHint) -> ProseChunk:
            messages = _rewrite_messages(texts, "", anchor=anchor, compact=hint.lean)
            response = self.core.workbench.llm.chat_text_sync(
                "draft_rewrite",
                [messages[0], ChatMessage("user", messages[-1].content
                                           + "\n只输出改写后的正文，不要 JSON。")],
                context=CallContext(scope, actor, f"{body.operation_key}:continue",
                                    purpose="regular", thinking="none",
                                    deadline_monotonic=rewrite_deadline,
                                    **prompt_bundle.call_fields()),
                max_output_tokens=None,
            )
            logs = tuple(getattr(response, "attempt_log_ids", ()) or ()) or (
                str(getattr(response.invocation, "log_id", "") or ""),)
            return ProseChunk(str(response.value or ""), logs)

        position = 0
        while position < len(units):
            batch: list[int] = []
            batch_chars = 0
            while position < len(units) and (
                    not batch or batch_chars + len(units[position].text) <= chunk_chars):
                batch.append(position)
                batch_chars += len(units[position].text)
                position += 1
            try:
                adaptive = run_structured_with_bisect(
                    batch, _invoke, lambda left, right: [*left, *right],
                    deadline_monotonic=rewrite_deadline,
                    max_calls=bisect_call_limit(len(batch)),
                    label="选区改写",
                )
                rewrite_values.extend(adaptive.value)
                unit_logs.extend(adaptive.invocation_log_ids)
            except Exception as exc:
                from core.services.workbench.llm_client import WorkbenchLLMError
                if (not isinstance(exc, WorkbenchLLMError)
                        or exc.code != "OUTPUT_TOKEN_LIMIT_EXCEEDED"):
                    raise
                if len(batch) != 1:
                    raise
                continued = run_prose_with_continuation(
                    [units[batch[0]].text], _invoke_prose,
                    deadline_monotonic=rewrite_deadline,
                    max_calls=bisect_call_limit(1),
                    label="选区改写续写")
                rewrite_values.append(continued.value)
                unit_logs.extend(continued.invocation_log_ids)
                rewrite_warnings.extend(continued.warnings)
        replacements = self._stitch_rewrite_units(units, rewrite_values, len(originals))
        no_change_mode = public_mode in {"fit_scoring", "de_fluff", "custom"}
        def _needs_rewrite_retry(items: list[str]) -> bool:
            banned = any(_REWRITE_BANNED_RE.search(item) for item in items)
            unchanged = no_change_mode and any(
                item == original for item, original in zip(items, originals, strict=False))
            return banned or unchanged
        if (_needs_rewrite_retry(replacements)
                and sum(len(item) for item in originals) <= chunk_chars
                and rewrite_deadline - time.monotonic() > 5.0):
            _retry_value, retry_replacements, retry_logs = _dispatch(
                list(originals), "",
                RetryHint(attempt=1, deadline_monotonic=rewrite_deadline),
                extra_instruction=("上一次输出仍含禁语、未来时或与原句逐字相同；"
                                   "请删除确保/保证/绝对/100%/必将/将会等表述，并必须产生实质措辞优化，不得原样照抄。"))
            replacements = retry_replacements
            unit_logs.extend(retry_logs)
        replacements = [_sanitize_rewrite_terms(item) for item in replacements]
        unchanged_final = (no_change_mode and any(
            item == original for item, original in zip(replacements, originals, strict=False)))
        if not rationale:
            action_name = {"fit_scoring": "贴合评分项", "de_fluff": "去套话精简",
                           "add_detail": "补充可核细节", "verify_basis": "核对招标依据",
                           "custom": "按自定义要求"}.get(public_mode, "按指令")
            rationale = f"已{action_name}改写，保留原技术参数、单位、期限与责任主体；未在依据中出现的内容不擅自扩写。"
        for internal, chinese in (("fit_scoring", "贴合评分项"), ("verify_basis", "核对招标依据"),
                                  ("de_fluff", "去套话精简"), ("add_detail", "补充可核细节"),
                                  ("custom", "自定义改写")):
            rationale = rationale.replace(internal, chinese)
        basis_quotes = list(dict.fromkeys(basis_quotes))
        basis = _clean_basis([item for item in basis if isinstance(item, dict)])
        proposed = "\n".join(replacements)
        from core.services.workbench.slice3 import drift_guard
        drift = drift_guard(original, proposed)
        if model_drift and model_drift.get("requires_human_confirm"):
            drift["requires_human_confirm"] = True
            details = model_drift.get("drift_details") or []
            drift["drift_details"] = list(dict.fromkeys([*drift["drift_details"], *[str(item) for item in details]]))
        risks = [{"code": "REWRITE_PARTIAL_CONTINUATION", "summary": item}
                 for item in rewrite_warnings]
        if unchanged_final:
            risks.append({"code": "REWRITE_NO_CHANGE",
                          "summary": "改写未产生实质措辞变化，请调整选区或指令后重试"})
        if drift["requires_human_confirm"]:
            risks.append({"code": "REWRITE_DRIFT_CONFIRM_REQUIRED",
                          "summary": "；".join(drift["drift_details"])})
        if instruction == "expand_details" or instruction == "add_detail":
            for item in replacements:
                if "【待补充" not in item and not re.search(r"[Ee][Vv][Ii][Dd]-|\[\[REF:", item):
                    risks.append({"code": "REWRITE_PLACEHOLDER_REQUIRED",
                                  "summary": "补充细节缺少可回查证据，已提示待补充"})
                    break
        # Per-segment server-side Unicode codepoint diff. The legacy whole
        # selection diff remains for older clients.
        diff = []
        diff_ops = []
        for segment_index, (before, after) in enumerate(zip(originals, replacements, strict=False)):
            for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, before, after).get_opcodes():
                if op == "equal":
                    item = {"op": "same", "text": before[i1:i2]}
                elif op in {"delete", "replace"}:
                    item = {"op": "delete", "text": before[i1:i2]}
                    if op == "replace":
                        diff_ops.append({"segment_index": segment_index, **item})
                        item = {"op": "insert", "text": after[j1:j2]}
                else:
                    item = {"op": "insert", "text": after[j1:j2]}
                diff_ops.append({"segment_index": segment_index, **item})
                diff.append(item)
        suggestion_id = new_id("SUG")
        expires = iso_add_seconds(600)
        meta = _clean_meta({"rewrite_mode": public_mode, "instruction": legacy_instruction,
                            "rewritten_text": proposed, "replacements": replacements,
                            "diff_ops": diff_ops, "rationale": rationale, "basis_quotes": basis_quotes,
                            "basis": basis, "drift_check": drift})
        request = {"expected_revision": body.expected_revision, "selection": body.selection.model_dump(mode="json"),
                   "instruction": instruction, "custom_instruction": body.custom_instruction,
                   "prompt_settings_revision": prompt_bundle.settings_revision}
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "rewrite.suggest", body.operation_key, request)
            if previous:
                return previous
            conn.execute(
                """INSERT INTO rewrite_suggestions(
                       project_id,lot_id,target_kind,target_id,suggestion_id,document_revision,
                       selection_json,instruction,original_text,proposed_text,diff_json,risks_json,
                       state,expires_at,operator,created_at,rewrite_meta_json)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, kind, target_id, suggestion_id, current["revision"],
                 json_dump(body.selection.model_dump(mode="json")), legacy_instruction, original,
                 proposed, json_dump(diff), json_dump(risks), "ready", expires, actor.operator, iso(),
                 json_dump(meta)),
            )
            receipt = self.repo.create_task(
                conn, scope, actor, kind="rewrite_suggest", zone_id=f"editor:{kind}:{target_id}",
                operation_key=body.operation_key, subject=(kind, target_id),
                result={"suggestion_id": suggestion_id, "document_revision": current["revision"],
                        "invocation_log_ids": [item for item in dict.fromkeys(unit_logs) if item]},
            )
            self.repo.remember(conn, scope, actor, "rewrite.suggest", body.operation_key, request, receipt)
            return receipt

    def get_suggestion(self, scope: Scope, actor: ActorContext, kind: str, target_id: str,
                       suggestion_id: str) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            row = conn.execute(
                "SELECT * FROM rewrite_suggestions WHERE project_id=? AND lot_id=? AND target_kind=? "
                "AND target_id=? AND suggestion_id=?",
                (scope.project_id, scope.lot_id, kind, target_id, suggestion_id),
            ).fetchone()
            if row is None:
                raise NotFoundError("改写建议不存在", field="suggestion_id")
            meta = _clean_meta(json_load(row["rewrite_meta_json"], {}))
            return {
                "suggestion_id": row["suggestion_id"],
                "target": {"kind": kind, "id": target_id},
                "document_revision": int(row["document_revision"]),
                "selection": json_load(row["selection_json"], {}),
                "original_text": row["original_text"], "proposed_text": row["proposed_text"],
                "rewritten_text": meta["rewritten_text"] or row["proposed_text"],
                "replacements": meta["replacements"],
                "diff": json_load(row["diff_json"], []),
                "risks": json_load(row["risks_json"], []),
                "expires_at": datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00")),
                "rewrite_mode": meta["rewrite_mode"],
                "diff_ops": meta["diff_ops"],
                "rationale": meta["rationale"] or None,
                "basis_quotes": meta["basis_quotes"],
                "basis": meta["basis"],
                "drift_check": meta["drift_check"],
                "applied_revision": meta["applied_revision"],
            }
    def _save_blocks(self, conn, paths, scope: Scope, actor: ActorContext, kind: str,
                     target_id: str, blocks: list[dict[str, Any]], *,
                     preview_pdf: bytes | None = None,
                     preview_pages: int = 0) -> tuple[dict[str, Any], int]:
        validate_blocks(blocks, require_block_id=True)
        current = self._editor(conn, scope, kind, target_id, None)
        revision = int(current["revision"]) + 1
        body_links, composition = _inherit_editor_metadata(
            conn, scope, kind, target_id, int(current["revision"]), blocks)
        data = build_docx(
            "文档", blocks,
            image_loader=lambda artifact_id: self.core.artifacts.read_artifact(scope, artifact_id, actor),
            attachment_bindings=composition.get("bindings") or [],
        )
        artifact = self.artifacts.persist(scope, actor, paths, conn, data, name="document.docx")
        if kind == "assembly" and preview_pdf:
            self.artifacts.persist_preview(
                scope, actor, paths, conn, source_artifact_id=artifact["artifact_id"],
                pdf=preview_pdf, page_count=max(1, preview_pages),
                name="document.docx", source_revision=revision,
            )
        inherited_risk = current.get("risk_json") or []
        conn.execute(
            "INSERT INTO editor_documents(project_id,lot_id,target_kind,target_id,revision,artifact_id,blocks_json,body_links_json,composition_json,risk_json,operator,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (scope.project_id, scope.lot_id, kind, target_id, revision, artifact["artifact_id"],
             json_dump(blocks), json_dump(body_links), json_dump(composition),
             json_dump(inherited_risk), actor.operator, iso()),
        )
        if kind == "module":
            conn.execute(
                "UPDATE document_modules SET current_revision=current_revision+1,state='ready' "
                "WHERE project_id=? AND lot_id=? AND module_id=?",
                (scope.project_id, scope.lot_id, target_id),
            )
            module_row = conn.execute(
                "SELECT * FROM document_modules WHERE project_id=? AND lot_id=? AND module_id=?",
                (scope.project_id, scope.lot_id, target_id),
            ).fetchone()
            if module_row is not None:
                previous = conn.execute(
                    "SELECT * FROM document_module_revisions WHERE project_id=? AND lot_id=? AND module_id=? "
                    "ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, target_id),
                ).fetchone()
                conn.execute(
                    """INSERT INTO document_module_revisions(project_id,lot_id,module_id,revision,title,state,
                           artifact_id,source_refs_json,blocks_index_json,outline_meta_json,operator,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, target_id, int(module_row["current_revision"]),
                     previous["title"] if previous else "文档", "ready", artifact["artifact_id"],
                     previous["source_refs_json"] if previous else "[]",
                     json_dump(blocks), previous["outline_meta_json"] if previous else None,
                     actor.operator, iso()),
                )
        if kind == "assembly":
            assembly = conn.execute(
                "SELECT * FROM assembly_versions WHERE project_id=? AND lot_id=? AND assembly_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, target_id),
            ).fetchone()
            if assembly is not None:
                conn.execute(
                    "INSERT INTO assembly_edit_revisions(project_id,lot_id,assembly_id,document_revision,base_assembly_revision,artifact_id,blocks_index_json,operator,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (scope.project_id, scope.lot_id, target_id, revision, int(assembly["revision"]),
                     artifact["artifact_id"], json_dump(blocks), actor.operator, iso()),
                )
        self.repo.bump(conn, scope, "document_revision")
        return artifact, revision
    @staticmethod
    def _render_preview_for_blocks(blocks: list[dict[str, Any]]) -> tuple[bytes | None, int]:
        try:
            import io
            from core.services.parsing.pdf_utils import PdfReader
            from core.services.lo_worker import render_docx_to_pdf
            pdf = render_docx_to_pdf(build_docx("文档", blocks))
            return pdf, max(1, len(PdfReader(io.BytesIO(pdf)).pages))
        except Exception:
            return None, 0

    def apply_rewrite(self, scope: Scope, actor: ActorContext, kind: str, target_id: str,
                      suggestion_id: str, body) -> dict[str, Any]:
        request = {"expected": body.expected_revision, "suggestion_id": suggestion_id,
                   "confirmation": body.confirmation.model_dump(mode="json") if body.confirmation else None}
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "rewrite.apply", body.operation_key, request)
            if previous:
                return previous
            suggestion = conn.execute(
                "SELECT * FROM rewrite_suggestions WHERE project_id=? AND lot_id=? AND target_kind=? "
                "AND target_id=? AND suggestion_id=?",
                (scope.project_id, scope.lot_id, kind, target_id, suggestion_id),
            ).fetchone()
            if suggestion is None:
                raise NotFoundError("改写建议不存在", field="suggestion_id")
            if suggestion["state"] != "ready":
                raise InvalidInputError("该改写建议已处理", field="suggestion_id")
            if datetime.fromisoformat(suggestion["expires_at"].replace("Z", "+00:00")) < datetime.now().astimezone():
                raise StaleRevisionError("改写建议已过期，请重新生成")
            current = self._editor(conn, scope, kind, target_id, None)
            if current["revision"] != body.expected_revision:
                raise StaleRevisionError("文档已更新，请刷新后重试",
                                         details={"current_revision": current["revision"]})
            selection = json_load(suggestion["selection_json"], {})
            meta = json_load(suggestion["rewrite_meta_json"], {})
            replacements = meta.get("replacements") if isinstance(meta, dict) else None
            if not isinstance(replacements, list) or not replacements:
                replacements = [suggestion["proposed_text"]]
            segments = list(selection.get("segments", []))
            if len(replacements) != len(segments):
                raise StaleRevisionError("改写建议段落已失效，请重新生成")
            blocks = [dict(block) for block in current["blocks"]]
            before_by_block: dict[str, str] = {}
            indexed = list(enumerate(segments))
            indexed.sort(key=lambda pair: (pair[1].get("block_id", ""), -int(pair[1].get("start", 0))))
            for segment_index, segment in indexed:
                block = next((item for item in blocks if item["block_id"] == segment["block_id"]), None)
                if block is None:
                    raise StaleRevisionError("选区已漂移，请重新选择")
                text = block["text"]
                start, end = int(segment["start"]), int(segment["end"])
                if text[start:end] != segment["expected_text"]:
                    raise StaleRevisionError("选区已漂移，请重新选择")
                before_by_block.setdefault(block["block_id"], text)
                block["text"] = text[:start] + replacements[segment_index] + text[end:]
            applied_blocks = {}
            for block in blocks:
                if block["block_id"] in before_by_block:
                    before = before_by_block[block["block_id"]]
                    after = block["text"]
                    applied_blocks[block["block_id"]] = {
                        "before_text": before, "after_text": after,
                        "before_sha256": hashlib.sha256(before.encode("utf-8")).hexdigest(),
                        "after_sha256": hashlib.sha256(after.encode("utf-8")).hexdigest(),
                    }
            preview_pdf, preview_pages = self._render_preview_for_blocks(blocks) if kind == "assembly" else (None, 0)
            artifact, revision = self._save_blocks(conn, paths, scope, actor, kind, target_id, blocks,
                                                   preview_pdf=preview_pdf, preview_pages=preview_pages)
            meta.update({"applied_blocks": applied_blocks, "applied_revision": revision,
                         "replacements": replacements})
            conn.execute(
                "UPDATE rewrite_suggestions SET state='applied',rewrite_meta_json=? "
                "WHERE project_id=? AND lot_id=? AND target_kind=? AND target_id=? AND suggestion_id=?",
                (json_dump(meta), scope.project_id, scope.lot_id, kind, target_id, suggestion_id),
            )
            receipt = self.repo.create_task(
                conn, scope, actor, kind="rewrite_apply", zone_id=f"editor:{kind}:{target_id}",
                operation_key=body.operation_key, subject=(kind, target_id),
                result={"suggestion_id": suggestion_id, "document_revision": revision,
                        "artifact_id": artifact["artifact_id"]},
            )
            self.repo.remember(conn, scope, actor, "rewrite.apply", body.operation_key, request, receipt, receipt["task_id"])
            return receipt

    def undo_rewrite(self, scope: Scope, actor: ActorContext, kind: str, target_id: str,
                     suggestion_id: str, body) -> dict[str, Any]:
        request = {"expected": body.expected_revision, "suggestion_id": suggestion_id}
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "rewrite.undo", body.operation_key, request)
            if previous:
                return previous
            suggestion = conn.execute(
                "SELECT * FROM rewrite_suggestions WHERE project_id=? AND lot_id=? AND target_kind=? "
                "AND target_id=? AND suggestion_id=?",
                (scope.project_id, scope.lot_id, kind, target_id, suggestion_id),
            ).fetchone()
            if suggestion is None or suggestion["state"] != "applied":
                raise InvalidInputError("仅可撤销已应用的改写", field="suggestion_id")
            current = self._editor(conn, scope, kind, target_id, None)
            if current["revision"] != body.expected_revision:
                raise StaleRevisionError("文档已更新，请刷新后重试",
                                         details={"current_revision": current["revision"]})
            meta = json_load(suggestion["rewrite_meta_json"], {})
            applied = meta.get("applied_blocks") if isinstance(meta, dict) else None
            blocks = [dict(block) for block in current["blocks"]]
            if isinstance(applied, dict) and applied:
                for block in blocks:
                    record = applied.get(block["block_id"])
                    if not isinstance(record, dict):
                        continue
                    actual = hashlib.sha256(block["text"].encode("utf-8")).hexdigest()
                    if actual != record.get("after_sha256") or block["text"] != record.get("after_text"):
                        raise StaleRevisionError("应用后的正文已变化，不能精确撤销",
                                                 details={"block_id": block["block_id"]})
                    block["text"] = str(record.get("before_text", block["text"]))
            else:
                selection = json_load(suggestion["selection_json"], {})
                for segment in selection.get("segments", []):
                    for block in blocks:
                        if block["block_id"] == segment["block_id"]:
                            start, end = int(segment["start"]), int(segment["end"])
                            if block["text"][start:end] != suggestion["proposed_text"]:
                                raise StaleRevisionError("应用后的正文已变化，不能精确撤销")
                            block["text"] = block["text"][:start] + segment["expected_text"] + block["text"][end:]
                            break
            preview_pdf, preview_pages = self._render_preview_for_blocks(blocks) if kind == "assembly" else (None, 0)
            artifact, revision = self._save_blocks(conn, paths, scope, actor, kind, target_id, blocks,
                                                   preview_pdf=preview_pdf, preview_pages=preview_pages)
            conn.execute(
                "UPDATE rewrite_suggestions SET state='rejected' WHERE project_id=? AND lot_id=? "
                "AND target_kind=? AND target_id=? AND suggestion_id=?",
                (scope.project_id, scope.lot_id, kind, target_id, suggestion_id),
            )
            receipt = self.repo.create_task(
                conn, scope, actor, kind="rewrite_undo", zone_id=f"editor:{kind}:{target_id}",
                operation_key=body.operation_key, subject=(kind, target_id),
                result={"suggestion_id": suggestion_id, "document_revision": revision,
                        "artifact_id": artifact["artifact_id"]},
            )
            self.repo.remember(conn, scope, actor, "rewrite.undo", body.operation_key, request, receipt, receipt["task_id"])
            return receipt
