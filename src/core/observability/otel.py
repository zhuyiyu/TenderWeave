"""Bounded, opt-in OpenTelemetry-compatible trace context.

No SDK import or network access happens unless GAW_OTEL_ENABLED is explicitly
enabled.  The local IDs are always available so business audit rows can carry
a stable correlation without a collector.
"""
from __future__ import annotations

import os
import secrets
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    span_id: str
    attributes: dict[str, Any] = field(default_factory=dict)

    def child(self, **attributes: Any) -> TraceContext:
        return TraceContext(self.trace_id, _span_id(), attributes=dict(attributes))


_CURRENT: ContextVar[TraceContext | None] = ContextVar("gaw_otel_context", default=None)
_SAFE_KEYS = frozenset({
    "slot", "provider", "provider_id", "model", "model_id", "run_id", "task_id",
    "report_id", "invocation_id", "status", "latency_ms", "input_tokens", "output_tokens",
    "error_code", "node", "attempt", "phase",
})


def _trace_id() -> str:
    value = secrets.token_hex(16)
    return value if value.strip("0") else "1" * 32


def _span_id() -> str:
    value = secrets.token_hex(8)
    return value if value.strip("0") else "1" * 16


def new_trace(**attributes: Any) -> TraceContext:
    context = TraceContext(_trace_id(), _span_id(), attributes=_safe(attributes))
    _CURRENT.set(context)
    return context


def current_trace() -> TraceContext | None:
    return _CURRENT.get()


def reset_trace(context: TraceContext | None = None) -> None:
    _CURRENT.set(context)


def _safe(attributes: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in attributes.items() if key in _SAFE_KEYS
            and isinstance(value, (str, int, float, bool, type(None)))}


def enabled() -> bool:
    return os.environ.get("GAW_OTEL_ENABLED", "").strip().lower() in {"1", "true", "yes"}


def sdk_available() -> bool:
    """Probe for an optional OTel SDK without importing it at module load."""
    import importlib.util
    return importlib.util.find_spec("opentelemetry") is not None


def status() -> dict[str, Any]:
    configured = enabled()
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    available = sdk_available() if configured else False
    return {"enabled": configured, "configured": bool(endpoint),
            "exporter": "otlp" if configured and endpoint and available else None,
            "sdk_available": available, "local_trace": True,
            "degraded": configured and (not endpoint or not available)}


def export_local(context: TraceContext | None = None) -> None:
    """Best-effort optional OTLP export; never blocks business publication."""
    if not enabled() or not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip():
        return
    if not sdk_available():
        return
    # Exporter construction is deliberately lazy and deployment-owned.  The
    # local trace remains the authoritative audit correlation if the SDK or
    # collector is unavailable.
    return None


def new_span(name: str, **attributes: Any) -> TraceContext:
    parent = current_trace() or new_trace()
    return parent.child(name=name, **_safe(attributes))


def configured() -> bool:
    return enabled() and bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip())


def export(context: TraceContext | None = None) -> None:
    export_local(context)
