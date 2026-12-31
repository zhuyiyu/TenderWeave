"""Unified evidence integrity, citation consistency, anchor drift, and provenance checks."""

from __future__ import annotations

from datetime import date
from typing import Any, Iterable

from core.models import Finding
from core.validation import ValidationEvidence
from packs.bidding.primitives.finding import FindingCollector
from packs.bidding.primitives.numbers import as_date
from packs.bidding.primitives.tokens import INLINE_EVID_RE

_INTEGRITY_CODE_MAP = {
    "missing_pages": "EVIDENCE_MISSING_PAGES",
    "expired": "EVIDENCE_EXPIRED",
    "out_of_scope": "EVIDENCE_MODEL_MISMATCH",
    "scanned_unverified": "EVIDENCE_SCANNED_UNVERIFIED",
}


def wild_citation_findings(
    text: str, cited_evidence_ids: Iterable[str], allowed_ids: set[str], *,
    target_id: str, claimed_compliance: str, submission_phase: str = "at_bid_submission",
) -> list[Finding]:
    inline, cited = set(INLINE_EVID_RE.findall(text)), set(cited_evidence_ids)
    fc = FindingCollector("DET-009")
    if unbound := inline - cited:
        fc.block("INLINE_CITATION_UNBOUND", f"正文行内引用未列入 cited_evidence_ids: {sorted(unbound)}", target_id=target_id, details={"inline_ids": sorted(inline), "cited_evidence_ids": sorted(cited)})
    if missing_inline := cited - inline:
        fc.block("CITED_NOT_IN_RESPONSE_TEXT", f"cited_evidence_ids 中声明的证据未在正文行内以 [EVID-xxx] 标注: {sorted(missing_inline)}", target_id=target_id, details={"missing_inline_ids": sorted(missing_inline), "inline_ids": sorted(inline), "cited_evidence_ids": sorted(cited)})
    if wild := (inline | cited) - allowed_ids:
        fc.block("WILD_CITATION_DETECTED", f"存在越权或未核准野引用: {sorted(wild)}", target_id=target_id, details={"wild_ids": sorted(wild), "allowed_ids": sorted(allowed_ids)})
    if claimed_compliance == "compliant" and not (inline and cited) and submission_phase != "not_required":
        fc.block("UNSUPPORTED_COMPLIANT_CLAIM", "无任何有效证据引用却声明 compliant", target_id=target_id)
    return fc.items


def anchor_drift_findings(drafts: Iterable[dict[str, Any]], section_index: dict[str, str]) -> list[Finding]:
    fc = FindingCollector("DET-011")
    for draft in drafts:
        section_path, actual = str(draft.get("section_path", "")), draft.get("page_locator")
        expected = section_index.get(section_path)
        if actual and expected and actual != expected:
            fc.block("ANCHOR_DRIFT_DETECTED", f"终稿定位漂移: {section_path} 台账={actual} 合稿={expected}", target_id=str(draft.get("draft_id", section_path)), details={"section_path": section_path, "expected": expected, "actual": actual})
    return fc.items


def evidence_integrity_findings(
    evidence: ValidationEvidence, configs: list[dict[str, Any]], bid_deadline: date | None, *, target_id: str
) -> list[Finding]:
    loc, eid, sdoc = evidence.locator, evidence.evidence_id, evidence.source_doc_id
    integrity = str(loc.get("integrity_status", "complete"))
    fc = FindingCollector("DET-004")
    if integrity != "complete":
        fc.block(_INTEGRITY_CODE_MAP.get(integrity, "EVIDENCE_NOT_COMPLETE"), f"证据 {eid} 完整性为 {integrity}，不得视为有效证明", target_id=target_id, source_doc_id=sdoc, details={"evidence_id": eid, "integrity_status": integrity})
    missing_pages = loc.get("missing_pages") or []
    expected, actual = loc.get("page_count_expected"), loc.get("page_count_actual")
    if missing_pages or (expected is not None and actual is not None and int(actual) < int(expected)):
        fc.block("EVIDENCE_MISSING_PAGES", f"证据 {eid} 缺页: missing_pages={missing_pages}", target_id=target_id, source_doc_id=sdoc, details={"evidence_id": eid, "missing_pages": missing_pages})
    if (valid_until := as_date(loc.get("valid_until"))) and bid_deadline and valid_until < bid_deadline:
        fc.block("EVIDENCE_EXPIRED", f"证据 {eid} 有效期截止 {valid_until} 早于投标截止日 {bid_deadline}", target_id=target_id, source_doc_id=sdoc, details={"evidence_id": eid, "valid_until": str(valid_until), "bid_deadline": str(bid_deadline)})
    covered_models = [str(m) for m in loc.get("covered_models") or []]
    if covered_models and str(loc.get("evidence_type", "")) in {"official_spec", "test_report", "service_commitment"}:
        models = {str(c.get("model_spec", "")) for c in configs}
        if models and not (models & set(covered_models)):
            fc.block("EVIDENCE_MODEL_MISMATCH", f"证据覆盖型号 {covered_models} 与实配 {sorted(models)} 不匹配", target_id=target_id, source_doc_id=sdoc, details={"evidence_id": eid, "covered_models": covered_models, "offered_models": sorted(models)})
    return fc.items


def is_evidence_expired(valid_until_raw: Any, bid_deadline: date | None) -> bool:
    valid_until = as_date(valid_until_raw)
    return bool(valid_until and bid_deadline and valid_until < bid_deadline)
