"""Transparent self-healing primitives for upstream output-limit truncation.

V1.4 REQ-03 removes every human-imposed token ceiling.  When the provider's own
physical output limit is reached (``finish_reason="length"`` /
``OutputTokenLimitExceeded``), the workbench must recover by itself instead of
asking users to shrink batches:

* :func:`run_structured_with_bisect` halves a structured item list and merges
  the validated results, so one oversized request never fails the operation.
* :func:`run_prose_with_continuation` anchors on the text already produced and
  asks the model to continue, then de-duplicates the overlap and aggregates
  every audit log id.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from core.services.workbench.llm_client import (
    WorkbenchLLMError,
    finish_reason_of,
    is_output_token_limit_error,
    partial_text_of,
)

OUTPUT_LIMIT_CODE = "OUTPUT_TOKEN_LIMIT_EXCEEDED"
# V1.4 H-2: a truncation-driven bisect tree must never amplify into 2N-1
# dispatches.  The default cap grows logarithmically with the item count and is
# additionally bounded by an absolute ceiling.  The code reuses the existing
# budget failure so the public error projection stays transparent and
# non-retryable.
CALL_CAP_CODE = "LLM_CALL_BUDGET_EXCEEDED"
DEFAULT_MAX_BISECT_CALLS = 48
MAX_CONTINUATION_HOPS = 3
MIN_OVERLAP_CHARS = 24
ANCHOR_CHARS = 300
# TOKEN-B01: one natural model response comfortably covers ~3k Chinese
# characters.  Longer drafts are planned as several continuation rounds.
PROSE_ROUND_CHARS = 3000
MAX_PROSE_ROUNDS = 16
PROSE_TARGET_RATIO = 0.70
MAX_CARRY_OVER_CHARS = 600


def _as_log_ids(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return ()
    return tuple(str(item) for item in value if isinstance(item, str) and item)


@dataclass(frozen=True)
class RetryHint:
    """Deterministic, non-user-facing hint for one dispatch attempt."""

    thinking: Literal["default", "none"] = "default"
    compact: bool = False
    attempt: int = 0
    deadline_monotonic: float | None = None
    round_index: int = 0
    remaining_chars: int = 0
    carry_over: str = ""

    @property
    def lean(self) -> bool:
        return self.compact or self.thinking == "none"


@dataclass(frozen=True)
class AdaptiveResult[R]:
    """A recovered value together with every invocation log id it produced."""

    value: R
    invocation_log_ids: tuple[str, ...] = ()
    hops: int = 0
    truncated: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def with_logs(self, *log_ids: str) -> AdaptiveResult[R]:
        merged = tuple(dict.fromkeys((*self.invocation_log_ids, *_as_log_ids(log_ids))))
        return AdaptiveResult(self.value, merged, self.hops, self.truncated, self.warnings)


def merge_log_ids(*groups: object) -> tuple[str, ...]:
    """Stable de-duplicated union of invocation log ids."""
    merged: list[str] = []
    for group in groups:
        merged.extend(_as_log_ids(group))
    return tuple(dict.fromkeys(merged))


def error_log_ids(exc: BaseException | None) -> tuple[str, ...]:
    """Salvage audit log ids attached to a failed upstream call."""
    current = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, WorkbenchLLMError):
            found = _as_log_ids((current.details or {}).get("invocation_log_ids"))
            if found:
                return found
        current = current.__cause__ or current.__context__
    return ()


def tail_anchor(text: str, limit: int = ANCHOR_CHARS) -> str:
    """Return the last ``limit`` characters used as the continuation anchor."""
    return str(text[-limit:]) if text else ""


def dedupe_overlap(prefix: str, suffix: str, *, min_overlap: int = MIN_OVERLAP_CHARS) -> str:
    """Drop the longest repeated head of ``suffix`` that already ends ``prefix``."""
    if not prefix or not suffix:
        return suffix
    ceiling = min(len(prefix), len(suffix))
    for size in range(ceiling, min_overlap - 1, -1):
        if prefix[-size:] == suffix[:size]:
            return suffix[size:]
    return suffix


def stitch_prose(prefix: str, suffix: str, *, min_overlap: int = MIN_OVERLAP_CHARS) -> str:
    """Concatenate two generated fragments without repeating the seam."""
    if not prefix:
        return suffix
    addition = dedupe_overlap(prefix, suffix, min_overlap=min_overlap)
    if (addition and addition == suffix and not prefix[-1].isspace()
            and not addition[0].isspace() and prefix.rstrip()[-1:] in "。！？；.!?;"):
        # Two complete sentences were stitched with no whitespace: keep the
        # paragraph boundary instead of fusing them into one run-on paragraph.
        return f"{prefix}\n{addition}"
    return f"{prefix}{addition}"


@dataclass(frozen=True)
class ProseChunk:
    """One plain-text generation attempt (possibly already continued)."""

    text: str
    invocation_log_ids: tuple[str, ...] = ()


class _Guard:
    """Deadline/cancellation checks shared by both recovery primitives."""

    def __init__(self, deadline_monotonic: float | None,
                 assert_active: Callable[[], None] | None) -> None:
        self.deadline = deadline_monotonic
        self.assert_active = assert_active

    def check(self) -> None:
        if self.assert_active is not None:
            self.assert_active()
        if self.deadline is not None and self.deadline <= time.monotonic():
            raise WorkbenchLLMError(
                "模型调用已超过任务截止时间，已保留已完成结果",
                code="SETTINGS_PROBE_TIMEOUT", retryable=True,
            )


@dataclass
class _CallBudget:
    """Process-local, thread-safe cap shared by recursive recovery calls.

    V1.4 A-R3-01: the deviation draft fans batches out over three worker
    threads that all spend the same truncation budget, so the ceiling test and
    the increment in :meth:`take` must be one atomic step.  Otherwise two
    threads can both observe ``used < limit`` and overrun the cap.
    """

    limit: int
    used: int = 0
    _lock: Any = field(default_factory=threading.Lock, repr=False, compare=False)

    def take(self, label: str, item_count: int) -> None:
        with self._lock:
            if self.used >= self.limit:
                raise _call_cap_error(label, item_count, self.limit, self.used)
            self.used += 1

    @property
    def remaining(self) -> int:
        with self._lock:
            return max(0, self.limit - self.used)


CallBudget = _CallBudget


def bisect_call_limit(item_count: int, *, ceiling: int = DEFAULT_MAX_BISECT_CALLS) -> int:
    """Default hard dispatch cap for one bisect tree: ``min(48, 2*ceil(log2 N)+4)``."""
    count = max(1, int(item_count))
    depth = math.ceil(math.log2(max(count, 2)))
    return max(1, min(int(ceiling), 2 * depth + 4))


def _validate_call_limit(value: int | None, fallback_limit: int) -> int:
    if value is None:
        return max(1, int(fallback_limit))
    if type(value) is not int or value < 1:
        raise ValueError("max_calls must be a positive integer")
    return value


def _call_cap_error(label: str, item_count: int, limit: int, used: int) -> WorkbenchLLMError:
    return WorkbenchLLMError(
        f"{label}连续触达模型物理输出上限，自动拆分重试已达调用上限（{limit} 次），"
        "系统已停止继续调用以避免调用量放大；请缩小输入范围或稍后重试",
        code=CALL_CAP_CODE, retryable=False,
        details={"label": label, "item_count": item_count, "max_calls": limit,
                 "calls_used": used, "reason": "adaptive_call_cap"},
    )


def _physical_limit_error(label: str, item_count: int, exc: BaseException | None,
                          log_ids: Sequence[str]) -> WorkbenchLLMError:
    details = {
        "label": label,
        "item_count": item_count,
        "finish_reason": finish_reason_of(exc) or "length",
        "partial_text": partial_text_of(exc),
        "invocation_log_ids": list(dict.fromkeys(log_ids)),
    }
    return WorkbenchLLMError(
        f"{label}在模型的物理输出上限处被截断，系统已自动二分并精简输出字段重试；"
        "如仍出现此提示，请将该条内容拆分为多条后再试",
        code=OUTPUT_LIMIT_CODE, retryable=True, details=details,
    )


def _run_structured[X, R](
    sequence: list[X],
    invoke: Callable[[Sequence[X], RetryHint], AdaptiveResult[R]],
    merge: Callable[[R, R], R],
    *,
    guard: _Guard,
    budget: _CallBudget,
    deadline_monotonic: float | None,
    assert_active: Callable[[], None] | None,
    max_single_retry: int,
    label: str,
) -> AdaptiveResult[R]:
    guard.check()
    budget.take(label, len(sequence))
    try:
        return invoke(sequence, RetryHint(deadline_monotonic=deadline_monotonic))
    except Exception as exc:
        if not is_output_token_limit_error(exc):
            raise
        salvaged = error_log_ids(exc)
    guard.check()
    if len(sequence) > 1 and (deadline_monotonic is None or deadline_monotonic > time.monotonic()):
        middle = len(sequence) // 2
        left = _run_structured(
            sequence[:middle], invoke, merge, guard=guard, budget=budget,
            deadline_monotonic=deadline_monotonic, assert_active=assert_active,
            max_single_retry=max_single_retry, label=label,
        )
        right = _run_structured(
            sequence[middle:], invoke, merge, guard=guard, budget=budget,
            deadline_monotonic=deadline_monotonic, assert_active=assert_active,
            max_single_retry=max_single_retry, label=label,
        )
        merged = AdaptiveResult(
            merge(left.value, right.value),
            merge_log_ids(salvaged, left.invocation_log_ids, right.invocation_log_ids),
            hops=left.hops + right.hops,
            truncated=left.truncated or right.truncated,
            warnings=tuple(dict.fromkeys((*left.warnings, *right.warnings))),
        )
        return merged
    if max_single_retry > 0:
        guard.check()
        budget.take(label, len(sequence))
        try:
            retried = invoke(sequence, RetryHint(
                thinking="none", compact=True, attempt=1,
                deadline_monotonic=deadline_monotonic))
            return AdaptiveResult(
                retried.value,
                merge_log_ids(salvaged, retried.invocation_log_ids),
                hops=retried.hops + 1,
                truncated=retried.truncated,
                warnings=retried.warnings,
            )
        except Exception as exc:
            if not is_output_token_limit_error(exc):
                raise
            salvaged = merge_log_ids(salvaged, error_log_ids(exc))
            failure = exc
    else:
        failure = None
    raise _physical_limit_error(label, len(sequence), failure, salvaged) from None


def run_structured_with_bisect[X, R](
    items: Sequence[X],
    invoke: Callable[[Sequence[X], RetryHint], AdaptiveResult[R]],
    merge: Callable[[R, R], R],
    *,
    deadline_monotonic: float | None = None,
    assert_active: Callable[[], None] | None = None,
    max_single_retry: int = 1,
    max_calls: int | None = None,
    call_budget: CallBudget | None = None,
    label: str = "结构化生成",
) -> AdaptiveResult[R]:
    """Run ``invoke`` over ``items``, halving the batch on physical truncation.

    ``invoke`` receives the item subset and a :class:`RetryHint`; it must return
    the validated value plus the real invocation log ids.  ``merge`` combines
    two sibling results in original order.  Every retry is preceded by
    ``assert_active`` and the deadline check.

    V1.4 H-2: the whole bisect tree shares one hard dispatch cap
    (``max_calls``, default :func:`bisect_call_limit`).  Hitting it fails closed
    with :data:`CALL_CAP_CODE` instead of amplifying an upstream truncation loop.
    """
    guard = _Guard(deadline_monotonic, assert_active)
    guard.check()
    sequence = list(items)
    budget = call_budget or _CallBudget(
        _validate_call_limit(max_calls, bisect_call_limit(len(sequence))))
    return _run_structured(
        sequence, invoke, merge, guard=guard, budget=budget,
        deadline_monotonic=deadline_monotonic, assert_active=assert_active,
        max_single_retry=max_single_retry, label=label,
    )


def _bisect_prose[X](
    items: Sequence[X],
    invoke: Callable[[Sequence[X], str | None, RetryHint], ProseChunk],
    *,
    deadline_monotonic: float | None,
    assert_active: Callable[[], None] | None,
    max_single_retry: int,
    label: str,
    budget: _CallBudget,
) -> AdaptiveResult[str]:
    """Fallback when no usable partial text exists: halve items and re-invoke."""
    guard = _Guard(deadline_monotonic, assert_active)
    structured = _run_structured(
        list(items),
        lambda subset, hint: _prose_as_result(invoke(subset, None, hint)),
        lambda left, right: stitch_prose(left, right),
        guard=guard, budget=budget, deadline_monotonic=deadline_monotonic,
        assert_active=assert_active, max_single_retry=max_single_retry, label=label,
    )
    return structured


def _prose_as_result(chunk: ProseChunk) -> AdaptiveResult[str]:
    return AdaptiveResult(chunk.text, chunk.invocation_log_ids)


def _carry_over(text: str, limit: int = MAX_CARRY_OVER_CHARS) -> str:
    """Compact, deterministic summary of the prose already produced."""
    clean = str(text or "").strip()
    if not clean:
        return ""
    head = min(200, len(clean) // 3)
    tail = max(0, limit - head)
    if len(clean) <= head + tail:
        return clean
    return f"{clean[:head]}\n……\n{clean[-tail:]}"


def _drop_duplicate_paragraphs(existing: str, fragment: str) -> str:
    """Drop whole paragraphs the model repeated from the text already produced."""
    known = {line.strip() for line in str(existing or "").splitlines()
             if len(line.strip()) >= 40}
    if not known:
        return fragment
    lines = str(fragment or "").splitlines()
    while lines and lines[0].strip() in known:
        lines.pop(0)
    return "\n".join(lines)


def run_prose_with_continuation[X](
    items: Sequence[X],
    invoke: Callable[[Sequence[X], str | None, RetryHint], ProseChunk],
    *,
    deadline_monotonic: float | None = None,
    assert_active: Callable[[], None] | None = None,
    max_hops: int = MAX_CONTINUATION_HOPS,
    max_single_retry: int = 1,
    max_calls: int | None = None,
    label: str = "长文生成",
) -> AdaptiveResult[str]:
    """Continue a truncated plain-text generation until it is complete.

    ``invoke(items, anchor, hint)`` must write the requested content; when
    ``anchor`` is not ``None`` it must continue after that exact text without
    repeating it.  When the provider reports truncation without any salvageable
    partial text, the item list is bisected and re-run deterministically.
    """
    guard = _Guard(deadline_monotonic, assert_active)
    guard.check()
    sequence = list(items)
    budget = _CallBudget(_validate_call_limit(max_calls, max(6, int(max_hops) + 2)))
    text = ""
    log_ids: list[str] = []
    hops = 0
    failure: BaseException | None = None
    while True:
        anchor = tail_anchor(text) if text else None
        hint = RetryHint(attempt=hops, deadline_monotonic=deadline_monotonic)
        try:
            guard.check()
            budget.take(label, len(sequence))
            chunk = invoke(sequence, anchor, hint)
        except Exception as exc:
            if not is_output_token_limit_error(exc):
                raise
            failure = exc
            log_ids.extend(error_log_ids(exc))
            partial = partial_text_of(exc)
            if partial.strip():
                text = stitch_prose(text, partial)
            if hops >= max_hops:
                break
            if not partial.strip() and not text:
                # Nothing usable was produced: deterministic bisect instead of
                # repeating the same oversized prompt.
                return _bisect_prose(
                    sequence, invoke, deadline_monotonic=deadline_monotonic,
                    assert_active=assert_active, max_single_retry=max_single_retry,
                    label=label, budget=budget,
                )
            hops += 1
            continue
        hops += 1
        text = stitch_prose(text, chunk.text) if text else chunk.text
        log_ids.extend(chunk.invocation_log_ids)
        if not chunk.text.strip() and failure is None:
            raise WorkbenchLLMError(f"{label}未返回可用内容", code="SETTINGS_UPSTREAM_BAD_RESPONSE",
                                    retryable=True)
        break
    if not text.strip():
        raise _physical_limit_error(label, len(sequence), failure, log_ids) from None
    return AdaptiveResult(
        text, merge_log_ids(log_ids), hops=hops, truncated=failure is not None,
        warnings=(("内容较长，系统已自动续写；请核对末段是否完整",) if failure is not None else ()),
    )


def run_prose_with_length_target[X](
    items: Sequence[X],
    invoke: Callable[[Sequence[X], str | None, RetryHint], ProseChunk],
    *,
    target_chars: int,
    initial_text: str = "",
    min_ratio: float = PROSE_TARGET_RATIO,
    round_chars: int = PROSE_ROUND_CHARS,
    max_rounds: int | None = None,
    max_calls: int | None = None,
    deadline_monotonic: float | None = None,
    assert_active: Callable[[], None] | None = None,
    label: str = "长文生成",
) -> AdaptiveResult[str]:
    """Plan several continuation rounds until the requested length is reached.

    TOKEN-B01: model output is physically limited, so a 12k-character chapter
    cannot arrive in one response.  This primitive keeps a compact carry-over
    summary plus the remaining character budget, asks the model for the next
    round after the tail anchor, de-duplicates the seam, and stops at
    ``min_ratio`` of the target, the round cap, the dispatch cap or the task
    deadline.  Existing text is never compressed or rewritten.
    """
    guard = _Guard(deadline_monotonic, assert_active)
    guard.check()
    sequence = list(items)
    target = max(1, int(target_chars))
    ratio = min(1.0, max(0.05, float(min_ratio)))
    threshold = max(1, int(target * ratio))
    natural = max(1200, min(int(round_chars), 4000))
    text = str(initial_text or "")
    log_ids: list[str] = []
    warnings: list[str] = []
    rounds = 0
    stalled = 0
    truncated = False
    remaining = max(0, target - len(text))
    planned = max(1, math.ceil(remaining / natural))
    round_cap = max_rounds if max_rounds is not None else min(MAX_PROSE_ROUNDS, planned + 2)
    if type(round_cap) is not int or round_cap < 1:
        raise ValueError("max_rounds must be a positive integer")
    budget = _CallBudget(_validate_call_limit(max_calls, max(4, round_cap + 3)))
    while len(text) < threshold and rounds < round_cap:
        guard.check()
        budget.take(label, len(sequence))
        hint = RetryHint(
            attempt=rounds,
            deadline_monotonic=deadline_monotonic,
            round_index=rounds,
            remaining_chars=max(0, target - len(text)),
            carry_over=_carry_over(text),
        )
        anchor = tail_anchor(text) if text else None
        try:
            chunk = invoke(sequence, anchor, hint)
        except Exception as exc:
            if not is_output_token_limit_error(exc):
                raise
            truncated = True
            log_ids.extend(error_log_ids(exc))
            partial = _drop_duplicate_paragraphs(text, partial_text_of(exc))
            rounds += 1
            if partial.strip():
                before = len(text)
                text = stitch_prose(text, partial)
                stalled = stalled + 1 if len(text) <= before else 0
            else:
                stalled += 1
            if stalled >= 2:
                break
            continue
        log_ids.extend(chunk.invocation_log_ids)
        fragment = _drop_duplicate_paragraphs(text, str(chunk.text or ""))
        if not fragment.strip():
            rounds += 1
            stalled += 1
            if not text.strip():
                raise WorkbenchLLMError(f"{label}未返回可用内容",
                                        code="SETTINGS_UPSTREAM_BAD_RESPONSE", retryable=True)
            if stalled >= 2:
                break
            continue
        rounds += 1
        if len(fragment.strip()) >= 40 and fragment.strip() in text:
            # The model repeated content that is already present; do not grow
            # the chapter with a duplicate round.
            stalled += 1
            if stalled >= 2:
                break
            continue
        before = len(text)
        text = stitch_prose(text, fragment) if text else fragment
        stalled = stalled + 1 if len(text) <= before else 0
        if stalled >= 2:
            break
    if not text.strip():
        raise _physical_limit_error(label, len(sequence), None, log_ids) from None
    if len(text) < threshold:
        warnings.append(
            f"{label}目标约 {target} 字，当前生成 {len(text)} 字，"
            f"自动续写已停止（{rounds}/{round_cap} 轮）；请核对篇幅或继续补写"
        )
    return AdaptiveResult(
        text, merge_log_ids(log_ids), hops=rounds, truncated=truncated,
        warnings=tuple(warnings),
    )


__all__ = [
    "ANCHOR_CHARS",
    "AdaptiveResult",
    "CALL_CAP_CODE",
    "CallBudget",
    "DEFAULT_MAX_BISECT_CALLS",
    "MAX_CONTINUATION_HOPS",
    "MAX_PROSE_ROUNDS",
    "MIN_OVERLAP_CHARS",
    "OUTPUT_LIMIT_CODE",
    "PROSE_ROUND_CHARS",
    "PROSE_TARGET_RATIO",
    "ProseChunk",
    "RetryHint",
    "bisect_call_limit",
    "dedupe_overlap",
    "error_log_ids",
    "merge_log_ids",
    "run_prose_with_continuation",
    "run_prose_with_length_target",
    "run_structured_with_bisect",
    "stitch_prose",
    "tail_anchor",
]
