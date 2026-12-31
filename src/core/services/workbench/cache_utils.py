"""Shared prefix-cache helpers: sticky session ids and first-batch prewarm."""

from __future__ import annotations

import math
import re

from core.model_router import sanitize_session_id
from core.models import Scope

_CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_PREWARM_MIN_PREFIX_TOKENS = 1024
_PREWARM_MAX_WAIT = 15.0


def sticky_session_key(scope: Scope, slot: str) -> str:
    """Stable coarse session key; never includes task ids, project names or text."""
    return sanitize_session_id(f"gaw:{scope.project_id}:{scope.lot_id}:{slot}")


def estimate_prefix_tokens(text: str) -> int:
    value = str(text or "")
    cjk = len(_CJK_RE.findall(value))
    other = max(0, len(value) - cjk)
    return int(math.ceil(cjk * 0.65 + other / 4))


def should_prewarm(shared_prefix: str, chunk_count: int) -> bool:
    return chunk_count >= 2 and estimate_prefix_tokens(shared_prefix) >= _PREWARM_MIN_PREFIX_TOKENS


def prewarm_wait_seconds(remaining_seconds: float | None) -> float:
    if remaining_seconds is None:
        return _PREWARM_MAX_WAIT
    return max(0.0, min(_PREWARM_MAX_WAIT, float(remaining_seconds)))
