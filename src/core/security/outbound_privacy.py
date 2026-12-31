"""Outbound parse privacy tiers and strict monotonic tightening rules."""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Literal
from collections.abc import Iterator
from urllib.parse import urlsplit

from core.errors import DomainError, InvalidInputError

OutboundParseTier = Literal["strict_offline", "hybrid_public_only", "cloud_default"]
OUTBOUND_PARSE_TIERS: tuple[OutboundParseTier, ...] = (
    "strict_offline",
    "hybrid_public_only",
    "cloud_default",
)
# Higher number means stricter.
_TIER_STRICTNESS: dict[str, int] = {
    "strict_offline": 2,
    "hybrid_public_only": 1,
    "cloud_default": 0,
}
PUBLIC_VENDOR_CLASSIFICATIONS = frozenset({"public_vendor_material"})
_STRICT_OFFLINE_ALLOWED_OPERATIONS = frozenset(
    {
        "source_parser",
        "local_parser",
        "plugin.docling",
        "docling_intranet",
        "mineru_selfhosted_v1",
        "local_text_model",
    }
)
_PUBLIC_VISION_OPERATIONS = frozenset(
    {
        "vision_model",
        "vision_ocr",
        "vision_vlm",
        "vision_document",
        "vision",
        "public_vision",
        "cloud_vision",
        "mineru_cloud_v4",
        "mineru_http",
    }
)


class PrivacyOutboundBlocked(DomainError):
    code = "PRIVACY_OUTBOUND_BLOCKED"
    http_status = 403
    cli_exit = 3

    def __init__(self, message: str = "隐私策略禁止该内容外发解析", *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message, details=details or {})


PrivacyBlockedError = PrivacyOutboundBlocked
OutboundParseBlockedError = PrivacyOutboundBlocked

_DEFAULT_TIER: str | None = None
_ACTIVE_TIER: ContextVar[str | None] = ContextVar("gaw_outbound_parse_tier", default=None)
_ACTIVE_CLASSIFICATION: ContextVar[str | None] = ContextVar("gaw_parse_classification", default=None)
_ACTIVE_OPERATION: ContextVar[str | None] = ContextVar("gaw_outbound_operation", default=None)


def normalize_outbound_parse_tier(value: Any, *, field: str = "privacy.outbound_parse_tier") -> OutboundParseTier:
    tier = str(value or "").strip().lower()
    if tier not in OUTBOUND_PARSE_TIERS:
        raise InvalidInputError("不支持的解析外发隐私档位", field=field)
    return tier  # type: ignore[return-value]


def set_outbound_parse_tier(tier: str | None) -> None:
    global _DEFAULT_TIER
    _DEFAULT_TIER = None if tier is None else normalize_outbound_parse_tier(tier)


def get_outbound_parse_tier() -> OutboundParseTier:
    value = _ACTIVE_TIER.get() or _DEFAULT_TIER or os.environ.get("GAW_OUTBOUND_PARSE_TIER") or "cloud_default"
    return normalize_outbound_parse_tier(value)


def get_parse_classification() -> str | None:
    return _ACTIVE_CLASSIFICATION.get()


def get_outbound_operation() -> str | None:
    return _ACTIVE_OPERATION.get()


