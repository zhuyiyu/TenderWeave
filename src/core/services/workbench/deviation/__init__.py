from __future__ import annotations

import time

from .risk import (
    _BANNED_RESPONSE_RE, _BARE_GT_UNIT_RE, _CLAUSE_SPLIT_RE, _COMMON_IMPORT_HEADERS, _COMPARE_RE,
    _CONDITION_RE, _DRAFT_BATCH_CHARS, _DRAFT_BATCH_SIZE, _DRAFT_BATCH_TIMEOUT_SECONDS,
    _DRAFT_BUDGET_SECONDS, _DRAFT_GRACE_SECONDS, _DRAFT_WORKERS, _EFFECTIVE_BOUND_METRICS, _FILTER_KEYS,
    _FLAG_VERDICT, _GBE_UNIT_RE, _LOWER_BOUND_PREFIX_RE, _LOWER_BOUND_SUFFIX_RE, _METRIC_AFTER_STOP_RE,
    _METRIC_ALIASES, _METRIC_HEAD_STRIP_RE, _METRIC_TAIL_STRIP_RE, _NUM_SPAN_RE, _RANK, _SCOPED_METRICS,
    _SCOPE_DANJI_RE, _SCOPE_ZHENGJI_RE, _UPPER_BOUND_PREFIX_RE, _UPPER_BOUND_SUFFIX_RE, _VERDICT_FLAG,
    _apply_metric_scope, _attr, _build_rich_spans, _clean_draft_response, _condition_bound_kind,
    _condition_unit, _eval_bound_entries, _export_rich_answer, _export_row_marker, _extract_clause_metric,
    _extract_clause_metric_core, _fallback_declarative_response, _has_col, _import_column_roles, _level,
    _like, _match_status, _missing_requirement_conditions, _norm, _parse_dt, _quantified_conditions,
    _risk_quantified_conditions, _risk_quantified_conditions_bound, _risk_status, _sanitize_pipe_artifacts,
    _strip_response_style, is_safe_import_diff, json_dumps,
)
from .service import DeviationService

__all__ = [
    "DeviationService", "_BANNED_RESPONSE_RE", "_BARE_GT_UNIT_RE", "_CLAUSE_SPLIT_RE",
    "_COMMON_IMPORT_HEADERS", "_COMPARE_RE", "_CONDITION_RE", "_DRAFT_BATCH_CHARS", "_DRAFT_BATCH_SIZE",
    "_DRAFT_BATCH_TIMEOUT_SECONDS", "_DRAFT_BUDGET_SECONDS", "_DRAFT_GRACE_SECONDS", "_DRAFT_WORKERS",
    "_EFFECTIVE_BOUND_METRICS", "_FILTER_KEYS", "_FLAG_VERDICT", "_GBE_UNIT_RE", "_LOWER_BOUND_PREFIX_RE",
    "_LOWER_BOUND_SUFFIX_RE", "_METRIC_AFTER_STOP_RE", "_METRIC_ALIASES", "_METRIC_HEAD_STRIP_RE",
    "_METRIC_TAIL_STRIP_RE", "_NUM_SPAN_RE", "_RANK", "_SCOPED_METRICS", "_SCOPE_DANJI_RE",
    "_SCOPE_ZHENGJI_RE", "_UPPER_BOUND_PREFIX_RE", "_UPPER_BOUND_SUFFIX_RE", "_VERDICT_FLAG",
    "_apply_metric_scope", "_attr", "_build_rich_spans", "_clean_draft_response", "_condition_bound_kind",
    "_condition_unit", "_eval_bound_entries", "_export_rich_answer", "_export_row_marker",
    "_extract_clause_metric", "_extract_clause_metric_core", "_fallback_declarative_response", "_has_col",
    "_import_column_roles", "_level", "_like", "_match_status", "_missing_requirement_conditions", "_norm",
    "_parse_dt", "_quantified_conditions", "_risk_quantified_conditions",
    "_risk_quantified_conditions_bound", "_risk_status", "_sanitize_pipe_artifacts", "_strip_response_style",
    "is_safe_import_diff", "json_dumps", "time",
]
