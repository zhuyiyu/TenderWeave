"""Read-only retrieval status projection, runtime endpoint resolution, and audit deltas."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from core.rag.embedding_client import (
    EMBEDDINGS_ROUTE,
    RERANK_ROUTE,
    EmbeddingEndpointConfig,
    RerankEndpointConfig,
)
from core.rag.types import RRF_K
from core.services.ocr_adapter import OPENAI_PROTOCOL, ocr_target
from core.services.outbound_http import OutboundPolicy, normalize_endpoint
from core.services.settings_values import (
    RETRIEVAL_BOUNDS,
    ResolvedValues,
    provider_fields,
)
from core.storage.settings import SettingsError

if TYPE_CHECKING:
    from core.services.settings import SettingsService

_REINDEX_KEYS = frozenset({"retrieval.chunk_target_chars", "retrieval.chunk_overlap_percent"})


def _endpoint_display(base_url: str | None) -> str | None:
    if not base_url:
        return None
    parsed = urlsplit(base_url)
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else None


def _slot_projection(
    values: ResolvedValues,
    assignment: dict[str, Any],
    *,
    human: bool,
) -> dict[str, Any]:
    state = str(assignment.get("state") or "unconfigured")
    provider_id = assignment.get("provider_id")
    model_id = assignment.get("model_id")
    source = str(assignment.get("source") or "default")
    configured = bool(provider_id and model_id and state != "unconfigured")
    ready = configured and state == "ready"
    reason_code: str | None = None
    if not configured:
        reason_code = "unassigned"
    elif not ready:
        reason_code = state
    endpoint_display: str | None = None
    if configured and human and provider_id:
        try:
            fields, _ = provider_fields(values.snapshot, str(provider_id))
            endpoint_display = _endpoint_display(fields.get("base_url"))
        except SettingsError:
            endpoint_display = None
    return {
        "configured": configured,
        "ready": ready,
        "provider_id": provider_id if configured else None,
        "model_id": model_id if configured else None,
        "source": source,
        "state": "unassigned" if not configured else state,
        "reason_code": reason_code,
        "endpoint_display": endpoint_display,
    }


def build_retrieval_projection(
    values: ResolvedValues,
    assignments: dict[str, dict[str, Any]],
    docling_plugin: dict[str, Any],
    *,
    human: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build read-only `retrieval` and `capabilities` DTOs safe for human and service tokens."""
    emb = _slot_projection(values, assignments.get("embedding", {}), human=human)
    rr = _slot_projection(values, assignments.get("rerank", {}), human=human)
    vector_ready = bool(emb["ready"])
    rerank_switch = bool(values.value("rag.rerank.enabled")) if "rag.rerank.enabled" in values.values else False
    rerank_ready = bool(rr["ready"] and rerank_switch)

    if vector_ready and rerank_ready:
        effective_mode = "hybrid_reranked"
    elif vector_ready:
        effective_mode = "hybrid"
    elif rerank_ready:
        effective_mode = "lexical_reranked"
    else:
        effective_mode = "lexical_only"

    degraded_reason: str | None = None
    if emb["configured"] and not vector_ready:
        degraded_reason = f"embedding_{emb['reason_code']}"
    elif rerank_switch and rr["configured"] and not rerank_ready:
        degraded_reason = f"rerank_{rr['reason_code']}"

    params: dict[str, dict[str, Any]] = {}
    for key, (_, low, high, _) in RETRIEVAL_BOUNDS.items():
        short = key.removeprefix("retrieval.")
        entry = values.values[key]
        params[short] = {
            "value": entry["value"],
            "source": entry["source"],
            "min": low,
            "max": high,
            "clamped": bool(entry.get("clamped", False)),
        }

    retrieval = {
        "effective_mode": effective_mode,
        "lexical_ready": True,
        "vector_ready": vector_ready,
        "rerank_ready": rerank_ready,
        "degraded_reason": degraded_reason,
        "embedding": emb,
        "rerank": rr,
        "rerank_enabled": rerank_switch,
        "params": params,
        "rrf_k": RRF_K,
        "external_call_possible": bool(vector_ready or rerank_ready),
    }
    capabilities = {
        "lexical_retrieval": {
            "available": True,
            "mode": "scoped_bm25",
            "source": "builtin",
            "reason_code": None,
        },
        "vector_retrieval": {
            "available": vector_ready,
            "mode": "local_float32_cosine" if vector_ready else "disabled",
            "source": emb["source"],
            "reason_code": emb["reason_code"],
        },
        "rerank": {
            "available": rerank_ready,
            "mode": "guarded_http_rerank" if rerank_ready else "disabled",
            "source": rr["source"],
            "reason_code": rr["reason_code"],
        },
        "docling": {
            "available": bool(docling_plugin.get("available")),
            "mode": str(docling_plugin.get("mode") or "disabled"),
            "source": str(docling_plugin.get("source") or "default"),
            "reason_code": docling_plugin.get("reason_code"),
        },
    }
    return retrieval, capabilities


