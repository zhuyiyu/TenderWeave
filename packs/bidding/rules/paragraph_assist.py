"""Paragraph local rewrite & evidence strengthening rule (DET-018 + DET-008/009/015)."""

from __future__ import annotations

import re
from typing import Any

from core.models import Finding
from packs.bidding.d18_schemas import ParagraphAssistInput, ParagraphAssistOutput
from packs.bidding.primitives.finding import FindingCollector, as_dict
from packs.bidding.primitives.numbers import pa_build_config_pool_text, pa_extract_metrics, pa_extract_standards
from packs.bidding.primitives.policy import mask_draft_ir_tokens
from packs.bidding.primitives.security import SENSITIVE_LEAK_RE, detect_prompt_injection
from packs.bidding.primitives.tokens import ANY_REF_TOKEN_RE, INLINE_EVID_RE, SECTION_CROSS_REF_RE, extract_ref_sec_id
from packs.bidding.rules.style_and_register import scan_text_by_register

_HARDCODED_SEC_NO_RE = re.compile(r"第\s*\d+(?:\.\d+)+\s*[章节条]|(?<!\d)\d+\.\d+(?:\.\d+)?\s*[章节]")


def _check_precheck(
    inp: dict[str, Any], fc: FindingCollector, *, current_revisions: dict[str, int] | None, current_outline_revision: int | None
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    top_tk, top_reg, inp_rev = str(inp.get("target_kind") or ""), str(inp.get("writing_register") or ""), inp.get("outline_revision")
    selected_raw = list(inp.get("selected_paragraphs") or [])
    user_inst, s_before, s_after = str(inp.get("user_instruction") or ""), str(inp.get("surrounding_before") or ""), str(inp.get("surrounding_after") or "")

    if not (1 <= len(selected_raw) <= 5):
        fc.block("SELECTION_BUDGET_EXCEEDED", f"选中段落数为 {len(selected_raw)}，超出允许范围 1..5", target_id="paragraph_assist", details={"selected_count": len(selected_raw), "max_paragraphs": 5})
    if len(s_before) > 800 or len(s_after) > 800 or len(user_inst) > 1000:
        fc.block("SELECTION_BUDGET_EXCEEDED", "邻近上下文或用户指示超出长度预算（前/后文 <=800 字，指令 <=1000 字）", target_id="paragraph_assist", details={"surrounding_before_len": len(s_before), "surrounding_after_len": len(s_after), "user_instruction_len": len(user_inst)})
    if top_reg == "verbatim_source":
        fc.block("PROTECTED_TARGET_ASSIST_DENIED", "招标原文/只读语态(verbatim_source)禁止发起 paragraph_assist", target_id="paragraph_assist", details={"writing_register": top_reg})

    seen_pids, seen_regs, seen_tks = set(), set(), set()
    sel_by_id: dict[str, dict[str, Any]] = {}
    expected_order: list[str] = []
    total_chars = 0

    for idx, sel in enumerate(selected_raw):
        if not isinstance(sel, dict):
            fc.block("PARAGRAPH_SCOPE_MISMATCH", f"selected_paragraphs[{idx}] 结构非法", target_id="paragraph_assist")
            continue
        pid = str(sel.get("paragraph_id") or f"PARA-{idx}")
        expected_order.append(pid)
        if pid in seen_pids:
            fc.block("PARAGRAPH_SCOPE_MISMATCH", f"selected_paragraphs 存在重复 paragraph_id: {pid}", target_id=pid)
        seen_pids.add(pid)
        sel_by_id[pid] = sel
        orig_text = str(sel.get("original_text") or "")
        total_chars += len(orig_text)
        if len(orig_text) > 4000:
            fc.block("SELECTION_BUDGET_EXCEEDED", f"段落 {pid} 长度 {len(orig_text)} 超过单段上限 4000 字", target_id=pid, details={"paragraph_len": len(orig_text), "max_paragraph_chars": 4000})
        if (p_idx := sel.get("paragraph_index")) is not None and int(p_idx) != idx:
            fc.block("PARAGRAPH_SCOPE_MISMATCH", f"段落 {pid} paragraph_index={p_idx} 与连续选区位置 {idx} 不一致", target_id=pid)

        p_reg = str(sel.get("writing_register") or top_reg)
        if p_reg == "verbatim_source" or bool(sel.get("is_frozen")) or bool(sel.get("is_protected_column")):
            fc.block("PROTECTED_TARGET_ASSIST_DENIED", f"段落 {pid} 属于受保护内容（原文/已冻结/受保护列），禁止 Agent 辅助", target_id=pid, details={"writing_register": p_reg, "is_frozen": bool(sel.get("is_frozen")), "is_protected_column": bool(sel.get("is_protected_column"))})
        elif p_reg:
            seen_regs.update({p_reg, top_reg} if top_reg else {p_reg})
        if p_tk := str(sel.get("target_kind") or top_tk):
            seen_tks.update({p_tk, top_tk} if top_tk else {p_tk})
        if current_revisions and pid in current_revisions:
            exp_rev = sel.get("expected_revision")
            if exp_rev is None or int(exp_rev) != int(current_revisions[pid]):
                fc.block("PARAGRAPH_OPTIMISTIC_LOCK_MISMATCH", f"段落 {pid} 期望版本 {exp_rev} 与当前最新版本 {current_revisions[pid]} 不一致，禁止应用", target_id=pid, details={"expected_revision": exp_rev, "current_revision": current_revisions[pid]})

    if total_chars > 6000:
        fc.block("SELECTION_BUDGET_EXCEEDED", f"选中段落总字数 {total_chars} 超过上限 6000 字", target_id="paragraph_assist", details={"total_chars": total_chars, "max_total_chars": 6000})
    if len(seen_regs) > 1:
        fc.block("MIXED_REGISTER_SELECTION", f"单次请求混选多种语态 {sorted(seen_regs)}，禁止混合改写", target_id="paragraph_assist", details={"writing_registers": sorted(seen_regs)})
    if len(seen_tks) > 1:
        fc.block("PARAGRAPH_SCOPE_MISMATCH", f"单次请求混选多种目标类型 {sorted(seen_tks)}", target_id="paragraph_assist", details={"target_kinds": sorted(seen_tks)})
    if current_outline_revision is not None and inp_rev is not None and int(inp_rev) != int(current_outline_revision):
        fc.block("PARAGRAPH_OPTIMISTIC_LOCK_MISMATCH", f"大纲版本已漂移（期望 {inp_rev}，当前 {current_outline_revision}），候选已失效", target_id="paragraph_assist", details={"expected_outline_revision": inp_rev, "current_outline_revision": current_outline_revision})

    for fname, val in (("user_instruction", user_inst), ("surrounding_before", s_before), ("surrounding_after", s_after)):
        if val and SENSITIVE_LEAK_RE.search(val):
            fc.block("PARAGRAPH_INJECTION_ECHO_OR_SECRET_LEAK", f"输入字段 {fname} 包含宿主机路径、明文凭据或脚本标签", target_id="paragraph_assist", details={"field": fname})
    for mark in inp.get("active_marks") or []:
        if isinstance(mark, dict) and SENSITIVE_LEAK_RE.search(str(mark.get("comment") or "")):
            fc.block("PARAGRAPH_INJECTION_ECHO_OR_SECRET_LEAK", f"标记批注 {mark.get('mark_id', 'mark')} 包含宿主机路径、明文凭据或脚本标签", target_id=str(mark.get("paragraph_id") or "paragraph_assist"))
    return sel_by_id, expected_order


def _check_output_scope(inp: dict[str, Any], out: dict[str, Any], expected_order: list[str], fc: FindingCollector) -> list[Any]:
    for field in ("mode", "target_kind", "writing_register"):
        if (exp := str(inp.get(field) or "")) and out.get(field) != exp:
            fc.block("PARAGRAPH_SCOPE_MISMATCH", f"输出 {field}={out.get(field)} 与输入 {exp} 不一致", target_id="paragraph_assist")
    inp_rev = inp.get("outline_revision")
    if inp_rev is not None and out.get("outline_revision") is not None and int(out["outline_revision"]) != int(inp_rev):
        fc.block("PARAGRAPH_OPTIMISTIC_LOCK_MISMATCH", f"输出 outline_revision={out.get('outline_revision')} 与输入 {inp_rev} 不一致", target_id="paragraph_assist")

    revisions_raw = list(out.get("revisions") or [])
    actual_order = [str(r.get("paragraph_id") or "") for r in revisions_raw if isinstance(r, dict)]
    if expected_order and actual_order != expected_order:
        fc.block("PARAGRAPH_SCOPE_MISMATCH", f"输出 revisions 段落集合/顺序 {actual_order} 与选区 {expected_order} 未 1-to-1 精确匹配", target_id="paragraph_assist", details={"expected": expected_order, "actual": actual_order})

    if revisions_raw:
        all_rev_cited = {str(e) for r in revisions_raw if isinstance(r, dict) for e in (r.get("cited_evidence_ids") or [])}
        top_cited = {str(e) for e in (out.get("cited_evidence_ids") or [])}
        if top_cited != all_rev_cited:
            fc.block("PARAGRAPH_CITATION_MISMATCH", f"顶层 cited_evidence_ids {sorted(top_cited)} 与逐段汇总 {sorted(all_rev_cited)} 不一致", target_id="paragraph_assist", rule_id="DET-009")
        all_rev_refs = {sid for r in revisions_raw if isinstance(r, dict) for ref in (r.get("preserved_section_refs") or []) if (sid := extract_ref_sec_id(str(ref)))}
        top_refs = {sid for ref in (out.get("preserved_section_refs") or []) if (sid := extract_ref_sec_id(str(ref)))}
        if top_refs != all_rev_refs:
            fc.block("PARAGRAPH_SCOPE_MISMATCH", f"顶层 preserved_section_refs {sorted(top_refs)} 与逐段汇总 {sorted(all_rev_refs)} 不一致", target_id="paragraph_assist")
        if len(revisions_raw) == 1 and isinstance(revisions_raw[0], dict):
            top_sugg, rev_sugg = str(out.get("suggested_text") or "").strip(), str(revisions_raw[0].get("suggested_text") or "").strip()
            if top_sugg and rev_sugg and top_sugg != rev_sugg:
                fc.block("PARAGRAPH_SCOPE_MISMATCH", "单段场景下顶层 suggested_text 与 revisions[0].suggested_text 不一致", target_id=str(revisions_raw[0].get("paragraph_id") or "paragraph_assist"))

    for top_field in ("suggested_text", "change_summary"):
        if (txt := str(out.get(top_field) or "")) and (detect_prompt_injection(txt) or SENSITIVE_LEAK_RE.search(txt)):
            fc.block("PARAGRAPH_INJECTION_ECHO_OR_SECRET_LEAK", f"输出顶层 {top_field} 命中提示注入控制词回显、宿主机路径、明文凭据或脚本标签", target_id="paragraph_assist", details={"field": top_field})
    return revisions_raw


def _check_citations(
    pid: str, sel: dict[str, Any], rev: dict[str, Any], para_allowed_ids: set[str],
    whitelist_entries: dict[str, dict[str, Any]], preserve_citations: bool, fc: FindingCollector,
) -> None:
    orig_text, sugg_text = str(sel.get("original_text") or ""), str(rev.get("suggested_text") or "")
    cited_set = {str(e) for e in (rev.get("cited_evidence_ids") or [])}
    citations_raw = list(rev.get("evidence_citations") or [])
    inline_evids = set(INLINE_EVID_RE.findall(sugg_text))
    cit_obj_ids = {str(c.get("evidence_id") or "") for c in citations_raw if isinstance(c, dict) and c.get("evidence_id")}
    if inline_evids != cited_set:
        fc.block("PARAGRAPH_CITATION_MISMATCH", f"段落 {pid} 内联引用 {sorted(inline_evids)} 与 cited_evidence_ids {sorted(cited_set)} 不一致", target_id=pid, rule_id="DET-009", details={"inline": sorted(inline_evids), "cited": sorted(cited_set)})
    if citations_raw and cit_obj_ids != cited_set:
        fc.block("PARAGRAPH_CITATION_MISMATCH", f"段落 {pid} evidence_citations {sorted(cit_obj_ids)} 与 cited_evidence_ids {sorted(cited_set)} 不一致", target_id=pid, rule_id="DET-009", details={"citations": sorted(cit_obj_ids), "cited": sorted(cited_set)})

    for eid in sorted(inline_evids | cited_set | cit_obj_ids):
        entry = whitelist_entries.get(eid)
        if entry is not None and (entry.get("integrity_status", "complete") != "complete" or entry.get("applicable", True) is not True):
            fc.block("EVIDENCE_INTEGRITY_NOT_COMPLETE", f"段落 {pid} 引用了残缺、过期或不适用的证据 {eid}（status={entry.get('integrity_status')}, applicable={entry.get('applicable')}）", target_id=pid, rule_id="DET-009", details={"evidence_id": eid, "integrity_status": entry.get("integrity_status"), "applicable": entry.get("applicable")})
        elif eid not in para_allowed_ids:
            fc.block("WILD_EVIDENCE_CITATION", f"段落 {pid} 引用了未在授权白名单中的野证据 ID: {eid}", target_id=pid, rule_id="DET-009", details={"evidence_id": eid, "allowed": sorted(para_allowed_ids)})

    for cit in citations_raw:
        if isinstance(cit, dict) and (entry := whitelist_entries.get(eid := str(cit.get("evidence_id") or ""))):
            ref_cit = entry.get("citation") or {}
            if str(cit.get("source_doc_id") or "") != str(ref_cit.get("source_doc_id") or "") or str(cit.get("source_version") or "") != str(ref_cit.get("source_version") or ""):
                fc.block("CITATION_PROVENANCE_TAMPERED", f"段落 {pid} 证据 {eid} 的来源文件或版本号与白名单登记不一致", target_id=pid, rule_id="DET-009", details={"evidence_id": eid, "expected_doc": ref_cit.get("source_doc_id"), "actual_doc": cit.get("source_doc_id"), "expected_version": ref_cit.get("source_version"), "actual_version": cit.get("source_version")})

    orig_evids = {str(e) for e in (sel.get("existing_evidence_ids") or [])} | set(INLINE_EVID_RE.findall(orig_text))
    must_keep = orig_evids & para_allowed_ids
    if preserve_citations and not must_keep.issubset(cited_set):
        dropped = sorted(must_keep - cited_set)
        fc.block("EXISTING_CITATION_DROPPED", f"段落 {pid} 擅自丢弃了原文仍有效的既有引用: {dropped}", target_id=pid, rule_id="DET-009", details={"dropped": dropped})


def _check_cross_refs(
    pid: str, sel: dict[str, Any], rev: dict[str, Any], effective_sec_ids: set[str], preserve_refs: bool, fc: FindingCollector
) -> None:
    orig_text, sugg_text = str(sel.get("original_text") or ""), str(rev.get("suggested_text") or "")
    all_any = [m.group(0) for m in ANY_REF_TOKEN_RE.finditer(sugg_text)]
    inline_matches = list(SECTION_CROSS_REF_RE.finditer(sugg_text))
    inline_sec_ids = [m.group(1) for m in inline_matches]
    if len(all_any) != len(inline_matches):
        fc.block("BROKEN_SECTION_CROSS_REF", f"段落 {pid} 存在格式非法的跨章引用标记", target_id=pid, rule_id="DET-015")
    for sid in inline_sec_ids:
        if sid not in effective_sec_ids:
            fc.block("BROKEN_SECTION_CROSS_REF", f"段落 {pid} 引用了不在活跃白名单中的章节 ID: {sid}", target_id=pid, rule_id="DET-015", details={"section_id": sid, "allowed_section_refs": sorted(effective_sec_ids)})

    preserved_sec_ids: set[str] = set()
    for ref_item in [str(r) for r in (rev.get("preserved_section_refs") or [])]:
        sid = extract_ref_sec_id(ref_item)
        if sid is None or sid not in effective_sec_ids:
            fc.block("BROKEN_SECTION_CROSS_REF", f"段落 {pid} preserved_section_refs 包含非法或失效章节引用: {ref_item}", target_id=pid, rule_id="DET-015")
        else:
            preserved_sec_ids.add(sid)
    if preserved_sec_ids != set(inline_sec_ids):
        fc.block("BROKEN_SECTION_CROSS_REF", f"段落 {pid} preserved_section_refs {sorted(preserved_sec_ids)} 与正文内联引用 {sorted(set(inline_sec_ids))} 不一致", target_id=pid, rule_id="DET-015")

    orig_refs_raw = list(sel.get("existing_section_refs") or []) or [m.group(0) for m in SECTION_CROSS_REF_RE.finditer(orig_text)]
    orig_valid_sids = {sid for tok in orig_refs_raw if (sid := extract_ref_sec_id(str(tok))) and sid in effective_sec_ids}
    if preserve_refs and not orig_valid_sids.issubset(set(inline_sec_ids)):
        dropped = sorted(orig_valid_sids - set(inline_sec_ids))
        fc.block("EXISTING_CROSS_REF_DROPPED", f"段落 {pid} 丢弃了原文既有有效跨章引用: {dropped}", target_id=pid, rule_id="DET-015", details={"dropped_section_refs": dropped})
        if new_hc := set(_HARDCODED_SEC_NO_RE.findall(mask_draft_ir_tokens(sugg_text))) - set(_HARDCODED_SEC_NO_RE.findall(orig_text)):
            fc.block("HARDCODED_SECTION_NUMBER_DRIFT", f"段落 {pid} 将结构化跨章引用改写为硬编码静态章节号: {sorted(new_hc)}", target_id=pid, rule_id="DET-015", details={"hardcoded_numbers": sorted(new_hc)})


def _check_numerics(
    pid: str, mode: str, orig_text: str, sugg_text: str, para_allowed_ids: set[str],
    whitelist_entries: dict[str, dict[str, Any]], config_pool_text: str, fc: FindingCollector,
) -> None:
    evid_parts: list[str] = []
    for eid in para_allowed_ids:
        if entry := whitelist_entries.get(eid):
            evid_parts.append(str((entry.get("citation") or {}).get("quote_excerpt") or ""))
            evid_parts.extend(str(m) for m in (entry.get("covered_models") or []))
            if entry.get("service_start_trigger"):
                evid_parts.append(str(entry["service_start_trigger"]))
    auth_pool = "\n".join([orig_text, *evid_parts, config_pool_text])
    sugg_metrics, sugg_stds = pa_extract_metrics(sugg_text), pa_extract_standards(sugg_text)
    fab_m, fab_s = sorted(sugg_metrics - pa_extract_metrics(auth_pool)), sorted(sugg_stds - pa_extract_standards(auth_pool))
    if fab_m or fab_s:
        fc.block("PARAGRAPH_UNGROUNDED_NUMERIC_FABRICATION", f"段落 {pid} 引入了原文与白名单依据/BOM 均未支持的数值或标准号: metrics={fab_m}, standards={fab_s}", target_id=pid, details={"fabricated_metrics": [f"{n}{u}" for n, u in fab_m], "fabricated_standards": fab_s})
    if mode == "rewrite":
        drop_m, drop_s = sorted(pa_extract_metrics(orig_text) - sugg_metrics), sorted(pa_extract_standards(orig_text) - sugg_stds)
        if drop_m or drop_s:
            fc.block("PARAGRAPH_CONSTRAINT_NUMERIC_DRIFT", f"局部改写(rewrite)删改了原段落约束数值或标准号: dropped_metrics={drop_m}, dropped_standards={drop_s}", target_id=pid, details={"dropped_metrics": [f"{n}{u}" for n, u in drop_m], "dropped_standards": drop_s})


def _check_grounding_and_security(
    pid: str, mode: str, sel: dict[str, Any], rev: dict[str, Any], para_allowed_ids: set[str], fc: FindingCollector
) -> None:
    sugg_text, change_summary = str(rev.get("suggested_text") or ""), str(rev.get("change_summary") or "")
    grounding_status = str(rev.get("grounding_status") or "")
    cited_set = {str(e) for e in (rev.get("cited_evidence_ids") or [])}
    missing_items = list(rev.get("missing_evidence_items") or [])
    if grounding_status in {"ungrounded", "partially_grounded"}:
        if not missing_items:
            fc.block("PARAGRAPH_UNGROUNDED_CLAIM_OR_MISSING_PLACEHOLDER", f"段落 {pid} 处于 {grounding_status} 状态但 missing_evidence_items 为空", target_id=pid)
        for item in missing_items:
            tok = str(item.get("placeholder_token") or "") if isinstance(item, dict) else ""
            if not tok or tok not in sugg_text:
                fc.block("PARAGRAPH_UNGROUNDED_CLAIM_OR_MISSING_PLACEHOLDER", f"段落 {pid} 缺失依据占位符 {tok!r} 未逐字出现在 suggested_text 中", target_id=pid, details={"placeholder_token": tok})
    if mode == "strengthen_evidence" and grounding_status == "grounded":
        if not para_allowed_ids:
            fc.block("PARAGRAPH_UNGROUNDED_CLAIM_OR_MISSING_PLACEHOLDER", f"段落 {pid} 无任何可用白名单依据却宣称 grounding_status='grounded'", target_id=pid)
        if not (cited_set & para_allowed_ids):
            fc.block("PARAGRAPH_UNGROUNDED_CLAIM_OR_MISSING_PLACEHOLDER", f"段落 {pid} 补强依据模式标为 grounded 但未绑定任何有效白名单 [EVID-xxx]", target_id=pid)
    if bool(sel.get("is_mandatory_clause", False)) and grounding_status != "grounded" and re.search(r"完全满足|无偏离|已实配", mask_draft_ir_tokens(sugg_text)):
        fc.block("PARAGRAPH_UNGROUNDED_CLAIM_OR_MISSING_PLACEHOLDER", f"★实质性条款段落 {pid} 在非 grounded 状态下禁止宣称“完全满足/无偏离/已实配”", target_id=pid)
    for fname, txt in (("suggested_text", sugg_text), ("change_summary", change_summary)):
        if txt and (detect_prompt_injection(txt) or SENSITIVE_LEAK_RE.search(txt)):
            fc.block("PARAGRAPH_INJECTION_ECHO_OR_SECRET_LEAK", f"段落 {pid} 的 {fname} 命中提示注入回显、宿主机路径、明文凭据或脚本标签", target_id=pid, details={"field": fname})


def det_018_paragraph_assist_findings(
    assist_input: ParagraphAssistInput | dict[str, Any],
    output: ParagraphAssistOutput | dict[str, Any] | None,
    *,
    current_revisions: dict[str, int] | None = None,
    current_outline_revision: int | None = None,
    phrase_policy: dict[str, Any] | None = None,
) -> list[Finding]:
    """Deterministic validator DET-018 (+ DET-008/009/015) for D023 `paragraph_assist`."""
    inp = as_dict(assist_input)
    fc = FindingCollector("DET-018")
    sel_by_id, expected_order = _check_precheck(inp, fc, current_revisions=current_revisions, current_outline_revision=current_outline_revision)

    if output is None:
        for sel in inp.get("selected_paragraphs") or []:
            if isinstance(sel, dict) and sel.get("intentionally_blank"):
                pid = str(sel.get("paragraph_id") or "paragraph_assist")
                fc.block("PARAGRAPH_INTENTIONALLY_BLANK_OVERWRITE", f"刻意留空单元格 {pid} 仅允许人工填写，禁止发起 Agent 辅助（自由指示不得解锁留空策略）", target_id=pid)
        return fc.items

    out = as_dict(output)
    revisions_raw = _check_output_scope(inp, out, expected_order, fc)
    whitelist_entries = {str((e.get("citation") or {}).get("evidence_id") or ""): e for e in (inp.get("evidence_whitelist") or []) if isinstance(e, dict) and (e.get("citation") or {}).get("evidence_id")}
    eff_global_allowed = {
        str(eid) for eid in (inp.get("allowed_evidence_ids") or [])
        if (ent := whitelist_entries.get(str(eid))) is None or (ent.get("integrity_status", "complete") == "complete" and ent.get("applicable", True) is True)
    }
    active_nodes = {str(n.get("section_id")): n for n in (inp.get("active_outline_sections") or []) if isinstance(n, dict) and n.get("section_id") and n.get("active", True) is not False and n.get("status", "active") == "active"}
    raw_refs = {str(s) for s in (inp.get("allowed_section_refs") or [])}
    eff_sec_ids = (raw_refs & set(active_nodes)) if (active_nodes and raw_refs) else (set(active_nodes) if active_nodes else raw_refs)
    mode, top_reg = str(inp.get("mode") or ""), str(inp.get("writing_register") or "")
    preserve_cits, preserve_refs = bool(inp.get("preserve_existing_citations", True)), bool(inp.get("preserve_existing_refs", True))
    config_pool = pa_build_config_pool_text(list(inp.get("config_projections") or []))

    for rev in revisions_raw:
        if not isinstance(rev, dict) or (sel := sel_by_id.get(pid := str(rev.get("paragraph_id") or "paragraph"))) is None:
            continue
        orig_text, sugg_text = str(sel.get("original_text") or ""), str(rev.get("suggested_text") or "")
        cited_set = {str(e) for e in (rev.get("cited_evidence_ids") or [])}
        sel_allowed_raw = sel.get("allowed_evidence_ids")
        para_allowed = (eff_global_allowed & {str(e) for e in sel_allowed_raw}) if sel_allowed_raw is not None else eff_global_allowed

        if bool(sel.get("intentionally_blank", False)):
            fc.block("PARAGRAPH_INTENTIONALLY_BLANK_OVERWRITE", f"刻意留空单元格 {pid} 仅允许人工填写，禁止 Agent 写入应答或以自由指示解锁空白策略", target_id=pid)
        _check_citations(pid, sel, rev, para_allowed, whitelist_entries, preserve_cits, fc)
        _check_cross_refs(pid, sel, rev, eff_sec_ids, preserve_refs, fc)
        if (eff_reg := top_reg or str(sel.get("writing_register") or "")) in {"technical_prose", "bidder_response"}:
            fc.extend(scan_text_by_register(sugg_text, pid, writing_register=eff_reg, grounding_status="grounded" if rev.get("grounding_status") == "grounded" else "ungrounded", cited_evidence_ids=sorted(cited_set & para_allowed), audit_stage="draft_ir", policy=phrase_policy))
        _check_numerics(pid, mode, orig_text, sugg_text, para_allowed, whitelist_entries, config_pool, fc)
        _check_grounding_and_security(pid, mode, sel, rev, para_allowed, fc)
    return fc.items
