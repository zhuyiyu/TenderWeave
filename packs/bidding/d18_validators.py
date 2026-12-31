"""Backwards-compatible facade for D18/D023/Phase2b deterministic validators (DET-013..DET-025)."""

from __future__ import annotations

from packs.bidding.primitives.finding import PHASE2B_RULES_VERSION, mask_contact_number
from packs.bidding.primitives.policy import (
    extract_addendum_trigger_candidates, load_phrase_policy, load_skill_routing, mask_draft_ir_tokens,
)
from packs.bidding.primitives.security import detect_prompt_injection, scan_active_content_text
from packs.bidding.primitives.tokens import (
    ANY_REF_TOKEN_RE, INLINE_EVID_RE, PLACEHOLDER_TOKEN_RE, SECTION_CROSS_REF_RE,
)
from packs.bidding.rules.core_ledger import confirmed_addendum_findings
from packs.bidding.rules.document_layout import (
    DET_016_GREY_HEADER_PROFILES, DET_016_HEADER_GREY_ALLOWLIST, DET_016_WHITE_BG_ALLOWLIST,
    det_016_template_findings, det_017_post_render_findings, det_020_checklist_and_docx_layout_findings,
)
from packs.bidding.rules.paragraph_assist import det_018_paragraph_assist_findings
from packs.bidding.rules.assembly_qa import (
    det_019_vendor_owner_findings, det_023_vendor_reconciliation_findings,
    det_024_external_and_whole_bid_qa_findings, det_025_excel_and_ocr_gate_findings,
)
from packs.bidding.rules.registry import (
    ALL_RULE_IDS, D18_RULE_IDS, DEFAULT_REGISTRY, DEFAULT_RULES_BY_KIND, PHASE2B_RULE_IDS,
    REGISTERED_RULE_IDS, RULE_IDS, RuleRegistry, RuleSpec, validate_d18_snapshot,
)
from packs.bidding.rules.style_and_register import (
    det_021_style_rules_a_findings, det_022_style_rules_b_and_desensitize_findings, scan_text_by_register,
)
from packs.bidding.rules.workbench_patch import (
    det_013_annotation_findings, det_014_deviation_findings, det_015_outline_findings, render_section_cross_refs,
)

__all__ = [
    "ALL_RULE_IDS", "ANY_REF_TOKEN_RE", "D18_RULE_IDS", "DEFAULT_REGISTRY", "DEFAULT_RULES_BY_KIND",
    "DET_016_GREY_HEADER_PROFILES", "DET_016_HEADER_GREY_ALLOWLIST", "DET_016_WHITE_BG_ALLOWLIST",
    "INLINE_EVID_RE", "PHASE2B_RULES_VERSION", "PHASE2B_RULE_IDS", "PLACEHOLDER_TOKEN_RE", "REGISTERED_RULE_IDS", "RULE_IDS",
    "RuleRegistry", "RuleSpec", "SECTION_CROSS_REF_RE", "confirmed_addendum_findings",
    "det_013_annotation_findings", "det_014_deviation_findings", "det_015_outline_findings",
    "det_016_template_findings", "det_017_post_render_findings", "det_018_paragraph_assist_findings",
    "det_019_vendor_owner_findings", "det_020_checklist_and_docx_layout_findings",
    "det_021_style_rules_a_findings", "det_022_style_rules_b_and_desensitize_findings",
    "det_023_vendor_reconciliation_findings", "det_024_external_and_whole_bid_qa_findings",
    "det_025_excel_and_ocr_gate_findings", "detect_prompt_injection", "extract_addendum_trigger_candidates",
    "load_phrase_policy", "load_skill_routing", "mask_contact_number", "mask_draft_ir_tokens",
    "render_section_cross_refs", "scan_active_content_text", "scan_text_by_register", "validate_d18_snapshot",
]
