"""Contracts and hard bounds for R3 local hybrid retrieval and context assembly."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from core.models import ActorContext, Scope

CHUNKER_VERSION = "bidding-chunker-v1"
PREPROCESS_VERSION = "v1"

MIN_CHUNK_TARGET_CHARS = 200
DEFAULT_CHUNK_TARGET_CHARS = 2000
MAX_CHUNK_TARGET_CHARS = 2600

MIN_CHUNK_OVERLAP_PERCENT = 0
DEFAULT_CHUNK_OVERLAP_PERCENT = 20
MAX_CHUNK_OVERLAP_PERCENT = 25

MIN_TOP_K = 1
DEFAULT_TOP_K = 12
MAX_TOP_K = 20

MAX_LEXICAL_CANDIDATES = 40
MAX_VECTOR_CANDIDATES = 40
MAX_RERANK_CANDIDATES = 20
RRF_K = 60

RetrievalPurpose = Literal[
    "stage_extract",
    "stage_selection",
    "stage_draft",
    "deviation_assist",
    "paragraph_assist",
    "review_qa",
    "source_search",
    "ocr_review",
]

ALLOWED_PURPOSES = frozenset({
    "stage_extract",
    "stage_selection",
    "stage_draft",
    "deviation_assist",
    "paragraph_assist",
    "review_qa",
    "source_search",
    "ocr_review",
})

# Trusted authoritative source priority (lower value = higher priority on tie-break).
SOURCE_ROLE_PRIORITY = {
    "addendum": 0,
    "procurement": 1,
    "response": 2,
    "reference": 3,
}


@dataclass(frozen=True)
class RetrievalBudget:
    top_k: int = DEFAULT_TOP_K
    max_chars: int = 24000
    lexical_limit: int = MAX_LEXICAL_CANDIDATES
    vector_limit: int = MAX_VECTOR_CANDIDATES
    rerank_limit: int = MAX_RERANK_CANDIDATES

    def normalized(self) -> RetrievalBudget:
        return RetrievalBudget(
            top_k=max(MIN_TOP_K, min(int(self.top_k), MAX_TOP_K)),
            max_chars=max(500, min(int(self.max_chars), 120000)),
            lexical_limit=max(1, min(int(self.lexical_limit), MAX_LEXICAL_CANDIDATES)),
            vector_limit=max(1, min(int(self.vector_limit), MAX_VECTOR_CANDIDATES)),
            rerank_limit=max(1, min(int(self.rerank_limit), MAX_RERANK_CANDIDATES)),
        )


@dataclass(frozen=True)
class RetrievalQuery:
    scope: Scope
    actor: ActorContext
    purpose: str
    query: str
    source_roles: tuple[str, ...] = ("procurement", "addendum", "response")
    active_version_only: bool = True
    budget: RetrievalBudget = field(default_factory=RetrievalBudget)
    include_reference: bool = False
    include_unverified_ocr: bool = False
    source_doc_id: str | None = None


@dataclass(frozen=True)
class ChunkRecord:
    chunk_id: str
    source_doc_id: str
    source_version: int
    source_kind: str
    source_sha256: str
    chunker_version: str
    ordinal: int
    chunk_kind: str
    heading_path: str
    page_or_section: str
    raw_text: str
    search_text: str
    header_anchor: dict[str, Any] = field(default_factory=dict)
    row_anchor: dict[str, Any] = field(default_factory=dict)
    unit_ids: list[int] = field(default_factory=list)
    is_ocr_confirmed: bool = False
    ocr_revision: int | None = None
    token_count: int = 0

    def to_storage_row(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "source_doc_id": self.source_doc_id,
            "source_version": self.source_version,
            "source_kind": self.source_kind,
            "source_sha256": self.source_sha256,
            "chunker_version": self.chunker_version,
            "ordinal": self.ordinal,
            "chunk_kind": self.chunk_kind,
            "heading_path": self.heading_path,
            "page_or_section": self.page_or_section,
            "raw_text": self.raw_text,
            "search_text": self.search_text,
            "header_anchor": self.header_anchor,
            "row_anchor": self.row_anchor,
            "unit_ids": self.unit_ids,
            "is_ocr_confirmed": self.is_ocr_confirmed,
            "ocr_revision": self.ocr_revision,
            "token_count": self.token_count,
        }


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: str
    source_doc_id: str
    source_version: int
    source_kind: str
    source_sha256: str
    version_label: str
    origin_label: str
    chunk_kind: str
    heading_path: str
    page_or_section: str
    raw_text: str
    header_anchor: dict[str, Any]
    row_anchor: dict[str, Any]
    unit_ids: list[int]
    is_ocr_confirmed: bool
    ocr_revision: int | None
    score: float
    lexical_rank: int | None = None
    vector_rank: int | None = None
    rerank_score: float | None = None


@dataclass(frozen=True)
class RetrievalReceipt:
    mode: str  # "hybrid_reranked" | "hybrid" | "lexical_only" | "legacy_fallback"
    degraded_reason: str | None
    generation_id: str | None
    lexical_candidates: int
    vector_candidates: int
    reranked_candidates: int
    selected_count: int
    char_count: int
    grants_evidence_authority: bool = False


@dataclass(frozen=True)
class RetrievalResult:
    items: list[RetrievedChunk]
    receipt: RetrievalReceipt


@dataclass(frozen=True)
class AnchorEntry:
    anchor_id: str
    chunk_id: str
    source_doc_id: str
    source_version: int
    source_sha256: str
    source_kind: str
    page_or_section: str
    heading_path: str
    unit_ids: list[int]
    header_anchor: dict[str, Any]
    row_anchor: dict[str, Any]
    authority_lane: str  # "authoritative" | "confirmed_ocr" | "reference"
    is_ocr_confirmed: bool = False
    ocr_revision: int | None = None


@dataclass(frozen=True)
class ContextLaneBlock:
    anchor_id: str
    authority_lane: str
    source_doc_id: str
    page_or_section: str
    heading_path: str
    untrusted_text: str
    style_reference_only: bool = False
    ocr_unverified: bool = False
    ocr_review_state: str | None = None
    ocr_revision: int | None = None


@dataclass(frozen=True)
class ContextAssemblyRequest:
    scope: Scope
    actor: ActorContext
    purpose: str
    query: str
    source_roles: tuple[str, ...] = ("procurement", "addendum", "response")
    active_version_only: bool = True
    budget: RetrievalBudget = field(default_factory=RetrievalBudget)
    include_reference: bool = False
    include_unverified_ocr: bool = False
    source_doc_id: str | None = None


@dataclass(frozen=True)
class ContextBundle:
    purpose: str
    authoritative_blocks: list[ContextLaneBlock]
    confirmed_ocr_blocks: list[ContextLaneBlock]
    reference_blocks: list[ContextLaneBlock]
    anchor_index: list[AnchorEntry]
    receipt: RetrievalReceipt
