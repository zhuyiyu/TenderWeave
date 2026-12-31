from __future__ import annotations

import docx
import time

from .addendum import (
    _TenderAddendumMixin,
)
from .batch_runner import (
    _TenderBatchRunnerMixin,
)
from .batching import (
    BodyBatch, BodySlice, _BatchBuilder, _UnitBatchMeta, _effective_pdf_page, _empty_slice_overhead,
    _extract_word_covered, _locate_span_in_text, _merge_and_reconstruct_requirements,
    _normalize_unit_for_batch, _plan_body_batches, _render_body_batch, _spans_overlap, _split_body_unit,
    _star_slice_covered,
)
from .chapter_map import (
    _apply_chapter_substantive_guards, _build_chapter_map, _chapter_has_substantive_content, _chapter_stats,
    _chapter_units_for_extract, _domain_for_requirement, _generic_units, _hidden_commercial,
    _is_chapter_own_heading, _is_chapter_template_only, _is_chapter_toc_or_blank, _is_format_table_title,
    _page_number, _render_chapter_map_prompt,
)
from .cleaning import (
    _ai_datetime, _all_repeated_noise, _chapter_classification, _chapter_has_decided_hint,
    _chapter_heading_parts, _clean_units, _detect_separated_tech_spec, _extract_bid_deadline_fallback,
    _filter_toc_and_composition_clusters, _is_chapter_header_cell, _is_chapter_placeholder,
    _is_empty_format_cells, _is_empty_format_table_row, _is_noise_table_row,
    _is_procurement_word_commercial_heading, _is_pure_blank_signature, _is_table_header_row,
    _leading_clause_code, _line_key, _looks_like_noise, _needs_pdf_vision_ocr, _repeated_line_keys,
    _strip_chapter_placeholders, _strip_pdf_running_headers_footers,
)
from .extract_stage import (
    _TenderExtractStageMixin,
)
from .ingest_orchestrator import (
    _TenderIngestOrchestratorMixin,
)
from .normalize import (
    _TenderNormalizeMixin, _addendum_context, _ai_envelope, _clean_timeline_data, _clean_timeline_quote,
    _date_key, _detect_bid_conflict, _extract_word_outline_product, _is_trusted_word_product_candidate,
    _is_valid_product_name, _merge_ai_timelines, _norm_table_header, _normalize_ai_requirements,
    _page_for_quote, _repair_ai_quotes, _rule_timeline, _table_product_column, _timeline_field_for,
    _timeline_payload, _valid_scaled_rect, _valid_source_ref, _verified_unit_product, _verified_vendor_scope,
)
from .ocr_and_prepare import (
    _TenderOcrPrepareMixin,
)
from .physical_units import (
    _analyze_word_table_columns, _cell_at_grid_col, _is_pdf_heading_only, _iter_pdf_physical_units,
    _iter_physical_line_units, _pdf_physical_units, _physical_line_units,
)
from .publish import (
    _TenderPublishMixin,
)
from .schemas import (
    BODY_ATTEMPT_SECONDS, HALF_ATTEMPT_SECONDS, MATERIAL_KIND_ENUM, MAX_BATCH_CHARS, MAX_BATCH_PDF_PAGES,
    MAX_BATCH_UNITS, MAX_TENDER_OCR_PAGES, MAX_TIMEOUT_SPLIT_DEPTH, MAX_UNIT_CHARS, MAX_UNIT_SLICES,
    MAX_VERIFY_CONTEXT_CHARS, SINGLE_UNIT_RETRY_SECONDS, SkipReason, TenderLimits, _ACTION_HINT_RE,
    _ADDENDUM_NON_REQ_PLACEHOLDERS, _AIEnvelope, _AIRequirement, _AITimeline, _ASCII_LIMIT_RE,
    _AUX_HEADER_NAMES, _BLANK_PAGE_RE, _BLANK_SIGNATURE_FRAGMENT_RE, _BLANK_SIGNATURE_RE, _BodyEnvelope,
    _BodyRequirement, _BodySkippedUnit, _CHAPTER_HEADER_TOKENS, _CHAPTER_HEAD_RE, _CHAPTER_PREFIX_RE,
    _CLAUSE_CODE_RE, _CLAUSE_START_RE, _CLEAN_BOILERPLATE, _COMMERCIAL_HINTS, _COMPOUND_SPLIT_RE,
    _CORE_CHAPTER_WORDS, _CROSS_PRODUCT_SCOPE_RE, _ChapterAssignment, _ChapterMapOut, _FORMAT_TITLE_RE,
    _HARD_DISQUALIFY_RE, _HASH_MARK_RE, _HIDDEN_COMMERCIAL, _LEVEL_PRIORITY, _LOGGER, _MULTI_TOC_SEG_RE,
    _NOISE_HINT_RE, _NUMBERING_RE, _PAGE_FOOTER_RE, _PAGE_PREFIX_RE, _PLACEHOLDER_CHARS_RE,
    _PLACEHOLDER_TAG_RE, _PROC_WORD_COMM_PREFIXES, _PROC_WORD_TECH_EXCLUSIONS, _PRODUCT_HEADER_NAMES,
    _PSEUDO_PRODUCT_RE, _REQ_HEADER_NAMES, _REQ_ID_RE, _SCORE_POINT_RE, _SEQ_HEADER_NAMES, _SHA_RE,
    _SIGNATURE_RE, _SIGN_LINE_COLON_RE, _SIGN_TOKEN_ONLY_RE, _SUBSTANTIVE_NUM_UNIT_RE,
    _SupplementalBodyEnvelope, _TABLE_SUMMARY_NOISE_RE, _TECH_HINTS, _TEMPLATE_HINTS,
    _TENDER_ADDENDUM_INSTRUCTION, _TENDER_BODY_INSTRUCTION, _TENDER_SUPPLEMENTAL_INSTRUCTION,
    _TIMELINE_FIELDS, _TIMELINE_METADATA_RE, _TOC_LINE_RE, _TOC_STYLE_ID_RE, _TenderOcrPageOut, _TimelineOut,
    _VENDOR_DUTY_RE, _VENDOR_ENTITY_RE, _VENDOR_EXCLUSION_RE, _VERIFY_HEADER_NAMES, _WORD_BANNER_RE,
    _WORKBENCH_ID_RE, _batch_keys, _checkpoint_resume_ref, _clean_quote_text, _clean_segment,
    _clean_word_cell_text, _extract_banner_table_heading, _infer_material_kind_fallback,
    _is_strict_must_extract, _is_toc_entry_line, _marker_level, _normalize_quote, _original_marker,
    _quote_covered, _read_bounded_int_env, _requirement_key, _row_get, _slice_key_for, _split_quote,
    _strip_page_noise, _tender_deadline, _tender_error, _tender_instruction, _tender_limits,
    _unit_coord_signature, _valid_workbench_id, _word_cell_source_text,
)
from .service import (
    TenderService,
)
from .view_and_patch import (
    _TenderViewPatchMixin,
)
from .warnings_and_resume import (
    _TenderWarningsResumeMixin, _format_ocr_warning_message, _rollover_open_warnings, _warning_cycle_floor,
)

