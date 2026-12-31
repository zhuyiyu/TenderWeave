"""Production model allowlist policy shared by settings and the eval harness.

The deployment hard-blocks a small set of forbidden model families before any
provider request is made.  This module lives in production code so ``core``
never needs to import benchmark tooling.
"""

from __future__ import annotations

import re
import unicodedata

from core.errors import DomainError

FORBIDDEN_MODEL_PREFIXES: tuple[str, ...] = (
    "deepseek-v4-pro",
    "glm-5.3",
)


class ForbiddenModelError(DomainError):
    """Raised when a request targets a deployment-forbidden model family."""

    code = "BANNED_MODEL"
    http_status = 403
    cli_exit = 3

    def __init__(self, message: str = "禁用模型命中（#D061）", *, model_id: str | None = None) -> None:
        details = {"model_id": model_id} if model_id else {}
        super().__init__(message, details=details)


def normalize_model_id(raw: object) -> str:
    """NFKC-normalize a model id and reject non-ASCII/format characters."""
    value = unicodedata.normalize("NFKC", str(raw or "")).strip()
    if not value:
        return ""
    if not value.isascii() or any(unicodedata.category(ch) in {"Cf", "Cc", "Cs"} for ch in value):
        raise ForbiddenModelError("模型标识包含非 ASCII/控制字符", model_id=str(raw))
    return value


def _compact_model_id(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def is_banned_model(raw: object) -> bool:
    """Return whether ``raw`` matches any deployment-forbidden model prefix."""
    value = normalize_model_id(raw)
    compact = _compact_model_id(value)
    folded = value.casefold()
    for prefix in FORBIDDEN_MODEL_PREFIXES:
        if _compact_model_id(prefix) in compact or prefix.casefold() in folded:
            return True
    return False


def assert_model_allowed(raw: object) -> str:
    """Return the normalized model id or raise when it is forbidden."""
    value = normalize_model_id(raw)
    if is_banned_model(value):
        raise ForbiddenModelError("禁用模型命中（#D061）", model_id=value)
    return value


__all__ = [
    "FORBIDDEN_MODEL_PREFIXES",
    "ForbiddenModelError",
    "assert_model_allowed",
    "is_banned_model",
    "normalize_model_id",
]