@contextmanager
def outbound_privacy_scope(
    *,
    tier: str | None = None,
    classification: str | None = None,
    operation: str | None = None,
) -> Iterator[None]:
    tokens = []
    if tier is not None:
        tokens.append((_ACTIVE_TIER, _ACTIVE_TIER.set(normalize_outbound_parse_tier(tier))))
    else:
        tokens.append((_ACTIVE_TIER, _ACTIVE_TIER.set(None)))
    tokens.append((_ACTIVE_CLASSIFICATION, _ACTIVE_CLASSIFICATION.set(classification)))
    tokens.append((_ACTIVE_OPERATION, _ACTIVE_OPERATION.set(operation)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def effective_outbound_parse_tier(
    org_tier: str = "cloud_default",
    project_tier: str | None = None,
) -> OutboundParseTier:
    """Project policy may only tighten, never loosen, the organization tier."""
    org = normalize_outbound_parse_tier(org_tier, field="organization.privacy.outbound_parse_tier")
    if project_tier is None or str(project_tier).strip() == "":
        return org
    project = normalize_outbound_parse_tier(project_tier, field="project.privacy.outbound_parse_tier")
    if _TIER_STRICTNESS[project] < _TIER_STRICTNESS[org]:
        raise InvalidInputError(
            "项目级隐私策略不得放宽组织级策略",
            code="OUTBOUND_PRIVACY_LOOSEN_FORBIDDEN",
            field="privacy.outbound_parse_tier",
            details={"organization": org, "project": project},
        )
    return project


def resolve_outbound_parse_tier(org_tier: str = "cloud_default", project_tier: str | None = None) -> OutboundParseTier:
    return effective_outbound_parse_tier(org_tier, project_tier)


def _is_public_endpoint(base_url: str | None) -> bool:
    if not base_url:
        return False
    host = (urlsplit(base_url).hostname or "").strip().lower()
    if not host or host in {"localhost", "127.0.0.1", "::1"}:
        return False
    if host.endswith(".local") or host.endswith(".internal"):
        return False
    try:
        from ipaddress import ip_address

        address = ip_address(host)
        return not (address.is_loopback or address.is_private or address.is_link_local)
    except ValueError:
        # Hostnames may resolve to a private/Tailnet address through the egress
        # allowlist; only clearly public textual hosts count as public here.
        return "." in host or host not in {"localhost"}


def assert_outbound_allowed(
    tier: str | None = None,
    *,
    classification: str | None = None,
    operation: str = "vision_model",
    public_endpoint: bool | None = None,
    material_kind: str | None = None,
) -> None:
    resolved_tier = normalize_outbound_parse_tier(tier) if tier else get_outbound_parse_tier()
    resolved_classification = classification if classification is not None else get_parse_classification()
    if resolved_classification is None and material_kind is not None:
        resolved_classification = material_kind
    normalized_classification = str(resolved_classification or "").strip().lower()
    op = str(operation or "vision_model").strip().lower()
    if public_endpoint is None:
        public_endpoint = op in _PUBLIC_VISION_OPERATIONS

    if resolved_tier == "strict_offline":
        if op not in _STRICT_OFFLINE_ALLOWED_OPERATIONS:
            raise PrivacyOutboundBlocked(
                "strict_offline 策略禁止公网视觉模型与云端解析外发",
                details={"tier": resolved_tier, "operation": op},
            )
        if public_endpoint and op not in {"source_parser", "local_parser"}:
            raise PrivacyOutboundBlocked(
                "strict_offline 策略仅允许本地或受控内网解析",
                details={"tier": resolved_tier, "operation": op, "reason": "public_endpoint_blocked"},
            )
        return

    if resolved_tier == "hybrid_public_only":
        if (
            (op in _PUBLIC_VISION_OPERATIONS or public_endpoint)
            and normalized_classification not in PUBLIC_VENDOR_CLASSIFICATIONS
        ):
            raise PrivacyOutboundBlocked(
                "hybrid_public_only 策略仅允许显式标记的公开厂商资料走云端解析",
                details={
                    "tier": resolved_tier,
                    "operation": op,
                    "classification": normalized_classification or "unspecified",
                },
            )
        return

    # cloud_default: existing OCR consent and outbound allowlist remain the gate.
    return


def enforce_outbound_http_privacy(
    *,
    kind: str,
    base_url: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> None:
    operation = _ACTIVE_OPERATION.get()
    if operation is None:
        lower_path = str(path or "").lower()
        lower_base = str(base_url or "").lower()
        if kind == "docling":
            if "/api/v4/" in lower_path or "mineru" in lower_base:
                operation = "mineru_cloud_v4"
            elif "/file_parse" in lower_path:
                operation = "mineru_selfhosted_v1"
            else:
                operation = "plugin.docling"
        elif kind == "model":
            payload = payload or {}
            serialized = str(payload)
            if "image_url" in serialized or "image_base64" in serialized:
                operation = "vision_model"
            else:
                operation = "local_text_model"
        else:
            operation = str(kind or "plugin.docling")
    public = _is_public_endpoint(base_url) or operation in _PUBLIC_VISION_OPERATIONS
    classification = _ACTIVE_CLASSIFICATION.get()
    if classification is None and isinstance(payload, dict):
        classification = payload.get("classification")
    assert_outbound_allowed(
        operation=operation,
        classification=classification,
        public_endpoint=public,
    )


__all__ = [
    "OUTBOUND_PARSE_TIERS",
    "OutboundParseBlockedError",
    "OutboundParseTier",
    "PUBLIC_VENDOR_CLASSIFICATIONS",
    "PrivacyBlockedError",
    "PrivacyOutboundBlocked",
    "assert_outbound_allowed",
    "effective_outbound_parse_tier",
    "enforce_outbound_http_privacy",
    "get_outbound_operation",
    "get_outbound_parse_tier",
    "get_parse_classification",
    "normalize_outbound_parse_tier",
    "outbound_privacy_scope",
    "resolve_outbound_parse_tier",
    "set_outbound_parse_tier",
]
