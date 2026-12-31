from __future__ import annotations

from .dedup import (
    _bigram_jaccard, _build_stable_slices, _candidate_id, _candidate_topic_key, _clause_anchor_of,
    _consolidate_unverified_images, _cross_slice_candidate, _gap_topic_norm, _merge_evidence_refs,
    _merge_pair, _merge_semantic_candidates, _open_star_warning_count, _review_slice_binding,
    _semantic_candidate_id, _semantic_duplicate, _severity_rank, _strip_quotes_from_anchor,
    _strip_quotes_from_candidate, _valid_score,
)
from .forensic import (
    _forensic_probe_findings, _probe_findings_dispatch, forensic_probes,
)
from .graph import (
    _graph_semantic_review, build_review_graph, run_review_graph,
)
from .graph_nodes import (
    _graph_after_anchor, _graph_after_semantic, _graph_anchor_verify, _graph_documents_for,
    _graph_forensic_probes, _graph_synthesize_report,
)
from .ooxml_extract import (
    VISUAL_BID_ROLES, _ANCHOR_IDX_RE, _ANCHOR_SECTION_RE, _ANCHOR_SHA_RE, _COMMITMENT_HEADING_RE,
    _DEFAULT_VISUAL_MAX_IMAGES, _DEFAULT_VISUAL_NON_SENSITIVE_CAP, _DEFAULT_VISUAL_PAGE_BUDGET,
    _EMBEDDED_ANCHOR_RE, _MISSING_ASSERTION_RE, _VISUAL_COVERAGE_KEYS, _VISUAL_EVIDENCE_MARKER,
    _VISUAL_IMAGE_DEADLINE_SECONDS, _VISUAL_RETRYABLE_ERROR_CODES, _anchor, _annotate_finding_sources,
    _docx_document_text_with_anchors, _docx_image_relationships, _docx_section_structure,
    _docx_visual_images, _find_sentence, _probe, _read_source, _section_heading_level, _sentence_for,
    _target_source, _text_from_ooxml, _text_section_structure, normalize_commitment, parse_review_document,
    parse_review_document_path,
)
from .runtime import (
    ReviewEpochLost, ReviewRuntime, _LeaseFencedReviewSaver, _trace, open_review_saver,
)
from .state import (
    NODES, REVIEW_STATE_VERSION, ReviewGraphState, ReviewVisualOut, VisualField, VisualImageExtract, _LOGGER,
    _NUMBER_PATTERNS, _OBLIGATION_MODALS, _PLACEHOLDER_RE, _REAL_NEGATIVE_RE, _SECTION_HEADING_RE,
    _SECTION_TOC_LEADER_RE, _SECTION_TOC_RE, _TEMPLATE_WORDS, _TENSE_POLLUTION_RE, _as_json_dict,
    _build_review_context_fp, _build_shared_review_baseline, _escape_untrusted, canonical_digest, thread_id,
    _semantic_norm,
)
from .vision_review import (
    _apply_embedded_visual_context, _embedded_images_by_section, _guard_unverified_embedded_image_findings,
    _has_substantive_commitment_prose, _replace_embedded_image_anchors, _review_embedded_images,
    _slice_visual_appendix, _star_warning_scope_entries, _unverified_image_scope_entries, _visual_cache_hit,
    _visual_evidence_text, _visual_pending_accounting, _visual_review_item,
)
from .vision_select import (
    _EXPLICIT_IMG_IDX_RE, _PENDING_VISUAL_MENTION_RE, _accepted_block_text, _anchor_value,
    _docx_embedded_image_records, _embedded_image_groups, _env_int, _group_is_decorative, _image_zone_tags,
    _iter_docx_blocks, _lease_current, _load_embedded_image_documents, _normalized_selected_images,
    _pdf_embedded_image_records, _probe_embedded_image, _visual_cache_key, _visual_payload,
    _visual_review_workers, select_embedded_images_for_vision,
)

from .structured_diff import structured_diff, structured_document_diff

