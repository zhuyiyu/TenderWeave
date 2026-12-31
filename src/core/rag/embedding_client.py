"""Guarded outbound client for optional /embeddings and /rerank endpoints."""

from __future__ import annotations

import hashlib
import math
import re
import struct
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from core.model_router import client_headers
from core.rag.types import MAX_RERANK_CANDIDATES, PREPROCESS_VERSION
from core.services.outbound_http import (
    PROBE_LIMIT,
    OutboundPolicy,
    normalize_endpoint,
    request_json,
)
from core.storage.settings import SettingsError

EMBEDDINGS_ROUTE = "/embeddings"
RERANK_ROUTE = "/rerank"
MAX_EMBED_BATCH_ITEMS = 16
MAX_EMBED_BATCH_BYTES = 64 * 1024
MAX_RERANK_BYTES = 64 * 1024
RETRIEVAL_RESPONSE_LIMIT = 4 * 1024 * 1024
PROBE_TIMEOUT_SECONDS = 10.0
DEFAULT_RETRIEVAL_TIMEOUT_SECONDS = 20.0

_SAFE_SESSION_RE = re.compile(r"[^A-Za-z0-9._:/-]+")


class RetrievalClientError(RuntimeError):
    """Structured, safe-to-project error from guarded embedding or rerank calls."""

    def __init__(self, code: str, *, upstream_status: int | None = None) -> None:
        self.code = code
        self.upstream_status = upstream_status
        super().__init__(code)


@dataclass(frozen=True)
class EmbeddingEndpointConfig:
    provider_id: str
    base_url: str
    model_id: str
    api_key: str = ""
    allow_no_key: bool = False
    target: str = ""
    user_agent: str | None = None
    authorized: bool = True
    preprocess_version: str = PREPROCESS_VERSION

    @property
    def canonical_target(self) -> str:
        if self.target:
            return self.target
        return f"{normalize_endpoint(self.base_url)}{EMBEDDINGS_ROUTE}"

    def __repr__(self) -> str:
        return (
            f"EmbeddingEndpointConfig(provider_id={self.provider_id!r}, "
            f"base_url={self.base_url!r}, model_id={self.model_id!r}, "
            f"authorized={self.authorized!r}, preprocess_version={self.preprocess_version!r})"
        )


@dataclass(frozen=True)
class RerankEndpointConfig:
    provider_id: str
    base_url: str
    model_id: str
    api_key: str = ""
    allow_no_key: bool = False
    target: str = ""
    user_agent: str | None = None
    authorized: bool = True

    @property
    def canonical_target(self) -> str:
        if self.target:
            return self.target
        return f"{normalize_endpoint(self.base_url)}{RERANK_ROUTE}"

    def __repr__(self) -> str:
        return (
            f"RerankEndpointConfig(provider_id={self.provider_id!r}, "
            f"base_url={self.base_url!r}, model_id={self.model_id!r}, "
            f"authorized={self.authorized!r})"
        )


def canonical_embedding_fingerprint(
    *,
    provider_id: str,
    target: str,
    model_id: str,
    dimensions: int,
    preprocess_version: str = PREPROCESS_VERSION,
) -> str:
    """Deterministic fingerprint binding provider, canonical target, model, dim, and preprocess."""
    if dimensions <= 0:
        raise ValueError("dimensions must be positive")
    material = "|".join((
        provider_id.strip(),
        target.strip(),
        model_id.strip(),
        str(int(dimensions)),
        preprocess_version.strip() or PREPROCESS_VERSION,
    ))
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
    return f"emb-v1:{dimensions}:{digest}"


def pack_normalized_float32(values: Sequence[Any]) -> tuple[bytes, int, float]:
    """Validate finite numeric vector, L2-normalize, and pack little-endian float32 bytes."""
    if not isinstance(values, (list, tuple)) or not values:
        raise RetrievalClientError("embedding_invalid_vector")
    floats: list[float] = []
    sum_sq = 0.0
    for item in values:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise RetrievalClientError("embedding_invalid_vector")
        val = float(item)
        if not math.isfinite(val):
            raise RetrievalClientError("embedding_invalid_vector")
        floats.append(val)
        sum_sq += val * val
    if not math.isfinite(sum_sq) or sum_sq <= 0.0:
        raise RetrievalClientError("embedding_invalid_vector")
    l2_norm = math.sqrt(sum_sq)
    if not math.isfinite(l2_norm) or l2_norm <= 0.0:
        raise RetrievalClientError("embedding_invalid_vector")
    normalized = [val / l2_norm for val in floats]
    if any(not math.isfinite(val) for val in normalized):
        raise RetrievalClientError("embedding_invalid_vector")
    blob = struct.pack(f"<{len(normalized)}f", *normalized)
    return blob, len(normalized), l2_norm


def _session_id(prefix: str, token: str) -> str:
    cleaned = _SAFE_SESSION_RE.sub("-", token.strip() or "default").strip("-") or "default"
    full = f"{prefix}:{cleaned}"
    return full[:128]