def resolve_retrieval_runtime(
    service: SettingsService,
    values: ResolvedValues,
    *,
    policy: OutboundPolicy | None,
    load_keys: bool = True,
) -> dict[str, Any]:
    """Resolve runtime Embedding/Rerank endpoint configs safely (zero outbound on missing/blocked)."""
    user_agent = values.value("models.client_ua")
    emb_cfg: EmbeddingEndpointConfig | None = None
    rr_cfg: RerankEndpointConfig | None = None

    rerank_switch = bool(values.value("rag.rerank.enabled")) if "rag.rerank.enabled" in values.values else False
    for slot, key in (("embedding", "models.embedding"), ("rerank", "models.rerank")):
        if slot == "rerank" and not rerank_switch:
            continue
        selection, source = values.selection(key)
        state, fields = service._selected(values, selection, source)
        if not fields or state != "ready" or selection is None:
            continue
        base_url = fields.get("base_url")
        if not base_url or policy is None:
            continue
        try:
            policy.check_static(base_url)
        except SettingsError:
            continue
        provider_id = str(fields["provider_id"])
        model_id = str(selection["model_id"])
        allow_no_key = bool(fields.get("allow_no_key"))
        api_key = ""
        if load_keys:
            try:
                api_key = service._key(
                    values.snapshot,
                    ("provider", provider_id, "api_key"),
                    ocr_target(base_url, OPENAI_PROTOCOL),
                )
            except SettingsError:
                continue
            if not api_key and not allow_no_key:
                continue
        canonical_base = normalize_endpoint(base_url)
        if slot == "embedding":
            emb_cfg = EmbeddingEndpointConfig(
                provider_id=provider_id,
                base_url=canonical_base,
                model_id=model_id,
                api_key=api_key,
                allow_no_key=allow_no_key,
                target=f"{canonical_base}{EMBEDDINGS_ROUTE}",
                user_agent=user_agent,
                authorized=True,
            )
        else:
            rr_cfg = RerankEndpointConfig(
                provider_id=provider_id,
                base_url=canonical_base,
                model_id=model_id,
                api_key=api_key,
                allow_no_key=allow_no_key,
                target=f"{canonical_base}{RERANK_ROUTE}",
                user_agent=user_agent,
                authorized=True,
            )

    return {
        "embedding_config": emb_cfg,
        "rerank_config": rr_cfg,
        "chunk_target_chars": int(values.value("retrieval.chunk_target_chars")),
        "chunk_overlap_percent": int(values.value("retrieval.chunk_overlap_percent")),
        "top_k": int(values.value("retrieval.top_k")),
    }


def retrieval_audit_delta(
    before: ResolvedValues,
    after: ResolvedValues,
) -> dict[str, Any]:
    """Build structured audit metadata for retrieval setting transitions."""
    watched = ("models.embedding", "models.rerank", *RETRIEVAL_BOUNDS.keys())
    transitions: dict[str, dict[str, Any]] = {}
    for key in watched:
        old = before.values[key]
        new = after.values[key]
        if old != new:
            transitions[key] = {
                "old": {"value": old["value"], "source": old["source"]},
                "new": {"value": new["value"], "source": new["source"]},
            }
    if not transitions:
        return {}
    return {
        "retrieval_transitions": transitions,
        "retrieval_reindex_required": bool(_REINDEX_KEYS & transitions.keys()),
    }