__all__ = [
    "NODES", "REVIEW_STATE_VERSION", "ReviewEpochLost", "ReviewGraphState", "ReviewRuntime",
    "ReviewVisualOut", "VISUAL_BID_ROLES", "VisualField", "VisualImageExtract", "_ANCHOR_IDX_RE",
    "_ANCHOR_SECTION_RE", "_ANCHOR_SHA_RE", "_COMMITMENT_HEADING_RE", "_DEFAULT_VISUAL_MAX_IMAGES",
    "_DEFAULT_VISUAL_NON_SENSITIVE_CAP", "_DEFAULT_VISUAL_PAGE_BUDGET", "_EMBEDDED_ANCHOR_RE",
    "_EXPLICIT_IMG_IDX_RE", "_LOGGER", "_LeaseFencedReviewSaver", "_MISSING_ASSERTION_RE",
    "_NUMBER_PATTERNS", "_OBLIGATION_MODALS", "_PENDING_VISUAL_MENTION_RE", "_PLACEHOLDER_RE",
    "_REAL_NEGATIVE_RE", "_SECTION_HEADING_RE", "_SECTION_TOC_LEADER_RE", "_SECTION_TOC_RE",
    "_TEMPLATE_WORDS", "_TENSE_POLLUTION_RE", "_VISUAL_COVERAGE_KEYS", "_VISUAL_EVIDENCE_MARKER",
    "_VISUAL_IMAGE_DEADLINE_SECONDS", "_VISUAL_RETRYABLE_ERROR_CODES", "_accepted_block_text", "_anchor",
    "_anchor_value", "_annotate_finding_sources", "_apply_embedded_visual_context", "_as_json_dict",
    "_bigram_jaccard", "_build_review_context_fp", "_build_shared_review_baseline", "_build_stable_slices",
    "_candidate_id", "_candidate_topic_key", "_clause_anchor_of", "_consolidate_unverified_images",
    "_cross_slice_candidate", "_docx_document_text_with_anchors", "_docx_embedded_image_records",
    "_docx_image_relationships", "_docx_section_structure", "_docx_visual_images", "_embedded_image_groups",
    "_embedded_images_by_section", "_env_int", "_escape_untrusted", "_find_sentence",
    "_forensic_probe_findings", "_gap_topic_norm", "_graph_after_anchor", "_graph_after_semantic",
    "_graph_anchor_verify", "_graph_documents_for", "_graph_forensic_probes", "_graph_semantic_review",
    "_graph_synthesize_report", "_group_is_decorative", "_guard_unverified_embedded_image_findings",
    "_has_substantive_commitment_prose", "_image_zone_tags", "_iter_docx_blocks", "_lease_current",
    "_load_embedded_image_documents", "_merge_evidence_refs", "_merge_pair", "_merge_semantic_candidates",
    "_normalized_selected_images", "_open_star_warning_count", "_pdf_embedded_image_records", "_probe",
    "_probe_embedded_image", "_probe_findings_dispatch", "_read_source", "_replace_embedded_image_anchors",
    "_review_embedded_images", "_review_slice_binding", "_section_heading_level", "_semantic_candidate_id",
    "_semantic_duplicate", "_semantic_norm", "_sentence_for", "_severity_rank", "_slice_visual_appendix",
    "_star_warning_scope_entries", "_strip_quotes_from_anchor", "_strip_quotes_from_candidate",
    "_target_source", "_text_from_ooxml", "_text_section_structure", "_trace",
    "_unverified_image_scope_entries", "_valid_score", "_visual_cache_hit", "_visual_cache_key",
    "_visual_evidence_text", "_visual_payload", "_visual_pending_accounting", "_visual_review_item",
    "_visual_review_workers", "build_review_graph", "canonical_digest", "forensic_probes",
    "normalize_commitment", "open_review_saver", "parse_review_document", "parse_review_document_path",
    "run_review_graph", "select_embedded_images_for_vision", "thread_id",
    "structured_diff", "structured_document_diff",
]
