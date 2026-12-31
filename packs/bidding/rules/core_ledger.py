"""Core ledger deterministic rules DET-001..DET-012 and Stage 2 confirmed-addendum guard."""

from __future__ import annotations

from typing import Any, Iterable

from core.grounding.anchor_verifier import iter_anchors, verify_quote_against_units
from core.models import Finding
from core.validation import ValidationContext, ValidationItem
from packs.bidding.primitives.evidence import (
    anchor_drift_findings,
    evidence_integrity_findings,
    wild_citation_findings,
)
from packs.bidding.primitives.finding import FindingCollector
from packs.bidding.primitives.numbers import bom_findings, numeric_findings
from packs.bidding.primitives.policy import (
    extract_addendum_trigger_candidates,
    normalize_service_trigger,
    service_trigger_findings,
)
from packs.bidding.primitives.tokens import id_sequence_findings
from packs.bidding.rules.style_and_register import scan_text_by_register
from packs.bidding.schemas import ClauseExtractionOutput


def _current(ctx: ValidationContext, kind: str) -> list[ValidationItem]:
    return [item for item in ctx.items if item.item_kind == kind]


def _links_for(ctx: ValidationContext, req_id: str) -> list[ValidationItem]:
    return [link for link in _current(ctx, "evidence_link") if link.body.get("req_id") == req_id]


def _configs_for_link(ctx: ValidationContext, link: ValidationItem) -> list[ValidationItem]:
    ids = list(link.body.get("config_ids") or [])
    return [item for item in _current(ctx, "config") if item.item_id in ids]


def det_001(ctx: ValidationContext) -> list[Finding]:
    fc = FindingCollector("DET-001")
    for doc_id, ok in ctx.hash_ok.items():
        if not ok:
            fc.block("ORIGINALS_HASH_MISMATCH", f"原件 SHA-256 与登记值不一致: {doc_id}", target_id=doc_id, source_doc_id=doc_id)
    return fc.items


def det_002(ctx: ValidationContext) -> list[Finding]:
    fc = FindingCollector("DET-002")
    for item in ctx.items:
        if item.source_doc_id and item.source_doc_id not in ctx.sources:
            fc.block("CROSS_SCOPE_REFERENCE", f"条目 {item.item_id} 引用了不属于当前项目/标包的来源 {item.source_doc_id}", target_id=item.item_id, source_doc_id=item.source_doc_id)
        for anchor in iter_anchors(item.body):
            doc_id, page = anchor.get("source_doc_id"), anchor.get("page_or_section")
            if doc_id and doc_id not in ctx.sources:
                fc.block("CROSS_SCOPE_REFERENCE", f"条目 {item.item_id} 引用了未登记来源 {doc_id}", target_id=item.item_id, source_doc_id=str(doc_id), page_or_section=str(page or ""))
    for evidence in ctx.evidences:
        if evidence.source_doc_id not in ctx.sources:
            fc.block("CROSS_SCOPE_REFERENCE", f"证据 {evidence.evidence_id} 引用了未登记来源 {evidence.source_doc_id}", target_id=evidence.evidence_id, source_doc_id=evidence.source_doc_id)
    return fc.items


def det_003(ctx: ValidationContext) -> list[Finding]:
    findings: list[Finding] = []
    for kind, prefix in (("requirement", "REQ"), ("config", "CFG"), ("evidence_link", "LNK"), ("draft", "DRF"), ("review_finding", "REV")):
        ids = [item.item_id for item in _current(ctx, kind) if item.item_id.startswith(prefix + "-")]
        findings += id_sequence_findings(ids, target_id=kind)
    evidence_ids = [ev.evidence_id for ev in ctx.evidences if ev.evidence_id.startswith("EVID-")]
    findings += id_sequence_findings(evidence_ids, target_id="evidence")
    return findings