__all__ = [
    "BODY_ATTEMPT_SECONDS", "BodyBatch", "BodySlice", "HALF_ATTEMPT_SECONDS", "MATERIAL_KIND_ENUM",
    "MAX_BATCH_CHARS", "MAX_BATCH_PDF_PAGES", "MAX_BATCH_UNITS", "MAX_TENDER_OCR_PAGES",
    "MAX_TIMEOUT_SPLIT_DEPTH", "MAX_UNIT_CHARS", "MAX_UNIT_SLICES", "MAX_VERIFY_CONTEXT_CHARS",
    "SINGLE_UNIT_RETRY_SECONDS", "SkipReason", "TenderLimits", "TenderService", "_ACTION_HINT_RE",
    "_ADDENDUM_NON_REQ_PLACEHOLDERS", "_AIEnvelope", "_AIRequirement", "_AITimeline", "_ASCII_LIMIT_RE",
    "_AUX_HEADER_NAMES", "_BLANK_PAGE_RE", "_BLANK_SIGNATURE_FRAGMENT_RE", "_BLANK_SIGNATURE_RE",
    "_BatchBuilder", "_BodyEnvelope", "_BodyRequirement", "_BodySkippedUnit", "_CHAPTER_HEADER_TOKENS",
    "_CHAPTER_HEAD_RE", "_CHAPTER_PREFIX_RE", "_CLAUSE_CODE_RE", "_CLAUSE_START_RE", "_CLEAN_BOILERPLATE",
    "_COMMERCIAL_HINTS", "_COMPOUND_SPLIT_RE", "_CORE_CHAPTER_WORDS", "_CROSS_PRODUCT_SCOPE_RE",
    "_ChapterAssignment", "_ChapterMapOut", "_FORMAT_TITLE_RE", "_HARD_DISQUALIFY_RE", "_HASH_MARK_RE",
    "_HIDDEN_COMMERCIAL", "_LEVEL_PRIORITY", "_LOGGER", "_MULTI_TOC_SEG_RE", "_NOISE_HINT_RE",
    "_NUMBERING_RE", "_PAGE_FOOTER_RE", "_PAGE_PREFIX_RE", "_PLACEHOLDER_CHARS_RE", "_PLACEHOLDER_TAG_RE",
    "_PROC_WORD_COMM_PREFIXES", "_PROC_WORD_TECH_EXCLUSIONS", "_PRODUCT_HEADER_NAMES", "_PSEUDO_PRODUCT_RE",
    "_REQ_HEADER_NAMES", "_REQ_ID_RE", "_SCORE_POINT_RE", "_SEQ_HEADER_NAMES", "_SHA_RE", "_SIGNATURE_RE",
    "_SIGN_LINE_COLON_RE", "_SIGN_TOKEN_ONLY_RE", "_SUBSTANTIVE_NUM_UNIT_RE", "_SupplementalBodyEnvelope",
    "_TABLE_SUMMARY_NOISE_RE", "_TECH_HINTS", "_TEMPLATE_HINTS", "_TENDER_ADDENDUM_INSTRUCTION",
    "_TENDER_BODY_INSTRUCTION", "_TENDER_SUPPLEMENTAL_INSTRUCTION", "_TIMELINE_FIELDS",
    "_TIMELINE_METADATA_RE", "_TOC_LINE_RE", "_TOC_STYLE_ID_RE", "_TenderAddendumMixin",
    "_TenderBatchRunnerMixin", "_TenderExtractStageMixin", "_TenderIngestOrchestratorMixin",
    "_TenderNormalizeMixin", "_TenderOcrPageOut", "_TenderOcrPrepareMixin", "_TenderPublishMixin",
    "_TenderViewPatchMixin", "_TenderWarningsResumeMixin", "_TimelineOut", "_UnitBatchMeta",
    "_VENDOR_DUTY_RE", "_VENDOR_ENTITY_RE", "_VENDOR_EXCLUSION_RE", "_VERIFY_HEADER_NAMES",
    "_WORD_BANNER_RE", "_WORKBENCH_ID_RE", "_addendum_context", "_ai_datetime", "_ai_envelope",
    "_all_repeated_noise", "_analyze_word_table_columns", "_apply_chapter_substantive_guards", "_batch_keys",
    "_build_chapter_map", "_cell_at_grid_col", "_chapter_classification", "_chapter_has_decided_hint",
    "_chapter_has_substantive_content", "_chapter_heading_parts", "_chapter_stats",
    "_chapter_units_for_extract", "_checkpoint_resume_ref", "_clean_quote_text", "_clean_segment",
    "_clean_timeline_data", "_clean_timeline_quote", "_clean_units", "_clean_word_cell_text", "_date_key",
    "_detect_bid_conflict", "_detect_separated_tech_spec", "_domain_for_requirement", "_effective_pdf_page",
    "_empty_slice_overhead", "_extract_banner_table_heading", "_extract_bid_deadline_fallback",
    "_extract_word_covered", "_extract_word_outline_product", "_filter_toc_and_composition_clusters",
    "_format_ocr_warning_message", "_generic_units", "_hidden_commercial", "_infer_material_kind_fallback",
    "_is_chapter_header_cell", "_is_chapter_own_heading", "_is_chapter_placeholder",
    "_is_chapter_template_only", "_is_chapter_toc_or_blank", "_is_empty_format_cells",
    "_is_empty_format_table_row", "_is_format_table_title", "_is_noise_table_row", "_is_pdf_heading_only",
    "_is_procurement_word_commercial_heading", "_is_pure_blank_signature", "_is_strict_must_extract",
    "_is_table_header_row", "_is_toc_entry_line", "_is_trusted_word_product_candidate",
    "_is_valid_product_name", "_iter_pdf_physical_units", "_iter_physical_line_units",
    "_leading_clause_code", "_line_key", "_locate_span_in_text", "_looks_like_noise", "_marker_level",
    "_merge_ai_timelines", "_merge_and_reconstruct_requirements", "_needs_pdf_vision_ocr",
    "_norm_table_header", "_normalize_ai_requirements", "_normalize_quote", "_normalize_unit_for_batch",
    "_original_marker", "_page_for_quote", "_page_number", "_pdf_physical_units", "_physical_line_units",
    "_plan_body_batches", "_quote_covered", "_read_bounded_int_env", "_render_body_batch",
    "_render_chapter_map_prompt", "_repair_ai_quotes", "_repeated_line_keys", "_requirement_key",
    "_rollover_open_warnings", "_row_get", "_rule_timeline", "_slice_key_for", "_spans_overlap",
    "_split_body_unit", "_split_quote", "_star_slice_covered", "_strip_chapter_placeholders",
    "_strip_page_noise", "_strip_pdf_running_headers_footers", "_table_product_column", "_tender_deadline",
    "_tender_error", "_tender_instruction", "_tender_limits", "_timeline_field_for", "_timeline_payload",
    "_unit_coord_signature", "_valid_scaled_rect", "_valid_source_ref", "_valid_workbench_id",
    "_verified_unit_product", "_verified_vendor_scope", "_warning_cycle_floor", "_word_cell_source_text",
    "docx", "time",
]
