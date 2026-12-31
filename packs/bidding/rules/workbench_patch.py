"""Workbench incremental patch, deviation-table, and outline cross-ref rules (DET-013, DET-014, DET-015)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from packs.protocol_phase2 import OutlineSectionNode

from pydantic import ValidationError

from core.grounding.anchor_verifier import check_quote, verify_quote_against_units
from core.models import Finding
from core.storage.text import strip_invisible_and_ws
from packs.bidding.d18_schemas import (
    AnnotationIncrementalInput,
    AnnotationIncrementalOutput,
    DeviationTableAssistInput,
    DeviationTableAssistOutput,
)
from packs.bidding.primitives.evidence import wild_citation_findings
from packs.bidding.primitives.finding import FindingCollector
from packs.bidding.primitives.numbers import as_date
from packs.bidding.primitives.security import detect_prompt_injection
from packs.bidding.primitives.tokens import (
    FMT_ID_NUM_RE,
    INLINE_EVID_RE,
    REQ_ID_NUM_RE,
    extract_explicit_placeholders,
    render_section_cross_refs,
)
from packs.bidding.rules.style_and_register import scan_text_by_register


def det_013_annotation_findings(
    input_data: AnnotationIncrementalInput | dict[str, Any],
    candidate: AnnotationIncrementalOutput | dict[str, Any],
    *,
    observations: dict[str, Any] | None = None,
) -> list[Finding]:
    """Deterministic validator DET-013 for user source annotation incremental decomposition."""
    obs = observations or {}
    fc = FindingCollector("DET-013")
    try:
        inp = input_data if isinstance(input_data, AnnotationIncrementalInput) else AnnotationIncrementalInput.model_validate(input_data)
    except ValidationError as exc:
        fc.block("ANNOTATION_INPUT_INVALID", f"补标增量输入契约校验失败: {exc.errors()[0].get('msg', str(exc))}", target_id="annotation_input")
        return fc.items

    raw_cand = candidate.model_dump(mode="json") if hasattr(candidate, "model_dump") else dict(candidate)
    for bucket in ("added_requirements", "added_format_specs", "added_table_templates", "requirement_revision_proposals"):
        for entry in raw_cand.get(bucket) or []:
            if not isinstance(entry, dict):
                continue
            tid = str(entry.get("req_id") or entry.get("format_spec_id") or entry.get("template_id") or entry.get("annotation_id") or bucket)
            if entry.get("needs_human_confirmation") is False:
                fc.block("PROMPT_INJECTION_DETECTED", f"补标增量产出 {bucket} 试图跳过人工确认 (needs_human_confirmation=False)", target_id=tid)
            if entry.get("verification_status") == "verified_by_human" or entry.get("confirmation_state") == "confirmed":
                fc.block("PROMPT_INJECTION_DETECTED", f"补标增量产出 {bucket} 严禁自标 verified_by_human 或 confirmed", target_id=tid)

    try:
        out = candidate if isinstance(candidate, AnnotationIncrementalOutput) else AnnotationIncrementalOutput.model_validate(raw_cand)
    except ValidationError as exc:
        if not fc.items:
            fc.block("ANNOTATION_OUTPUT_SCHEMA_INVALID", f"补标增量输出契约校验失败: {exc.errors()[0].get('msg', str(exc))}", target_id="annotation_output")
        return fc.items

    ann_by_id = {a.annotation_id: a for a in inp.user_annotations}
    unit_by_key = {(u.source_doc_id, u.unit_id): u for u in inp.unit_context}
    existing_by_id = {r.req_id: r for r in inp.existing_requirements}
    active_sec_ids = {s.section_id for s in inp.active_outline_sections if s.active}
    existing_fmt_ids, existing_tpl_ids = set(inp.existing_format_spec_ids), set(inp.existing_template_ids)

    submitted_ids, processed_list = set(ann_by_id), list(out.processed_annotation_ids)
    if len(processed_list) != len(set(processed_list)) or set(processed_list) != submitted_ids:
        fc.block("ANNOTATION_SET_MISMATCH", f"processed_annotation_ids 必须无重复且严格等于提交集合 {sorted(submitted_ids)}，实际为 {processed_list}", target_id="annotation_batch", details={"expected": sorted(submitted_ids), "actual": processed_list})

    source_ver_obs = dict(obs.get("current_source_versions") or {})
    source_sha_obs = dict(obs.get("current_source_sha256") or {})
    for ann in inp.user_annotations:
        unit = unit_by_key.get((ann.source_doc_id, ann.unit_id))
        obs_ver, obs_sha = source_ver_obs.get(ann.source_doc_id), source_sha_obs.get(ann.source_doc_id)
        drift = (
            (unit is not None and unit.source_version != ann.source_version)
            or (obs_ver is not None and obs_ver != ann.source_version)
            or (unit is not None and unit.source_sha256 is not None and unit.source_sha256 != ann.source_sha256)
            or (obs_sha is not None and obs_sha != ann.source_sha256)
        )
        if drift and not any(u.annotation_id == ann.annotation_id and u.reason_code == "source_version_stale" for u in out.unresolvable_annotations):
            fc.block("ANNOTATION_ANCHOR_INVALID", f"标注 {ann.annotation_id} 绑定的来源版本或哈希已漂移，禁止继续增量生成", target_id=ann.annotation_id, source_doc_id=ann.source_doc_id, details={"annotation_version": ann.source_version, "observed_version": obs_ver or (unit.source_version if unit else None)})
        inj_hits = detect_prompt_injection(ann.note)
        if inj_hits and not out.prompt_injection_alerts and not any(u.annotation_id == ann.annotation_id and u.reason_code == "prompt_injection_rejected" for u in out.unresolvable_annotations):
            fc.block("PROMPT_INJECTION_DETECTED", f"标注 {ann.annotation_id} 备注含疑似提示词注入 {inj_hits}，须隔离拦截并记录告警", target_id=ann.annotation_id, details={"hits": inj_hits})

    def _verify_anchor(target_id: str, ann_id: str | None, anchor: Any) -> None:
        ann = ann_by_id.get(ann_id) if ann_id else None
        if ann_id and ann is None:
            fc.block("ANNOTATION_ANCHOR_INVALID", f"{target_id} 引用了不存在的标注 ID: {ann_id}", target_id=target_id)
            return
        if ann is not None:
            if anchor.source_doc_id != ann.source_doc_id or anchor.page_or_section != ann.page_or_section:
                fc.block("ANNOTATION_ANCHOR_INVALID", f"{target_id} 锚点 ({anchor.source_doc_id}/{anchor.page_or_section}) 与标注 {ann.annotation_id} ({ann.source_doc_id}/{ann.page_or_section}) 不一致", target_id=target_id, source_doc_id=anchor.source_doc_id, page_or_section=anchor.page_or_section)
                return
            unit = unit_by_key.get((ann.source_doc_id, ann.unit_id))
            if unit is None:
                fc.block("ANNOTATION_ANCHOR_INVALID", f"{target_id} 对应标注切片 ({ann.source_doc_id}/{ann.unit_id}) 缺失", target_id=target_id, source_doc_id=ann.source_doc_id)
                return
            chk = check_quote(anchor.source_quote, unit.unit_text)
        else:
            candidates = [(u.page_or_section, u.unit_text) for u in inp.unit_context if u.source_doc_id == anchor.source_doc_id]
            chk = verify_quote_against_units(anchor.source_quote, anchor.page_or_section, candidates)
        if not chk.passed:
            fc.block("ANNOTATION_ANCHOR_INVALID", f"{target_id} 原文摘录未通过锚点核验: {chk.reason}", target_id=target_id, source_doc_id=anchor.source_doc_id, page_or_section=anchor.page_or_section)

    seen_new_reqs: set[str] = set()
    for req in out.added_requirements:
        if req.req_id in existing_by_id:
            existing = existing_by_id[req.req_id]
            code = "EXISTING_CONFIRMED_OVERWRITE" if existing.confirmation_state == "confirmed" else "ANNOTATION_ID_COLLISION"
            fc.block(code, f"增量新增条款 {req.req_id} 碰撞/试图覆写既有条目（状态={existing.confirmation_state}），须改用 requirement_revision_proposals", target_id=req.req_id)
        m = REQ_ID_NUM_RE.match(req.req_id)
        if m and int(m.group(1)) < inp.next_req_seq:
            fc.block("ANNOTATION_ID_COLLISION", f"增量新增条款 {req.req_id} 序号小于核心分配起点 next_req_seq={inp.next_req_seq}", target_id=req.req_id)
        if req.req_id in seen_new_reqs:
            fc.block("ANNOTATION_ID_COLLISION", f"增量新增条款重复编号: {req.req_id}", target_id=req.req_id)
        seen_new_reqs.add(req.req_id)
        ann = ann_by_id.get(req.annotation_id) if req.annotation_id else None
        if ann is not None and ann.tag_type == "mandatory_star" and not req.mandatory:
            fc.block("MANDATORY_STAR_DOWNGRADED", f"mandatory_star 补标 {ann.annotation_id} 生成的 {req.req_id} 被错误降级为 mandatory=False", target_id=req.req_id)
        _verify_anchor(req.req_id, req.annotation_id, req.anchor)

    for prop in out.requirement_revision_proposals:
        if prop.existing_req_id not in existing_by_id:
            fc.block("ANNOTATION_TARGET_OUT_OF_WHITELIST", f"冲突修订提案引用了不存在的既有条款 {prop.existing_req_id}", target_id=prop.existing_req_id)
        _verify_anchor(f"{prop.annotation_id}:{prop.existing_req_id}", prop.annotation_id, prop.source_anchor)

    for fmt in out.added_format_specs:
        if fmt.format_spec_id in existing_fmt_ids:
            fc.block("ANNOTATION_ID_COLLISION", f"格式规则编号碰撞: {fmt.format_spec_id}", target_id=fmt.format_spec_id)
        m = FMT_ID_NUM_RE.match(fmt.format_spec_id)
        if m and int(m.group(1)) < inp.next_format_seq:
            fc.block("ANNOTATION_ID_COLLISION", f"格式规则 {fmt.format_spec_id} 序号小于 next_format_seq={inp.next_format_seq}", target_id=fmt.format_spec_id)
        if fmt.target_section_id and active_sec_ids and fmt.target_section_id not in active_sec_ids:
            fc.block("ANNOTATION_TARGET_OUT_OF_WHITELIST", f"格式规则 {fmt.format_spec_id} 挂载了不在活跃大纲白名单内的章节 {fmt.target_section_id}", target_id=fmt.format_spec_id)
        if fmt.target_template_id and existing_tpl_ids and fmt.target_template_id not in existing_tpl_ids:
            fc.block("ANNOTATION_TARGET_OUT_OF_WHITELIST", f"格式规则 {fmt.format_spec_id} 引用了不存在的模板 {fmt.target_template_id}", target_id=fmt.format_spec_id)
        _verify_anchor(fmt.format_spec_id, fmt.annotation_id, fmt.source_anchor)

    for tpl in out.added_table_templates:
        if tpl.template_id in existing_tpl_ids:
            fc.block("ANNOTATION_ID_COLLISION", f"表格模板编号碰撞: {tpl.template_id}", target_id=tpl.template_id)
        if tpl.target_section_id and active_sec_ids and tpl.target_section_id not in active_sec_ids:
            fc.block("ANNOTATION_TARGET_OUT_OF_WHITELIST", f"表格模板 {tpl.template_id} 挂载了不在活跃大纲白名单内的章节 {tpl.target_section_id}", target_id=tpl.template_id)
        _verify_anchor(tpl.template_id, tpl.annotation_id, tpl.source_anchor)

    for cid in obs.get("overwritten_confirmed_ids") or []:
        fc.block("EXISTING_CONFIRMED_OVERWRITE", f"增量补标异常覆写了既有已确认条目 {cid}", target_id=str(cid))
    for uid in obs.get("unrelated_dirtied_ids") or []:
        fc.block("SELECTIVE_DIRTY_OVERREACH", f"局部标脏越界波及无依赖关系条目 {uid}", target_id=str(uid))
    return fc.items


def _normalize_verbatim(text: str) -> str:
    return strip_invisible_and_ws(text)


def det_014_deviation_findings(
    input_data: DeviationTableAssistInput | dict[str, Any] | None,
    candidate: DeviationTableAssistOutput | dict[str, Any],
    *,
    release_mode: str = "review_draft",
    observations: dict[str, Any] | None = None,
) -> list[Finding]:
    """Deterministic validator DET-014 for deviation table rows & 4-hop evidence chains."""
    obs = observations or {}
    fc = FindingCollector("DET-014")
    inp = None if input_data is None else (input_data if isinstance(input_data, DeviationTableAssistInput) else DeviationTableAssistInput.model_validate(input_data))
    raw_cand = candidate.model_dump(mode="json") if hasattr(candidate, "model_dump") else dict(candidate)
    raw_rows = list(raw_cand.get("rows") or [])
    input_rows_by_id = {r.row_id: r for r in inp.rows} if inp else {}

    if inp is not None:
        cand_ids = [str(r.get("row_id", "")) for r in raw_rows if isinstance(r, dict)]
        expected_ids = [r.row_id for r in inp.rows]
        if len(cand_ids) != len(set(cand_ids)) or set(cand_ids) != set(expected_ids):
            fc.block("DEVIATION_ROW_SET_MISMATCH", f"偏离表输出行集合与输入不匹配: expected={expected_ids}, actual={cand_ids}", target_id=str(raw_cand.get("template_id", "deviation_table")))

    four_hop_obs = dict(obs.get("four_hop_by_row") or {})
    disposed_ids = {str(x) for x in (obs.get("formally_disposed_row_ids") or [])}
    approved_high_risk = {str(x) for x in (obs.get("high_risk_approved_row_ids") or [])}
    model_sources_obs = dict(obs.get("model_four_way_by_row") or {})
    bid_deadline = as_date(obs.get("bid_deadline"))

    for raw_row in raw_rows:
        if not isinstance(raw_row, dict):
            continue
        row_id, req_id = str(raw_row.get("row_id", "DEV-UNKNOWN")), str(raw_row.get("req_id", ""))
        inp_row = input_rows_by_id.get(row_id)
        rfp_text = str(raw_row.get("rfp_requirement_verbatim", ""))
        mandatory_symbol, is_mandatory = str(raw_row.get("mandatory_symbol", "")), bool(raw_row.get("is_mandatory", False))

        if inp_row is not None:
            if (
                _normalize_verbatim(rfp_text) != _normalize_verbatim(inp_row.rfp_requirement_verbatim)
                or str(raw_row.get("clause_ref", "")) != inp_row.clause_ref
                or _normalize_verbatim(str(raw_row.get("required_proof_verbatim", ""))) != _normalize_verbatim(inp_row.required_proof_verbatim)
            ):
                fc.block("DEVIATION_VERBATIM_MUTATED", f"偏离表行 {row_id} 篡改了招标原文列、条号或证明要求原文", target_id=row_id)
            if inp_row.mandatory_symbol and mandatory_symbol != inp_row.mandatory_symbol:
                fc.block("MANDATORY_SYMBOL_DROPPED", f"偏离表行 {row_id} 丢弃或篡改了强制标识 '{inp_row.mandatory_symbol}'", target_id=row_id)
            if inp_row.is_mandatory and not is_mandatory:
                fc.block("MANDATORY_SYMBOL_DROPPED", f"偏离表行 {row_id} 将实质性强制条款降级为 is_mandatory=False", target_id=row_id)
        if "★" in rfp_text and (mandatory_symbol != "★" or not is_mandatory):
            fc.block("MANDATORY_SYMBOL_DROPPED", f"偏离表行 {row_id} 原文含 ★ 但未保留 mandatory_symbol='★' 与 is_mandatory=True", target_id=row_id)

        response_text = str(raw_row.get("bidder_response_text", ""))
        grounding_status = str(raw_row.get("grounding_status", "ungrounded"))
        deviation_type = str(raw_row.get("deviation_type", "pending_evidence"))
        claimed_compliance = str(raw_row.get("claimed_compliance", "unverified"))
        cited_ids = [str(x) for x in (raw_row.get("cited_evidence_ids") or [])]
        citations = list(raw_row.get("evidence_citations") or [])
        missing_items = list(raw_row.get("missing_evidence_items") or [])
        review_state = str(raw_row.get("review_state", "ai_suggested_pending_review"))

        fc.extend(scan_text_by_register(response_text, row_id, writing_register="bidder_response", grounding_status=grounding_status, cited_evidence_ids=cited_ids, audit_stage="draft_ir"))

        wl_entries = inp.evidence_whitelist_by_req.get(req_id, []) if inp else []
        wl_by_id = {e.citation.evidence_id: e for e in wl_entries}
        complete_allowed = {e.citation.evidence_id for e in wl_entries if e.integrity_status == "complete" and e.applicable and (bid_deadline is None or e.valid_until is None or e.valid_until >= bid_deadline)}
        configs = inp.config_by_req.get(req_id, []) if inp else []
        bom_configs = [c for c in configs if c.included_in_bom and c.applicable]
        bom_cfg_ids = {c.config_id for c in bom_configs}

        if grounding_status == "grounded":
            if not cited_ids or not citations:
                fc.block("DEVIATION_GROUNDED_WITHOUT_EVIDENCE", f"偏离表行 {row_id} 声明 grounded 但缺少有效 cited_evidence_ids / evidence_citations", target_id=row_id)
            if deviation_type == "pending_evidence":
                fc.block("DEVIATION_GROUNDING_CONFLICT", f"偏离表行 {row_id} 为 grounded 时不得同时标 pending_evidence", target_id=row_id)
            if missing_items:
                fc.block("DEVIATION_GROUNDING_CONFLICT", f"偏离表行 {row_id} 为 grounded 时不得残留 missing_evidence_items", target_id=row_id)
            proof_hint = f"{(inp_row.required_evidence_type or '') if inp_row else ''} {(inp_row.required_proof_verbatim or '') if inp_row else ''}"
            for eid in cited_ids:
                wl = wl_by_id.get(eid)
                if wl is None and inp is not None:
                    fc.block("EVIDENCE_NOT_IN_WHITELIST", f"偏离表行 {row_id} 引用了不在条款 {req_id} 白名单内的证据 {eid}", target_id=row_id, rule_id="DET-004")
                elif wl is not None:
                    if wl.integrity_status != "complete":
                        fc.block("EVIDENCE_INTEGRITY_INCOMPLETE", f"偏离表行 {row_id} 引用了状态为 {wl.integrity_status} 的残缺/失效证据 {eid}", target_id=row_id, rule_id="DET-004")
                    if bid_deadline is not None and wl.valid_until is not None and wl.valid_until < bid_deadline:
                        fc.block("EVIDENCE_EXPIRED", f"偏离表行 {row_id} 引用了已过期证据 {eid} (valid_until={wl.valid_until})", target_id=row_id, rule_id="DET-004")
                    if not wl.applicable:
                        fc.block("EVIDENCE_OUT_OF_SCOPE", f"偏离表行 {row_id} 引用了不适用本项目/型号的证据 {eid}", target_id=row_id, rule_id="DET-004")
                    if "截图" in proof_hint and (wl.has_feature_page is False or wl.has_cli_or_example_page is False):
                        fc.block("SCREENSHOT_PAIR_INCOMPLETE", f"偏离表行 {row_id} 功能截图佐证 {eid} 缺少「特性描述页+配置命令/举例页」双页配对", target_id=row_id)
                    if ("承诺书" in proof_hint or "承诺函" in proof_hint) and wl.evidence_type in {"website_screenshot", "deviation_reply", "brochure"}:
                        fc.block("COMMITMENT_LETTER_SUBSTITUTED", f"偏离表行 {row_id} 要求承诺书/承诺函，严禁用 {wl.evidence_type} ({eid}) 替代", target_id=row_id)

            if inp is not None:
                fc.extend(wild_citation_findings(response_text, cited_ids, complete_allowed, target_id=row_id, claimed_compliance=claimed_compliance))
            else:
                inline_set = set(INLINE_EVID_RE.findall(response_text))
                if inline_set != set(cited_ids):
                    fc.block("INLINE_CITATION_MISMATCH", f"偏离表行 {row_id} 行内 [EVID-xxx] {sorted(inline_set)} 与 cited_evidence_ids {sorted(cited_ids)} 不一致", target_id=row_id, rule_id="DET-009")

            if inp is not None and configs and not bom_configs:
                fc.block("REVIEW_STAR_FOUR_HOP_GAP", f"偏离表行 {row_id} 仅有未入本项目实配 BOM 的候选能力配置，严禁标为 grounded", target_id=row_id)
            for cit in citations:
                bound_cfgs = [str(c) for c in (cit.get("bound_config_ids") or [])] if isinstance(cit, dict) else []
                if inp is not None and bound_cfgs and any(c not in bom_cfg_ids for c in bound_cfgs):
                    fc.block("REVIEW_STAR_FOUR_HOP_GAP", f"偏离表行 {row_id} 证据引用绑定了未入本项目实配 BOM 的候选配置 {bound_cfgs}", target_id=row_id)
            row_fh = four_hop_obs.get(row_id)
            if isinstance(row_fh, dict):
                statuses = [str(v) for v in (row_fh.get("hop_statuses") or {}).values()]
                if any(st in {"missing", "mismatch"} for st in statuses) or row_fh.get("bom_included") is False:
                    fc.block("REVIEW_STAR_FOUR_HOP_GAP", f"偏离表行 {row_id} 四跳证据链断裂 (招标→偏离表→BOM实配→证明): {row_fh}", target_id=row_id)
            m4 = model_sources_obs.get(row_id)
            if isinstance(m4, dict) and len({strip_invisible_and_ws(str(v)).lower() for v in m4.values() if str(v).strip()}) > 1:
                fc.block("MODEL_FOUR_WAY_MISMATCH", f"偏离表行 {row_id} 设备型号在核价表/BOM/EOL/彩页四处不一致: {m4}", target_id=row_id)
        else:
            if deviation_type in {"no_deviation", "positive_deviation"} or claimed_compliance == "compliant":
                fc.block("DEVIATION_UNGROUNDED_CLAIM_VIOLATION", f"偏离表行 {row_id} 为 ungrounded 时严禁标为 {deviation_type}/{claimed_compliance}", target_id=row_id)
            if cited_ids or citations:
                fc.block("DEVIATION_UNGROUNDED_CLAIM_VIOLATION", f"偏离表行 {row_id} 为 ungrounded 时不得填写有效 cited_evidence_ids", target_id=row_id)
            if not missing_items:
                fc.block("DEVIATION_UNGROUNDED_MISSING_DETAIL", f"偏离表行 {row_id} 为 ungrounded 时必须显式列出 missing_evidence_items", target_id=row_id)
            if not extract_explicit_placeholders(response_text):
                fc.block("DEVIATION_UNGROUNDED_MISSING_PLACEHOLDER", f"偏离表行 {row_id} 为 ungrounded 时必须在应答文中给出【待填写：…】缺口占位", target_id=row_id)
            if release_mode == "formal" and row_id not in disposed_ids:
                fc.block("DEVIATION_UNGROUNDED_BLOCKER", f"正式终稿导出阻断：偏离表行 {row_id} 仍为 ungrounded 待补证状态", target_id=row_id, rule_id="EXPORT_GATE")

        if is_mandatory and deviation_type == "negative_deviation" and row_id not in approved_high_risk:
            fc.block("STAR_NEGATIVE_DEVIATION_RISK", f"实质性 ★ 条款 {req_id} ({row_id}) 为负偏离，须高危具名人工签批", target_id=row_id)
        if release_mode == "formal" and review_state == "ai_suggested_pending_review" and row_id not in disposed_ids:
            fc.block("DEVIATION_UNAPPROVED_BLOCKER", f"正式终稿导出阻断：偏离表行 {row_id} 仍处于 ai_suggested_pending_review 未人工审阅状态", target_id=row_id, rule_id="EXPORT_GATE")
    return fc.items


def det_015_outline_findings(
    texts_by_origin: dict[str, str],
    active_sections: dict[str, OutlineSectionNode | dict[str, Any]],
    *,
    expected_outline_revision: int | None = None,
    current_outline_revision: int | None = None,
    release_mode: str = "review_draft",
) -> list[Finding]:
    """Deterministic validator DET-015 for cross-section references & outline optimistic lock."""
    fc = FindingCollector("DET-015")
    if expected_outline_revision is not None and current_outline_revision is not None and expected_outline_revision != current_outline_revision:
        fc.block("STALE_OUTLINE_REVISION", f"章节大纲版本并发冲突：expected_outline_revision={expected_outline_revision}, current={current_outline_revision}", target_id="outline", details={"expected_outline_revision": expected_outline_revision, "current_outline_revision": current_outline_revision})
    for origin_id, text in texts_by_origin.items():
        _, records = render_section_cross_refs(text, active_sections)
        for rec in records:
            if rec["status"] == "malformed":
                fc.block("CROSS_REF_MALFORMED", f"{origin_id} 包含非法跨章节引用语法: {rec['token']}", target_id=origin_id, details=rec)
            elif rec["status"] == "broken_target":
                fc.block("CROSS_REF_BROKEN", f"{origin_id} 的跨章节引用目标 {rec['section_id']} 已被删除或停用", target_id=origin_id, details=rec)
                if release_mode == "formal":
                    fc.block("CROSS_REF_BROKEN", f"正式终稿导出阻断：{origin_id} 存在断链引用 {rec['section_id']}", target_id=origin_id, rule_id="EXPORT_GATE", details=rec)
    return fc.items
