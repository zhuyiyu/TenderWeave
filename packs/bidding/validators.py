"""Backwards-compatible facade for DET-001..DET-012 & D18/Phase2b deterministic validators."""

from __future__ import annotations

from typing import Any

from core.models import Finding
from core.validation import ValidationContext
from packs.bidding.primitives.evidence import anchor_drift_findings, evidence_integrity_findings, wild_citation_findings
from packs.bidding.primitives.numbers import UNIT_ALIASES, bom_findings, compare_numeric, normalize_value, numeric_findings
from packs.bidding.primitives.policy import (
    SERVICE_TRIGGER_EQUIVALENCE_TABLE, ServiceTriggerNormalized, extract_addendum_trigger_candidates,
    load_forbidden_phrases, load_phrase_policy, load_skill_routing, mask_draft_ir_tokens,
    normalize_service_trigger, service_trigger_findings,
)
from packs.bidding.primitives.security import scan_active_content_text
from packs.bidding.primitives.tokens import (
    INLINE_EVID_RE, PLACEHOLDER_TOKEN_RE, SECTION_CROSS_REF_RE, check_id_sequence,
    extract_explicit_placeholders, id_sequence_findings, placeholder_release_findings,
)
from packs.bidding.rules.core_ledger import (
    confirmed_addendum_findings, det_001, det_002, det_003, det_004, det_005, det_006,
    det_007, det_008, det_009, det_010, det_011, det_012,
)
from packs.bidding.rules.style_and_register import scan_forbidden_phrases, scan_text_by_register

RULE_IDS: list[str] = [f"DET-{i:03d}" for i in range(1, 13)]
D18_RULE_IDS: list[str] = [f"DET-{i:03d}" for i in range(13, 19)]
PHASE2B_RULE_IDS: list[str] = [f"DET-{i:03d}" for i in range(19, 26)]
ALL_RULE_IDS: list[str] = [*RULE_IDS, *D18_RULE_IDS]
REGISTERED_RULE_IDS: list[str] = [*RULE_IDS, *D18_RULE_IDS, *PHASE2B_RULE_IDS]

_D18_LAZY_EXPORTS: frozenset[str] = frozenset({
    "DEFAULT_REGISTRY", "PHASE2B_RULES_VERSION", "RuleRegistry", "RuleSpec",
    "det_013_annotation_findings", "det_014_deviation_findings", "det_015_outline_findings",
    "det_016_template_findings", "det_017_post_render_findings", "det_018_paragraph_assist_findings",
    "det_019_vendor_owner_findings", "det_020_checklist_and_docx_layout_findings",
    "det_021_style_rules_a_findings", "det_022_style_rules_b_and_desensitize_findings",
    "det_023_vendor_reconciliation_findings", "det_024_external_and_whole_bid_qa_findings",
    "det_025_excel_and_ocr_gate_findings", "render_section_cross_refs", "validate_d18_snapshot",
})


def run_all(ctx: ValidationContext) -> tuple[list[Finding], dict[str, bool]]:
    from packs.bidding.rules.registry import DEFAULT_REGISTRY

    return DEFAULT_REGISTRY.run_context(ctx)


from typing import Any


def __getattr__(name: str) -> Any:
    if name in _D18_LAZY_EXPORTS:
        from packs.bidding import d18_validators

        return getattr(d18_validators, name)
    if name.startswith("det_02") or name.startswith("det_03") or name in {
        "UI_JARGON_RE", "is_manual_heading", "quote_is_verbatim",
    }:
        from packs.bidding import v11_validators

        return getattr(v11_validators, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_D18_LAZY_EXPORTS))