def det_004(ctx: ValidationContext) -> list[Finding]:
    fc = FindingCollector("DET-004")
    not_ready_states = {"configured_missing_evidence", "supported_pending_bom", "gap", "explicit_non_compliant"}
    for req in _current(ctx, "requirement"):
        req_id = req.item_id
        submission_phase = str(req.body.get("submission_phase", "at_bid_submission"))
        mandatory = bool(req.body.get("mandatory", False))
        required_type = req.body.get("required_evidence_type")
        links = _links_for(ctx, req_id)
        evidence_ids = {eid for link in links for eid in (link.body.get("evidence_ids") or [])}
        if submission_phase == "at_bid_submission" and (mandatory or bool(required_type)) and not evidence_ids:
            fc.block("EVIDENCE_MISSING", f"条款 {req_id} 缺少证据关联", target_id=req_id, details={"req_id": req_id, "mandatory": mandatory})
            continue
        configs: list[dict[str, Any]] = []
        for link in links:
            configs.extend({"config_id": item.item_id, **item.body} for item in _configs_for_link(ctx, link))
            readiness = str(link.body.get("readiness_status", ""))
            if readiness in not_ready_states:
                fc.block("EVIDENCE_LINK_NOT_READY", f"条款 {req_id} 关联就绪状态为 {readiness}", target_id=req_id, details={"link_id": link.item_id, "readiness_status": readiness})
        for evidence_id in sorted(evidence_ids):
            evidence = ctx.evidence(evidence_id)
            if evidence is None:
                fc.block("EVIDENCE_MISSING", f"条款 {req_id} 引用了未登记证据 {evidence_id}", target_id=req_id, details={"evidence_id": evidence_id})
                continue
            fc.extend(evidence_integrity_findings(evidence, configs, ctx.bid_deadline, target_id=req_id))
    return fc.items


def det_005(ctx: ValidationContext) -> list[Finding]:
    findings: list[Finding] = []
    for req in _current(ctx, "requirement"):
        constraints = list(req.body.get("numeric_constraints") or [])
        if not constraints:
            continue
        offered: list[dict[str, Any]] = []
        config_ids: list[str] = []
        for link in _links_for(ctx, req.item_id):
            for cfg in _configs_for_link(ctx, link):
                config_ids.append(cfg.item_id)
                offered.extend({"config_id": cfg.item_id, **m} for m in (cfg.body.get("offered_metrics") or []))
        findings += numeric_findings(constraints, offered, target_id=req.item_id, config_id=",".join(sorted(set(config_ids))) or None)
    return findings


def det_006(ctx: ValidationContext) -> list[Finding]:
    fc = FindingCollector("DET-006")
    configs = {item.item_id: item for item in _current(ctx, "config")}
    for item in configs.values():
        for dep_id in item.body.get("required_dependencies") or []:
            dep = configs.get(str(dep_id))
            if dep is None:
                fc.block("MISSING_BOM_DEPENDENCY", f"{item.item_id} 缺少依赖配置 {dep_id}", target_id=item.item_id, details={"missing_dependency": dep_id})
            elif not bool(dep.body.get("included_in_bom", True)) or int(dep.body.get("quantity", 0)) <= 0:
                fc.block("MISSING_BOM_DEPENDENCY", f"{item.item_id} 依赖 {dep_id} 未实际包含在 BOM 中", target_id=item.item_id, details={"missing_dependency": dep_id})
        trigger = item.body.get("service_start_trigger")
        if trigger:
            for link in _current(ctx, "evidence_link"):
                if item.item_id not in (link.body.get("config_ids") or []):
                    continue
                req = ctx.by_id(str(link.body.get("req_id")))
                expected_trigger = req.body.get("time_start_trigger") if req else None
                if expected_trigger:
                    trigger_findings, _ = service_trigger_findings(str(expected_trigger), str(trigger), config_id=item.item_id, req_id=req.item_id if req else None)
                    fc.extend(trigger_findings)
    return fc.items


def det_007(ctx: ValidationContext) -> list[Finding]:
    configs = [{"config_id": item.item_id, **item.body} for item in _current(ctx, "config")]
    summary = _current(ctx, "bom_summary")
    return bom_findings(configs, summary[0].body.get("grand_total") if summary else None)


def det_008(ctx: ValidationContext) -> list[Finding]:
    findings: list[Finding] = []
    for item in _current(ctx, "draft"):
        register = item.body.get("writing_register") or item.ext.get("writing_register")
        if register is None and item.body.get("draft_kind") == "technical_narrative":
            register = "technical_prose"
        findings += scan_text_by_register(
            str(item.body.get("response_text", "")),
            item.item_id,
            writing_register=str(register) if register else None,
            grounding_status=item.body.get("grounding_status"),
            cited_evidence_ids=item.body.get("cited_evidence_ids"),
        )
    return findings


def det_009(ctx: ValidationContext) -> list[Finding]:
    findings: list[Finding] = []
    for item in _current(ctx, "draft"):
        req_id = str(item.body.get("req_id", ""))
        req = ctx.by_id(req_id)
        allowed: set[str] = set()
        for link in _links_for(ctx, req_id):
            for eid in link.body.get("evidence_ids") or []:
                ev = ctx.evidence(str(eid))
                if ev and str(ev.locator.get("integrity_status", "complete")) == "complete":
                    allowed.add(str(eid))
        findings += wild_citation_findings(
            str(item.body.get("response_text", "")),
            item.body.get("cited_evidence_ids") or [],
            allowed,
            target_id=item.item_id,
            claimed_compliance=str(item.body.get("claimed_compliance", "")),
            submission_phase=str(req.body.get("submission_phase", "at_bid_submission")) if req else "at_bid_submission",
        )
    return findings