def _map_settings_error(exc: SettingsError, kind: str) -> RetrievalClientError:
    if exc.code == "SETTINGS_PROBE_TIMEOUT":
        return RetrievalClientError(f"{kind}_timeout")
    if exc.code in {"SETTINGS_ENDPOINT_BLOCKED", "SETTINGS_INVALID_INPUT"}:
        return RetrievalClientError(f"{kind}_policy_blocked")
    if exc.code == "SETTINGS_UPSTREAM_LIMIT":
        return RetrievalClientError(f"{kind}_response_limit")
    if exc.code in {"SETTINGS_UPSTREAM_REDIRECT", "SETTINGS_UPSTREAM_BAD_RESPONSE"}:
        return RetrievalClientError(f"{kind}_bad_response")
    return RetrievalClientError(f"{kind}_unreachable")


def _validate_endpoint_config(
    *,
    kind: str,
    base_url: str,
    model_id: str,
    api_key: str,
    allow_no_key: bool,
    authorized: bool,
) -> str:
    if not authorized:
        raise RetrievalClientError(f"{kind}_unauthorized")
    if not base_url or not model_id:
        raise RetrievalClientError(f"{kind}_unconfigured")
    if not api_key and not allow_no_key:
        raise RetrievalClientError(f"{kind}_credential_unavailable")
    if api_key and api_key in model_id:
        raise RetrievalClientError(f"{kind}_policy_blocked")
    try:
        return normalize_endpoint(base_url)
    except SettingsError as exc:
        raise _map_settings_error(exc, kind) from None


def _check_text_budget(texts: Sequence[str], *, max_items: int, max_bytes: int, kind: str) -> list[str]:
    if not texts or len(texts) > max_items:
        raise RetrievalClientError(f"{kind}_budget_exceeded")
    cleaned: list[str] = []
    total_bytes = 0
    for text in texts:
        if not isinstance(text, str):
            raise RetrievalClientError(f"{kind}_invalid_input")
        total_bytes += len(text.encode("utf-8"))
        if total_bytes > max_bytes:
            raise RetrievalClientError(f"{kind}_budget_exceeded")
        cleaned.append(text)
    return cleaned


