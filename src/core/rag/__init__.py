"""Local hybrid retrieval, bidding chunking, guarded embedding/rerank, and context assembly."""

from core.rag.chunker import BiddingChunker
from core.rag.context_assembler import ContextAssembler, compare_shadow_contexts
from core.rag.embedding_client import (
    EmbeddingEndpointConfig,
    GuardedRetrievalClient,
    RerankEndpointConfig,
    RetrievalClientError,
    canonical_embedding_fingerprint,
    pack_normalized_float32,
)
from core.rag.hybrid_retriever import HybridRetriever
from core.rag.indexer import IndexBuildReceipt, IndexSourceInput, ScopedIndexBuilder
from core.rag.types import (
    CHUNKER_VERSION,
    DEFAULT_CHUNK_OVERLAP_PERCENT,
    DEFAULT_CHUNK_TARGET_CHARS,
    DEFAULT_TOP_K,
    MAX_CHUNK_OVERLAP_PERCENT,
    MAX_CHUNK_TARGET_CHARS,
    MAX_TOP_K,
    RRF_K,
    AnchorEntry,
    ChunkRecord,
    ContextAssemblyRequest,
    ContextBundle,
    ContextLaneBlock,
    RetrievalBudget,
    RetrievalQuery,
    RetrievalReceipt,
    RetrievalResult,
    RetrievedChunk,
)

__all__ = [
    "AnchorEntry",
    "BiddingChunker",
    "CHUNKER_VERSION",
    "ChunkRecord",
    "ContextAssembler",
    "ContextAssemblyRequest",
    "ContextBundle",
    "ContextLaneBlock",
    "DEFAULT_CHUNK_OVERLAP_PERCENT",
    "DEFAULT_CHUNK_TARGET_CHARS",
    "DEFAULT_TOP_K",
    "EmbeddingEndpointConfig",
    "GuardedRetrievalClient",
    "HybridRetriever",
    "MAX_CHUNK_OVERLAP_PERCENT",
    "MAX_CHUNK_TARGET_CHARS",
    "MAX_TOP_K",
    "RRF_K",
    "RerankEndpointConfig",
    "RetrievalBudget",
    "RetrievalQuery",
    "RetrievalReceipt",
    "RetrievalResult",
    "RetrievedChunk",
    "canonical_embedding_fingerprint",
    "compare_shadow_contexts",
    "pack_normalized_float32",
]