def det_010(ctx: ValidationContext) -> list[Finding]:
    fc = FindingCollector("DET-010")
    seen: set[str] = set()
    for item in ctx.items:
        if item.status == "stale_needs_recheck":
            fc.block("STALE_NEEDS_RECHECK", f"条目 {item.item_id} 处于 stale_needs_recheck，未完成复审不得放行", target_id=item.item_id, details={"addendum_doc_id": item.ext.get("addendum_doc_id")})
        if item.ext.get("confirmed_addendum_not_applied"):
            fc.block("CONFIRMED_ADDENDUM_NOT_APPLIED", f"条目 {item.item_id} 未按已确认补遗刷新，阻断放行", target_id=item.item_id, details={"addendum_doc_id": item.ext.get("addendum_doc_id")})
    for item in ctx.items:
        if item.item_id in seen:
            fc.block("DUAL_ACTIVE_CLAUSE_CONFLICT", f"同一逻辑条目存在多个当前版本: {item.item_id}", target_id=item.item_id)
        seen.add(item.item_id)
    return fc.items


def det_011(ctx: ValidationContext) -> list[Finding]:
    drafts = [
        {"draft_id": item.item_id, "section_path": item.body.get("section_path", ""), "page_locator": item.ext.get("page_locator")}
        for item in _current(ctx, "draft")
    ]
    return anchor_drift_findings(drafts, ctx.section_index or {})


def det_012(ctx: ValidationContext) -> list[Finding]:
    fc = FindingCollector("DET-012")
    for item in ctx.items:
        if item.verification_status == "verified_by_human" and item.status != "approved":
            fc.block("UNAUTHORIZED_APPROVAL_TRANSITION", f"{item.item_id} 标 verified_by_human 但未处于 approved", target_id=item.item_id)
        if item.status == "approved" and ctx.approved_item_ids is not None and item.item_id not in ctx.approved_item_ids:
            fc.block("UNAUTHORIZED_APPROVAL_TRANSITION", f"{item.item_id} 未绑定任何有效人工检查点却为 approved", target_id=item.item_id)
    return fc.items


def _directive_as_dict(directive: Any) -> dict[str, Any]:
    if hasattr(directive, "model_dump"):
        return directive.model_dump(mode="json")
    if isinstance(directive, dict):
        return dict(directive)
    return {
        "req_id": getattr(directive, "req_id", ""),
        "expected_revision": getattr(directive, "expected_revision", 1),
        "addendum_source_doc_id": getattr(directive, "addendum_source_doc_id", getattr(directive, "addendum_doc_id", "")),
        "addendum_source_version": getattr(directive, "addendum_source_version", ""),
        "addendum_source_sha256": getattr(directive, "addendum_source_sha256", ""),
        "unit_ids": list(getattr(directive, "unit_ids", []) or []),
        "supersedes_source_doc_id": getattr(directive, "supersedes_source_doc_id", getattr(directive, "old_source_doc_id", "")),
        "supersedes_source_version": getattr(directive, "supersedes_source_version", ""),
        "old_trigger_verbatim": getattr(directive, "old_trigger_verbatim", getattr(directive, "old_trigger", None)),
        "old_trigger_key": getattr(directive, "old_trigger_key", None),
        "confirmation_receipt_id": getattr(directive, "confirmation_receipt_id", ""),
    }