class GuardedRetrievalClient:
    """Single-provider, no-fallback guarded client using outbound_http.request_json exclusively."""

    def __init__(self, policy: OutboundPolicy | None = None) -> None:
        self._policy = policy

    @property
    def policy(self) -> OutboundPolicy:
        return self._policy if self._policy is not None else OutboundPolicy.from_env()

    def embed_texts(
        self,
        config: EmbeddingEndpointConfig,
        texts: Sequence[str],
        *,
        operation_id: str,
        deadline: float | None = None,
        before_send: Callable[[], None] | None = None,
        probe: bool = False,
    ) -> list[tuple[bytes, int, float]]:
        base_url = _validate_endpoint_config(
            kind="embedding",
            base_url=config.base_url,
            model_id=config.model_id,
            api_key=config.api_key,
            allow_no_key=config.allow_no_key,
            authorized=config.authorized,
        )
        items = _check_text_budget(
            texts,
            max_items=MAX_EMBED_BATCH_ITEMS,
            max_bytes=MAX_EMBED_BATCH_BYTES,
            kind="embedding",
        )
        session = (
            _session_id("gaw-probe:retrieval:embedding", operation_id)
            if probe
            else _session_id("gaw-retrieval", operation_id)
        )
        headers = client_headers(session, user_agent=config.user_agent or "")
        if config.api_key:
            headers["Authorization"] = f"Bearer {config.api_key}"
        cutoff = deadline if deadline is not None else (
            time.monotonic() + (PROBE_TIMEOUT_SECONDS if probe else DEFAULT_RETRIEVAL_TIMEOUT_SECONDS)
        )
        if probe:
            cutoff = min(cutoff, time.monotonic() + PROBE_TIMEOUT_SECONDS)
        limit = PROBE_LIMIT if probe else RETRIEVAL_RESPONSE_LIMIT
        try:
            status, data = request_json(
                self.policy,
                base_url,
                EMBEDDINGS_ROUTE,
                kind="model",
                method="POST",
                payload={"model": config.model_id, "input": items},
                headers=headers,
                deadline=cutoff,
                limit=limit,
                before_send=before_send,
            )
        except SettingsError as exc:
            raise _map_settings_error(exc, "embedding") from None
        if not 200 <= status < 300:
            code = "embedding_auth_failed" if status in {401, 403} else "embedding_upstream_error"
            raise RetrievalClientError(code, upstream_status=status)
        rows = data.get("data")
        if not isinstance(rows, list) or len(rows) != len(items):
            raise RetrievalClientError("embedding_invalid_vector", upstream_status=status)
        indexed: dict[int, tuple[bytes, int, float]] = {}
        expected_dims: int | None = None
        for pos, row in enumerate(rows):
            if not isinstance(row, dict):
                raise RetrievalClientError("embedding_invalid_vector", upstream_status=status)
            idx = row.get("index", pos)
            if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx < len(items) or idx in indexed:
                raise RetrievalClientError("embedding_invalid_vector", upstream_status=status)
            packed = pack_normalized_float32(row.get("embedding"))
            if expected_dims is None:
                expected_dims = packed[1]
            elif packed[1] != expected_dims:
                raise RetrievalClientError("embedding_dimension_mismatch", upstream_status=status)
            indexed[idx] = packed
        return [indexed[i] for i in range(len(items))]

    def rerank(
        self,
        config: RerankEndpointConfig,
        query: str,
        documents: Sequence[str],
        *,
        operation_id: str,
        top_n: int | None = None,
        deadline: float | None = None,
        before_send: Callable[[], None] | None = None,
        probe: bool = False,
    ) -> list[tuple[int, float]]:
        base_url = _validate_endpoint_config(
            kind="rerank",
            base_url=config.base_url,
            model_id=config.model_id,
            api_key=config.api_key,
            allow_no_key=config.allow_no_key,
            authorized=config.authorized,
        )
        if not isinstance(query, str) or not query.strip():
            raise RetrievalClientError("rerank_invalid_input")
        query_bytes = len(query.encode("utf-8"))
        if query_bytes >= MAX_RERANK_BYTES:
            raise RetrievalClientError("rerank_budget_exceeded")
        docs = _check_text_budget(
            documents,
            max_items=MAX_RERANK_CANDIDATES,
            max_bytes=MAX_RERANK_BYTES - query_bytes,
            kind="rerank",
        )
        session = (
            _session_id("gaw-probe:retrieval:rerank", operation_id)
            if probe
            else _session_id("gaw-retrieval", operation_id)
        )
        headers = client_headers(session, user_agent=config.user_agent or "")
        if config.api_key:
            headers["Authorization"] = f"Bearer {config.api_key}"
        cutoff = deadline if deadline is not None else (
            time.monotonic() + (PROBE_TIMEOUT_SECONDS if probe else DEFAULT_RETRIEVAL_TIMEOUT_SECONDS)
        )
        if probe:
            cutoff = min(cutoff, time.monotonic() + PROBE_TIMEOUT_SECONDS)
        limit = PROBE_LIMIT if probe else RETRIEVAL_RESPONSE_LIMIT
        payload: dict[str, Any] = {"model": config.model_id, "query": query, "documents": docs}
        if top_n is not None:
            payload["top_n"] = max(1, min(int(top_n), len(docs)))
        try:
            status, data = request_json(
                self.policy,
                base_url,
                RERANK_ROUTE,
                kind="model",
                method="POST",
                payload=payload,
                headers=headers,
                deadline=cutoff,
                limit=limit,
                before_send=before_send,
            )
        except SettingsError as exc:
            raise _map_settings_error(exc, "rerank") from None
        if not 200 <= status < 300:
            code = "rerank_auth_failed" if status in {401, 403} else "rerank_upstream_error"
            raise RetrievalClientError(code, upstream_status=status)
        rows = data.get("results")
        if rows is None:
            rows = data.get("data")
        if not isinstance(rows, list) or not rows:
            raise RetrievalClientError("rerank_bad_response", upstream_status=status)
        scored: list[tuple[int, float]] = []
        seen: set[int] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise RetrievalClientError("rerank_bad_response", upstream_status=status)
            idx = row.get("index")
            raw_score = row.get("relevance_score", row.get("score"))
            if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx < len(docs) or idx in seen:
                raise RetrievalClientError("rerank_bad_response", upstream_status=status)
            if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                raise RetrievalClientError("rerank_bad_response", upstream_status=status)
            score = float(raw_score)
            if not math.isfinite(score):
                raise RetrievalClientError("rerank_bad_response", upstream_status=status)
            seen.add(idx)
            scored.append((idx, score))
        scored.sort(key=lambda item: (-item[1], item[0]))
        return scored

    def probe_embedding(
        self,
        config: EmbeddingEndpointConfig,
        *,
        nonce: str,
        deadline: float | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Probe /embeddings using synthetic text only (10s timeout, 2 MiB response cap)."""
        packed = self.embed_texts(
            config,
            ["Synthetic retrieval connectivity check."],
            operation_id=nonce,
            deadline=deadline,
            before_send=before_send,
            probe=True,
        )
        _, dims, _ = packed[0]
        fingerprint = canonical_embedding_fingerprint(
            provider_id=config.provider_id,
            target=config.canonical_target,
            model_id=config.model_id,
            dimensions=dims,
            preprocess_version=config.preprocess_version,
        )
        return {"kind": "embedding", "dimensions": dims, "fingerprint": fingerprint}

    def probe_rerank(
        self,
        config: RerankEndpointConfig,
        *,
        nonce: str,
        deadline: float | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Probe /rerank using synthetic texts only (10s timeout, 2 MiB response cap)."""
        scored = self.rerank(
            config,
            "Synthetic connectivity query",
            ["Synthetic document A", "Synthetic document B"],
            operation_id=nonce,
            top_n=2,
            deadline=deadline,
            before_send=before_send,
            probe=True,
        )
        return {"kind": "rerank", "result_count": len(scored)}
