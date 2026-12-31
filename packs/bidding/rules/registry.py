"""Declarative RuleSpec & RuleRegistry driving DET-001..DET-025 and validate_d18_snapshot."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Literal

from pydantic import ValidationError

from core.models import Finding
from core.validation import ValidationContext, finding
from packs.bidding.d18_schemas import D18Snapshot
from packs.bidding.rules.core_ledger import (
    confirmed_addendum_findings, det_001, det_002, det_003, det_004, det_005, det_006,
    det_007, det_008, det_009, det_010, det_011, det_012,
)
from packs.bidding.rules.document_layout import (
    det_016_template_findings, det_017_post_render_findings, det_020_checklist_and_docx_layout_findings,
)
from packs.bidding.rules.paragraph_assist import det_018_paragraph_assist_findings
from packs.bidding.rules.assembly_qa import (
    det_019_vendor_owner_findings, det_023_vendor_reconciliation_findings,
    det_024_external_and_whole_bid_qa_findings, det_025_excel_and_ocr_gate_findings,
)
from packs.bidding.rules.style_and_register import (
    det_021_style_rules_a_findings, det_022_style_rules_b_and_desensitize_findings, scan_text_by_register,
)
from packs.bidding.rules.workbench_patch import (
    det_013_annotation_findings, det_014_deviation_findings, det_015_outline_findings,
)

RULE_IDS: list[str] = [f"DET-{i:03d}" for i in range(1, 13)]
D18_RULE_IDS: list[str] = [f"DET-{i:03d}" for i in range(13, 19)]
PHASE2B_RULE_IDS: list[str] = [f"DET-{i:03d}" for i in range(19, 26)]
ALL_RULE_IDS: list[str] = [*RULE_IDS, *D18_RULE_IDS]
REGISTERED_RULE_IDS: list[str] = [*RULE_IDS, *D18_RULE_IDS, *PHASE2B_RULE_IDS]

DEFAULT_RULES_BY_KIND: dict[str, tuple[str, ...]] = {
    "annotation": ("DET-013",),
    "deviation": ("DET-014", "DET-008", "DET-009", "DET-015", "DET-017"),
    "outline": ("DET-015", "DET-008"),
    "template": ("DET-016",),
    "export": ("DET-008", "DET-014", "DET-015", "DET-016", "DET-017"),
    "reconciliation": ("DET-016", "DET-017"),
    "paragraph_assist": ("DET-008", "DET-009", "DET-015", "DET-018"),
    "material_owner": ("DET-019",),
    "vendor_checklist": ("DET-016", "DET-020"),
    "style_rules_a": ("DET-021",),
    "style_rules_b": ("DET-022",),
    "excel_export": ("DET-025",),
    "ocr_gate": ("DET-025",),
    "vendor_reconciliation": ("DET-023",),
    "external_review": ("DET-024",),
    "whole_bid_assembly_qa": ("DET-024",),
}


@dataclass(frozen=True)
class RuleSpec:
    rule_id: str
    scope: Literal["stage_ctx", "snapshot"]
    handler: Callable[..., list[Finding]]
    order: int
    snapshot_kinds: frozenset[str] = frozenset()
    default_severity: str = "blocker"
    rules_version: str = "phase2b-det-v1"
    filter_by_active: bool = False


class RuleRegistry:
    """Declarative registry executing stage-context and snapshot deterministic rules in fixed order."""

    def __init__(self) -> None:
        self._ctx_rules: list[RuleSpec] = []
        self._snap_rules: list[RuleSpec] = []

    def register(self, spec: RuleSpec) -> None:
        bucket = self._ctx_rules if spec.scope == "stage_ctx" else self._snap_rules
        bucket.append(spec)
        bucket.sort(key=lambda s: s.order)

    @property
    def context_rules(self) -> tuple[RuleSpec, ...]:
        return tuple(self._ctx_rules)

    @property
    def snapshot_rules(self) -> tuple[RuleSpec, ...]:
        return tuple(self._snap_rules)

    def all_rule_ids(self) -> list[str]:
        return sorted({s.rule_id for s in (*self._ctx_rules, *self._snap_rules)})

    def run_context(self, ctx: ValidationContext, rule_ids: Iterable[str] | None = None) -> tuple[list[Finding], dict[str, bool]]:
        selected = set(rule_ids) if rule_ids is not None else None
        findings: list[Finding] = []
        for spec in self._ctx_rules:
            if selected is None or spec.rule_id in selected:
                findings.extend(spec.handler(ctx))
        rule_results = {rule: True for rule in RULE_IDS}
        for item in findings:
            if item.blocking:
                rule_results[item.rule_id] = False
        return findings, rule_results

    def run_snapshot(self, snapshot: dict[str, Any] | D18Snapshot) -> list[Finding]:
        try:
            snap = snapshot if isinstance(snapshot, D18Snapshot) else D18Snapshot.model_validate(snapshot)
        except ValidationError as exc:
            return [finding("DET-013", "D18_SNAPSHOT_INVALID", f"validate_d18_snapshot 输入快照格式非法: {exc.errors()[0].get('msg', str(exc))}", target_id="d18_snapshot")]

        active_rules = set(snap.rules) if snap.rules else set(DEFAULT_RULES_BY_KIND.get(snap.kind, ()))
        release_mode = snap.release_mode or ("formal" if snap.kind == "export" else "review_draft")
        findings: list[Finding] = []
        for spec in self._snap_rules:
            if spec.snapshot_kinds and snap.kind not in spec.snapshot_kinds:
                continue
            if not spec.filter_by_active and spec.rule_id not in active_rules:
                continue
            out = spec.handler(snap, release_mode)
            findings.extend(f for f in out if not spec.filter_by_active or f.rule_id in active_rules)
        return findings


def _snap_det_014(snap: D18Snapshot, rm: str) -> list[Finding]:
    cand = snap.candidate.get("deviation_output", snap.candidate) if snap.kind == "export" else snap.candidate
    if not (isinstance(cand, dict) and cand.get("rows") is not None):
        return []
    return det_014_deviation_findings(snap.inputs.get("deviation_input"), cand, release_mode=rm, observations=snap.observations)


def _snap_det_015(snap: D18Snapshot, rm: str) -> list[Finding]:
    raw_secs = snap.inputs.get("active_outline_sections") or snap.observations.get("active_outline_sections") or []
    active_secs: dict[str, Any] = dict(raw_secs) if isinstance(raw_secs, dict) else {
        (str(n["section_id"]) if isinstance(n, dict) else str(n.section_id)): n
        for n in raw_secs if (isinstance(n, dict) and n.get("section_id")) or hasattr(n, "section_id")
    }
    texts: dict[str, str] = dict(snap.candidate.get("texts_by_origin") or {})
    for row in snap.candidate.get("rows") or []:
        if isinstance(row, dict) and row.get("row_id"):
            texts.setdefault(str(row["row_id"]), str(row.get("bidder_response_text", "")))
    for sec in snap.candidate.get("sections") or []:
        if isinstance(sec, dict) and (sid := str(sec.get("section_id") or sec.get("draft_id") or "")):
            texts.setdefault(sid, str(sec.get("response_text", sec.get("text", ""))))
    expected_rev = snap.candidate.get("expected_outline_revision")
    if not texts and expected_rev is None:
        return []
    return det_015_outline_findings(
        texts, active_secs, expected_outline_revision=expected_rev,
        current_outline_revision=snap.outline_revision or snap.observations.get("current_outline_revision"), release_mode=rm,
    )


def _snap_det_016(snap: D18Snapshot, rm: str) -> list[Finding]:
    if (tpl := snap.inputs.get("template")) is None:
        return []
    return det_016_template_findings(
        tpl, snap.observations.get("observed_table") or snap.candidate.get("observed_table"),
        confirmation_state=str(snap.observations.get("template_confirmation_state", snap.inputs.get("confirmation_state", "confirmed"))),
        release_mode=rm, ooxml_observations=snap.observations.get("ooxml") or {},
        export_profile_id=snap.inputs.get("export_profile_id") or snap.observations.get("export_profile_id"),
        template_allows_grey_header=bool(snap.inputs.get("template_allows_grey_header", False)), layout=snap.inputs.get("layout"),
    )


def _snap_det_008(snap: D18Snapshot, _rm: str) -> list[Finding]:
    stage = "post_render" if snap.kind == "export" else "draft_ir"
    return [
        f for sec in (snap.candidate.get("sections") or []) if isinstance(sec, dict)
        for f in scan_text_by_register(
            str(sec.get("response_text", sec.get("text", ""))), str(sec.get("section_id") or sec.get("draft_id") or "section"),
            writing_register=str(sec["writing_register"]) if sec.get("writing_register") else None,
            grounding_status=sec.get("grounding_status"), cited_evidence_ids=sec.get("cited_evidence_ids"), audit_stage=stage,
        )
    ]


def _snap_det_017(snap: D18Snapshot, rm: str) -> list[Finding]:
    r_obs, four_hop = snap.observations.get("render") or {}, list(snap.observations.get("four_hop_records") or [])
    if not r_obs and not four_hop:
        return []
    return det_017_post_render_findings(
        rendered_paragraphs=r_obs.get("paragraphs") or (), rendered_tables=r_obs.get("tables") or (),
        rendered_headers_footers=r_obs.get("headers_footers") or (), page_sections=r_obs.get("page_sections") or (),
        declared_item_count=r_obs.get("declared_item_count"), observed_item_indices=r_obs.get("observed_item_indices"),
        four_hop_records=four_hop, release_mode=rm, target_id=str(r_obs.get("target_id", "docx_export")),
    )


def _build_default_registry() -> RuleRegistry:
    reg = RuleRegistry()
    for idx, fn in enumerate((det_001, det_002, det_003, det_004, det_005, det_006, det_007, det_008, det_009, det_010, det_011, det_012), start=1):
        reg.register(RuleSpec(rule_id=f"DET-{idx:03d}", scope="stage_ctx", handler=fn, order=idx))
    for spec in (
        RuleSpec("DET-010", "snapshot", lambda s, _: confirmed_addendum_findings(s.inputs.get("confirmed_addendum_directives") or [], s.candidate, units_by_doc=s.observations.get("units_by_doc") or s.inputs.get("units_by_doc") or {}), 10),
        RuleSpec("DET-013", "snapshot", lambda s, _: det_013_annotation_findings(s.inputs, s.candidate, observations=s.observations), 13, frozenset({"annotation"})),
        RuleSpec("DET-014", "snapshot", _snap_det_014, 14, frozenset({"deviation", "export"})),
        RuleSpec("DET-015", "snapshot", _snap_det_015, 15, frozenset({"outline", "deviation", "export"})),
        RuleSpec("DET-016", "snapshot", _snap_det_016, 16, frozenset({"template", "export", "reconciliation", "vendor_checklist"})),
        RuleSpec("DET-008", "snapshot", _snap_det_008, 17, frozenset({"outline", "export"})),
        RuleSpec("DET-017", "snapshot", _snap_det_017, 18, frozenset({"export", "reconciliation", "deviation"})),
        RuleSpec("DET-018", "snapshot", lambda s, _: det_018_paragraph_assist_findings(s.inputs.get("paragraph_assist_input", s.inputs), s.candidate or None, current_revisions=s.observations.get("current_revisions"), current_outline_revision=s.observations.get("current_outline_revision", s.outline_revision)), 19, frozenset({"paragraph_assist"}), filter_by_active=True),
        RuleSpec("DET-019", "snapshot", lambda s, rm: det_019_vendor_owner_findings(s.candidate.get("requirements") or s.inputs.get("requirements") or [], confirmation_states=s.observations.get("confirmation_states") or {}, context_texts=s.observations.get("context_texts") or {}, release_mode=rm), 20, frozenset({"material_owner"})),
        RuleSpec("DET-020", "snapshot", lambda s, _: det_020_checklist_and_docx_layout_findings(s.observations, target_id=str(s.candidate.get("artifact_id", "vendor_materials_checklist_docx"))), 21, frozenset({"vendor_checklist"})),
        RuleSpec("DET-021", "snapshot", lambda s, _: det_021_style_rules_a_findings(s.candidate.get("sections") or s.inputs.get("sections") or []), 22, frozenset({"style_rules_a"})),
        RuleSpec("DET-023", "snapshot", lambda s, _: det_023_vendor_reconciliation_findings(s.observations, target_id=str(s.candidate.get("review_run_id", "vendor_reconciliation"))), 23, frozenset({"vendor_reconciliation"})),
        RuleSpec("DET-024", "snapshot", lambda s, _: det_024_external_and_whole_bid_qa_findings(s.observations, target_id=str(s.candidate.get("review_run_id", "review"))), 24, frozenset({"external_review", "whole_bid_assembly_qa"})),
        RuleSpec("DET-025", "snapshot", lambda s, _: det_025_excel_and_ocr_gate_findings(s.observations, target_id=str(s.candidate.get("artifact_id", "excel_or_ocr_export"))), 25, frozenset({"excel_export", "ocr_gate"})),
        RuleSpec("DET-022", "snapshot", lambda s, _: det_022_style_rules_b_and_desensitize_findings(s.candidate.get("rows") or s.inputs.get("rows") or [], texts=s.candidate.get("sections") or s.inputs.get("sections") or [], external_reference_texts=s.inputs.get("external_reference_texts") or [], authorized_entities=s.inputs.get("authorized_entities") or [], project_facts=s.inputs.get("project_facts") or [], phase=str(s.observations.get("review_phase") or "drafting")), 26, frozenset({"style_rules_b"})),
    ):
        reg.register(spec)
    return reg


DEFAULT_REGISTRY = _build_default_registry()


def run_all(ctx: ValidationContext) -> tuple[list[Finding], dict[str, bool]]:
    return DEFAULT_REGISTRY.run_context(ctx)


def validate_d18_snapshot(snapshot: dict[str, Any] | D18Snapshot) -> list[Finding]:
    return DEFAULT_REGISTRY.run_snapshot(snapshot)