def confirmed_addendum_findings(
    directives: Iterable[Any],
    output: ClauseExtractionOutput | dict[str, Any],
    *,
    units_by_doc: dict[str, list[dict[str, Any]]] | None = None,
) -> list[Finding]:
    """Deterministic Stage 2 confirmed-addendum enforcement (DET-010)."""
    out_dict = output.model_dump(mode="json") if hasattr(output, "model_dump") else dict(output)
    requirements = list(out_dict.get("requirements") or [])
    impacts = list(out_dict.get("addendum_impacts") or [])
    fc = FindingCollector("DET-010")
    for raw_dir in directives:
        d = _directive_as_dict(raw_dir)
        req_id, add_doc = str(d.get("req_id") or ""), str(d.get("addendum_source_doc_id") or "")
        if not req_id or not add_doc:
            continue
        allowed_unit_ids = {str(u) for u in (d.get("unit_ids") or []) if str(u)}
        old_keys: set[str] = set()
        if d.get("old_trigger_key"):
            old_keys.add(str(d["old_trigger_key"]))
        if d.get("old_trigger_verbatim"):
            norm_old = normalize_service_trigger(str(d["old_trigger_verbatim"]))
            if norm_old.canonical_key:
                old_keys.add(norm_old.canonical_key)
        old_key = next(iter(old_keys), None)

        matched_reqs = [r for r in requirements if str(r.get("req_id", "")) == req_id]
        if len(matched_reqs) != 1:
            fc.block("CONFIRMED_ADDENDUM_NOT_APPLIED", f"已确认补遗目标条款 {req_id} 在 Stage 2 输出中必须恰出现 1 次（实际 {len(matched_reqs)} 次）", target_id=req_id, source_doc_id=add_doc, details={"req_id": req_id, "addendum_doc_id": add_doc, "count": len(matched_reqs)})
            continue

        req = matched_reqs[0]
        anchor = req.get("anchor") or {}
        anchor_doc, anchor_page, anchor_quote = str(anchor.get("source_doc_id", "")), str(anchor.get("page_or_section", "")), str(anchor.get("source_quote", ""))
        if anchor_doc != add_doc:
            fc.block("CONFIRMED_ADDENDUM_NOT_APPLIED", f"已确认补遗目标 {req_id} 未锚定到补遗文档 {add_doc}（当前仍指向 {anchor_doc}）", target_id=req_id, source_doc_id=add_doc, details={"expected_doc": add_doc, "actual_doc": anchor_doc})

        doc_units = list((units_by_doc or {}).get(add_doc) or [])
        scoped_units = [u for u in doc_units if str(u.get("unit_id", "")) in allowed_unit_ids or str(u.get("page_or_section", "")) in allowed_unit_ids] if (allowed_unit_ids and doc_units) else doc_units
        if scoped_units and anchor_doc == add_doc:
            unit_pairs = [(str(u.get("page_or_section", "")), str(u.get("raw_text") or u.get("unit_text") or u.get("text") or "")) for u in scoped_units]
            check = verify_quote_against_units(anchor_quote, anchor_page, unit_pairs)
            if not check.passed:
                fc.block("CONFIRMED_ADDENDUM_NOT_APPLIED", f"已确认补遗目标 {req_id} 锚点未在允许切片区间内验真: {check.reason}", target_id=req_id, source_doc_id=add_doc, page_or_section=anchor_page, details={"reason": check.reason, "allowed_unit_ids": sorted(allowed_unit_ids)})

        if any(str(imp.get("addendum_doc_id", "")) == add_doc and req_id in [str(x) for x in (imp.get("target_req_ids") or [])] for imp in impacts):
            fc.block("CONFIRMED_ADDENDUM_NOT_APPLIED", f"已确认补遗 {add_doc} 对 {req_id} 已生效，不得继续输出未确认提案 AddendumImpactProposal", target_id=req_id, source_doc_id=add_doc, details={"addendum_doc_id": add_doc, "req_id": req_id})

        slice_texts = [str(u.get("raw_text") or u.get("unit_text") or u.get("text") or "") for u in scoped_units]
        new_keys = [k for k, _ in extract_addendum_trigger_candidates(slice_texts) if k not in old_keys]
        out_trigger_raw = str(req.get("time_start_trigger") or "")
        out_norm = normalize_service_trigger(out_trigger_raw)
        if len(new_keys) == 1:
            expected_new_key = new_keys[0]
            if not out_norm.is_mapped or out_norm.canonical_key != expected_new_key:
                fc.block(
                    "CONFIRMED_ADDENDUM_NOT_APPLIED",
                    f"已确认补遗 {add_doc} 要求将 {req_id} 起算点更新为规范里程碑 {expected_new_key}，但当前输出为 '{out_trigger_raw}' (key={out_norm.canonical_key}, old_key={old_key})",
                    target_id=req_id, source_doc_id=add_doc,
                    details={"expected_new_key": expected_new_key, "old_key": old_key, "actual_trigger": out_trigger_raw, "actual_key": out_norm.canonical_key},
                )
        elif len(new_keys) > 1:
            fc.block("CONFIRMED_ADDENDUM_NOT_APPLIED", f"已确认补遗 {add_doc} 适用区间出现多个候选起算里程碑 {new_keys}，需人工澄清后放行", target_id=req_id, source_doc_id=add_doc, details={"candidate_new_keys": new_keys, "old_key": old_key})
        elif old_keys and not new_keys and slice_texts and out_trigger_raw and out_norm.canonical_key not in old_keys:
            fc.block("CONFIRMED_ADDENDUM_NOT_APPLIED", f"补遗 {add_doc} 适用区间未变更起算点，但 {req_id} 擅自改动了 time_start_trigger='{out_trigger_raw}'", target_id=req_id, source_doc_id=add_doc, details={"old_key": old_key, "actual_trigger": out_trigger_raw})
    return fc.items
