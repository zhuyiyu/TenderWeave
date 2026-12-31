from __future__ import annotations

from typing import Any
from core.services.core import CoreService
from core.services.workbench.repository import WorkbenchRepository

from .import_and_attachments import (
    _attachment_transaction,
)
from .lint_and_tables import (
    _build_batch_inputs, _build_draft_user_message, _clean_clause_response_text, _clean_table_cell,
    _deterministic_finalize_blocks, _deterministic_lint_remediate, _load_r3_policy, _mask, _mask_r3_text,
    _normalize_outline_writing_modes, _parse_markdown_table_to_blocks, _prose_to_chapter_out,
    _table_cells_to_blocks, _table_to_blocks, drift_guard, lint_chapter_text, lint_text,
)
from .outline_helpers import (
    _append_standard_chapter_blocks, _consolidate_outline_tree, _normalize_clause_paragraphs,
    _source_refs_from_basis,
)
from .prose_sanitize import (
    _assert_outbound_messages_safe, _clean_pipe_row_text, _content_numbers, _dedup_clause_requirements,
    _desens_prompt_suffix, _draft_denylist_unsafe, _external_bracket_clean, _extract_quote_bracket_spans,
    _heal_broken_chinese_punctuation, _load_draft_denylist_terms, _materialize_chapter_gaps,
    _minimal_evidence_ids, _normalize_batch_citations, _outbound_desens_active,
    _placeholder_entries_from_blocks, _prepare_sanitized_repair_message, _read_draft_denylist,
    _refresh_body_link_hashes, _replace_terms_with_role, _resolve_writing_mode_intent,
    _sanitize_clause_source_quote, _sanitize_draft_quote, _sanitize_external_prose_blocks,
    _sanitized_prompt_block, _select_chapter_reqs, _select_clause_requirements, _strip_allowed_brackets,
    _strip_internal_ids_from_text, _tender_quant_anchors, _unwrap_prose_text, _wrap_untrusted_data,
    is_procedural_requirement,
)
from .schemas import (
    BRACKET_RE, CN_NUMERAL_UNIT_RE, FORBIDDEN_PROMISE_RE, INTERNAL_ID_RE, LIST_LINE_RE, NON_T_SCHEDULE_RE,
    PSEUDO_ORDINAL_RE, RAW_JSON_SYNTAX_RE, RAW_MARKDOWN_PIPE_RE, SENSITIVE_TERM_RE, SUBJECTLESS_VERB_RE,
    SUBJECT_OK_RE, T_ORIGIN_RE, T_SCHEDULE_RE, _AI_META_PHRASE_RE, _BRACKET, _BROKEN_PUNCT_RE,
    _CHAPTER_BATCH_CACHE, _CHAPTER_CACHE_LOCK, _CHAPTER_DRAFT_LOCK, _CN_NUMERAL_MASK_RE,
    _COMMERCIAL_EXCLUDE_RE, _COMMERCIAL_INTENT_RE, _ChapterOut, _DEADLINE, _DraftParagraph, _DraftTable,
    _INTERNAL_CODE_ALL_RE, _INTERNAL_META_RE, _IndexedParagraphFix, _LEGAL_BRACKET_RE, _LIST, _LintRepairOut,
    _MANUAL_HEADING, _NUM_UNIT, _OutlineBucketOut, _OutlineNode, _OutlineOut, _OutlineSubChapter,
    _OutlineSynthNode, _OutlineSynthOut, _PIPE_SEP_RE, _PLACEHOLDER_ONLY_RE, _PROCEDURAL_SECTION_RE,
    _PROMISE, _PSEUDO, _SUBJECT, _SUPPLEMENT_ONLY_RE, _TECHNICAL_KEEP_RE, _TEMPLATE_GAP_MARKER_RE,
    _TICKET_PHRASE_RULES, _WHITELIST, _WHITELIST_RE,
)
from .outline_helpers import _Slice3OutlineHelperMixin
from .outline import _Slice3OutlineMixin
from .draft_prepare import _Slice3DraftPrepareMixin
from .draft_execute import _Slice3DraftExecuteMixin
from .import_and_attachments import _Slice3LifecycleMixin

