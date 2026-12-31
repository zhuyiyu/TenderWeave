"""Unified immutable audit envelope fields."""

from __future__ import annotations

import os
import re
import uuid
from contextvars import ContextVar
from typing import Any

from core.models import ActorContext

_CURRENT_TRACE: ContextVar[str | None] = ContextVar("gaw_audit_trace_id", default=None)
_TRACE_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_GENERIC_REQUEST_IDS = frozenset({"", "local", "cli", "api", "mcp", "http", "system"})
_ALLOWED_ACTOR_TYPES = frozenset({"human", "agent", "service", "worker"})


def new_trace_id() -> str:
    return f"tr_{uuid.uuid4().hex[:16]}"


def set_current_trace_id(trace_id: str | None):
    return _CURRENT_TRACE.set(trace_id)


def reset_current_trace_id(token: Any) -> None:
    _CURRENT_TRACE.reset(token)


def resolve_trace_id(*, trace_id: str | None = None, request_id: str | None = None) -> str:
    candidates = (
        trace_id,
        os.environ.get("GAW_TRACE_ID"),
        request_id,
        _CURRENT_TRACE.get(),
    )
    for candidate in candidates:
        text = str(candidate or "").strip()
        if not text or text in _GENERIC_REQUEST_IDS:
            continue
        if _TRACE_RE.fullmatch(text):
            return text
    return new_trace_id()


def build_audit_envelope(
    actor: ActorContext | Any | None = None,
    *,
    org_id: str | None = None,
    actor_id: str | None = None,
    actor_type: str | None = None,
    delegated_by: str | None = None,
    trace_id: str | None = None,
    request_id: str | None = None,
    scope: Any | None = None,
) -> dict[str, Any]:
    actor = actor
    resolved_org = (
        str(org_id or getattr(actor, "org_id", None) or getattr(scope, "org_id", None) or "default").strip()
        or "default"
    )
    resolved_actor_id = str(actor_id or getattr(actor, "operator", None) or "system").strip() or "system"
    raw_actor_type = str(actor_type or getattr(actor, "actor_type", None) or "human").strip().lower()
    resolved_actor_type = raw_actor_type if raw_actor_type in _ALLOWED_ACTOR_TYPES else "service"
    resolved_delegated = delegated_by if delegated_by is not None else getattr(actor, "delegated_by", None)
    effective_request_id = request_id if request_id is not None else getattr(actor, "request_id", None)
    resolved_trace = resolve_trace_id(trace_id=trace_id, request_id=effective_request_id)
    return {
        "org_id": resolved_org,
        "actor_id": resolved_actor_id,
        "actor_type": resolved_actor_type,
        "trace_id": resolved_trace,
        "delegated_by": str(resolved_delegated) if resolved_delegated else None,
    }


def require_audit_envelope(fields: dict[str, Any]) -> dict[str, Any]:
    for key in ("org_id", "actor_id", "actor_type", "trace_id"):
        if not str(fields.get(key) or "").strip():
            raise ValueError(f"audit envelope missing {key}")
    return fields


__all__ = [
    "build_audit_envelope",
    "new_trace_id",
    "require_audit_envelope",
    "reset_current_trace_id",
    "resolve_trace_id",
    "set_current_trace_id",
]