class Slice3Mixin(_Slice3OutlineHelperMixin, _Slice3OutlineMixin, _Slice3DraftPrepareMixin, _Slice3DraftExecuteMixin, _Slice3LifecycleMixin):
    core: CoreService
    repo: WorkbenchRepository
    artifacts: Any
    _editor: Any
    pass

__all__ = [
    "BRACKET_RE", "CN_NUMERAL_UNIT_RE", "FORBIDDEN_PROMISE_RE", "INTERNAL_ID_RE", "LIST_LINE_RE",
    "NON_T_SCHEDULE_RE", "PSEUDO_ORDINAL_RE", "RAW_JSON_SYNTAX_RE", "RAW_MARKDOWN_PIPE_RE",
    "SENSITIVE_TERM_RE", "SUBJECTLESS_VERB_RE", "SUBJECT_OK_RE", "Slice3Mixin", "T_ORIGIN_RE",
    "T_SCHEDULE_RE", "_AI_META_PHRASE_RE", "_BRACKET", "_BROKEN_PUNCT_RE", "_CHAPTER_BATCH_CACHE",
    "_CHAPTER_CACHE_LOCK", "_CHAPTER_DRAFT_LOCK", "_CN_NUMERAL_MASK_RE", "_COMMERCIAL_EXCLUDE_RE",
    "_COMMERCIAL_INTENT_RE", "_ChapterOut", "_DEADLINE", "_DraftParagraph", "_DraftTable",
    "_INTERNAL_CODE_ALL_RE", "_INTERNAL_META_RE", "_IndexedParagraphFix", "_LEGAL_BRACKET_RE", "_LIST",
    "_LintRepairOut", "_MANUAL_HEADING", "_NUM_UNIT", "_OutlineBucketOut", "_OutlineNode", "_OutlineOut",
    "_OutlineSubChapter", "_OutlineSynthNode", "_OutlineSynthOut", "_PIPE_SEP_RE", "_PLACEHOLDER_ONLY_RE",
    "_PROCEDURAL_SECTION_RE", "_PROMISE", "_PSEUDO", "_SUBJECT", "_SUPPLEMENT_ONLY_RE",
    "_Slice3DraftExecuteMixin", "_Slice3DraftPrepareMixin", "_Slice3LifecycleMixin",
    "_Slice3OutlineHelperMixin", "_Slice3OutlineMixin", "_TECHNICAL_KEEP_RE", "_TEMPLATE_GAP_MARKER_RE",
    "_TICKET_PHRASE_RULES", "_WHITELIST", "_WHITELIST_RE", "_append_standard_chapter_blocks",
    "_assert_outbound_messages_safe", "_attachment_transaction", "_build_batch_inputs",
    "_build_draft_user_message", "_clean_clause_response_text", "_clean_pipe_row_text", "_clean_table_cell",
    "_consolidate_outline_tree", "_content_numbers", "_dedup_clause_requirements", "_desens_prompt_suffix",
    "_deterministic_finalize_blocks", "_deterministic_lint_remediate", "_draft_denylist_unsafe",
    "_external_bracket_clean", "_extract_quote_bracket_spans", "_heal_broken_chinese_punctuation",
    "_load_draft_denylist_terms", "_load_r3_policy", "_mask", "_mask_r3_text", "_materialize_chapter_gaps",
    "_minimal_evidence_ids", "_normalize_batch_citations", "_normalize_clause_paragraphs",
    "_normalize_outline_writing_modes", "_outbound_desens_active", "_parse_markdown_table_to_blocks",
    "_placeholder_entries_from_blocks", "_prepare_sanitized_repair_message", "_prose_to_chapter_out",
    "_read_draft_denylist", "_refresh_body_link_hashes", "_replace_terms_with_role",
    "_resolve_writing_mode_intent", "_sanitize_clause_source_quote", "_sanitize_draft_quote",
    "_sanitize_external_prose_blocks", "_sanitized_prompt_block", "_select_chapter_reqs",
    "_select_clause_requirements", "_source_refs_from_basis", "_strip_allowed_brackets",
    "_strip_internal_ids_from_text", "_table_cells_to_blocks", "_table_to_blocks", "_tender_quant_anchors",
    "_unwrap_prose_text", "_wrap_untrusted_data", "drift_guard", "is_procedural_requirement",
    "lint_chapter_text", "lint_text",
]
