"""Style, register, minimal-edit, and external-reference desensitization rules (DET-008, DET-021, DET-022)."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any

from core.models import Finding
from packs.bidding.primitives.finding import (
    CONTACT_EMAIL_RE,
    CONTACT_HOTLINE_RE,
    CONTACT_LANDLINE_RE,
    CONTACT_MOBILE_RE,
    FindingCollector,
    mask_contact_number,
)
from packs.bidding.primitives.policy import load_phrase_policy, mask_draft_ir_tokens, mask_literals
from packs.bidding.primitives.tokens import INLINE_EVID_RE

_OLD_DATE_RE = re.compile(r"(?:19|20)\d{2}\s*[年./-]\s*\d{1,2}\s*(?:[月./-]\s*\d{1,2}\s*日?)?")
_CN_NUMERAL_WITH_UNIT_RE = re.compile(
    r"[一二两三四五六七八九十百千万亿]+(?:\s*(?:台|套|个|项|名|人|年|个月|月|天|日|周|"
    r"小时|分钟|秒|倍|层|路|口|核|次|份|张|页|公里|米|%|‰|万元|元|GB|TB|MB|Mbps|Gbps))"
)
_CN_PERCENT_OR_DATE_RE = re.compile(r"百分之[一二三四五六七八九十百点零〇]+|[二〇零一三四五六七八九]{4}年[一二三四五六七八九十]{1,2}月")
_BRACKET_RE = re.compile(r"（[^）\n]+）|\([^)\n]+\)|【[^】\n]+】|\[[^\]\n]+\]|［[^］\n]+］")
_LIST_LINE_RE = re.compile(r"(?m)^\s*(?:[-*•●▪▫]|(?:\d+|[a-zA-Z])[.)、]|（\d+）|\(\d+\)|[①-⑳])\s+")
_PSEUDO_BULLET_RE = re.compile(r"第一[，,、：:].+?第二[，,、：:]|一是.+?二是|首先.+?其次(?:.+?最后)?|其一.+?其二|（一）.+?（二）")
_SCHEDULE_BAD_PREFIX_RE = re.compile(r"(?<![A-Za-z0-9_])([A-SU-Za-su-z])\s*\+\s*\d+(?:\.\d+)?\s*(?:天|日|工作日|日历天|周|月|个月|年)")
_SCHEDULE_T_RE = re.compile(r"(?<![A-Za-z0-9_])T\s*\+\s*\d+(?:\.\d+)?\s*(?:天|日|工作日|日历天|月|个月)")
_SCHEDULE_T_DEF_RE = re.compile(r"(?:其中\s*)?T\s*(?:为|指|代表|表示|系)\s*([^，。；\n]{2,40})")
_MODEL_SUFFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*\([A-Za-z0-9._+/-]{1,16}\)")
_STANDARD_CODE_RE = re.compile(r"(?:GB/T|ISO/IEC|YD/T)\s*[A-Z0-9.:-]+", re.IGNORECASE)
_MATH_RANGE_RE = re.compile(r"[\[(]\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*[\])]")
_WEAKENING_RE = re.compile(r"(?:约|左右|大约|接近|尽量|酌情|视情况)")
_MODAL_RE = re.compile(r"(?:不低于|不少于|不小于|≥|应|须|必须)")
_TYPO_HINTS = ("只持", "按装", "需球", "频蔽")
_CONTACT_PATTERNS = (CONTACT_MOBILE_RE, CONTACT_HOTLINE_RE, CONTACT_LANDLINE_RE, CONTACT_EMAIL_RE)
_EXEMPT_DOMAINS = frozenset({"tender_quote", "verbatim_source", "external_reference"})


def scan_forbidden_phrases(
    text: str,
    target_id: str,
    phrases: list[tuple[re.Pattern[str], str]] | None = None,
    *,
    writing_register: str | None = None,
    grounding_status: str | None = None,
    cited_evidence_ids: Iterable[str] | None = None,
    audit_stage: str = "draft_ir",
) -> list[Finding]:
    """Backwards-compatible DET-008 wrapper delegating to scan_text_by_register."""
    return scan_text_by_register(
        text,
        target_id,
        writing_register=writing_register,
        grounding_status=grounding_status,
        cited_evidence_ids=cited_evidence_ids,
        audit_stage=audit_stage,
        phrases=phrases,
    )


def scan_text_by_register(
    text: str,
    target_id: str,
    *,
    writing_register: str | None = None,
    grounding_status: str | None = None,
    cited_evidence_ids: Iterable[str] | None = None,
    audit_stage: str = "draft_ir",
    phrases: list[tuple[re.Pattern[str], str]] | None = None,
    policy: dict[str, Any] | None = None,
) -> list[Finding]:
    """Register-aware DET-008 phrase & voice boundary audit."""
    if writing_register == "verbatim_source":
        return []
    pol = policy or load_phrase_policy()
    base_phrases = phrases if phrases is not None else pol["phrases"]
    working = mask_draft_ir_tokens(text) if audit_stage == "draft_ir" else text
    working = mask_literals(working, pol.get("contract_term_whitelist", ()))
    fc = FindingCollector("DET-008")

    def _scan(entries: Iterable[tuple[re.Pattern[str], str]],
              code_fn: str | Callable[[str], str], msg_tmpl: str,
              *, note_only: bool = False) -> None:
        for pattern, label in entries:
            for match in pattern.finditer(working):
                code = code_fn(label) if callable(code_fn) else code_fn
                details = {"phrase": label, "position": match.start(), "writing_register": writing_register}
                if note_only:
                    fc.note(code, msg_tmpl.format(label=label), target_id=target_id, details=details)
                else:
                    fc.block(code, msg_tmpl.format(label=label), target_id=target_id, details=details)

    _scan(base_phrases, "FORBIDDEN_PHRASE_DETECTED", "命中违禁空泛承诺词/占位符: {label}")
    if phrases is None:
        _scan(pol.get("extreme_claims", ()), "EXTREME_CLAIM_DETECTED", "命中极限绝对化禁用词: {label}")

    if writing_register == "technical_prose":
        _scan(pol.get("technical_prose_forbidden", ()), "FORBIDDEN_PHRASE_DETECTED", "技术方案正文(R1)命中禁用空头承诺词: {label}")
        _scan(pol.get("tense_pollution", ()), "TENSE_POLLUTION_BLOCKER", "技术方案正文(R1)命中原文时态污染: {label}")
    elif writing_register == "bidder_response":
        _scan(
            pol.get("bidder_response_forbidden", ()),
            lambda lbl: "FORBIDDEN_PHRASE_DETECTED" if lbl == "我们将" else "COMMAND_VOICE_RESIDUE",
            "偏离表/应答(R2)命中禁用表达或招标人命令口吻残留: {label}",
        )
        _scan(pol.get("tense_pollution", ()), "TENSE_POLLUTION", "应答文本(R2)存在招标原文时态污染建议改写为当前实配陈述: {label}", note_only=True)
        has_promise = bool(re.search(r"我方承诺|完全满足", working))
        has_evid = bool(list(cited_evidence_ids or ())) or bool(INLINE_EVID_RE.findall(text))
        is_grounded = (grounding_status in {"grounded", None}) and has_evid
        if has_promise and not is_grounded:
            fc.block(
                "UNGROUNDED_PROMISE_DETECTED",
                "偏离表/应答(R2)在无有效 [EVID-xxx] 绑定时使用第一人称承诺或完全满足表述",
                target_id=target_id,
                details={"writing_register": writing_register, "grounding_status": grounding_status},
            )
    return fc.items


def _normalize_sections(sections: Iterable[dict[str, Any] | str]) -> list[dict[str, Any]]:
    return [
        {"section_id": f"SEC-P2B-{i + 1}", "text": raw, "section_domain": "tech_body"} if isinstance(raw, str) else dict(raw)
        for i, raw in enumerate(sections)
    ]


def det_021_style_rules_a_findings(
    sections: Iterable[dict[str, Any] | str],
    *,
    policy: dict[str, Any] | None = None,
) -> list[Finding]:
    """DET-021A..E: numerals, brackets, bullets, forbidden terms, and T+N schedule."""
    pol = policy or load_phrase_policy()
    fc = FindingCollector("DET-021")
    numeral_wl = pol.get("chinese_numeral_whitelist") or []
    schedule_wl = pol.get("schedule_expression_whitelist") or []
    for sec in _normalize_sections(sections):
        domain = str(sec.get("section_domain") or sec.get("writing_register") or "tech_body")
        if domain in _EXEMPT_DOMAINS:
            continue
        text = str(sec.get("text") or "")
        sid = str(sec.get("section_id") or sec.get("draft_id") or "section")
        loc = {k: sec.get(k) for k in ("doc_id", "section_path", "paragraph_id", "page_no")}
        loc["section_id"] = sid
        cleaned = mask_literals(mask_draft_ir_tokens(text), numeral_wl)
        for match in _CN_NUMERAL_WITH_UNIT_RE.finditer(cleaned):
            raw = match.group(0)
            sug = raw
            for cn, ar in (("十五", "15"), ("二十", "20"), ("三十", "30"), ("三", "3"), ("二", "2"), ("一", "1")):
                sug = sug.replace(cn, ar)
            fc.p2b("STYLE_CHINESE_NUMERAL_IN_METRIC", f"{sid} 数量/参数使用中文数字: {raw}", severity="improvement", target_id=sid, section_domain=domain, location=loc, matched=raw, suggested_fix=f"改为阿拉伯数字，如“{sug}”")
        for match in _CN_PERCENT_OR_DATE_RE.finditer(cleaned):
            fc.p2b("STYLE_CHINESE_NUMERAL_IN_METRIC", f"{sid} 百分比/日期使用中文数字: {match.group(0)}", severity="improvement", target_id=sid, section_domain=domain, location=loc, matched=match.group(0), suggested_fix="改为阿拉伯数字表示")

        if domain == "tech_body" and not sec.get("allow_bracket"):
            btxt = cleaned
            for pat in (_MODEL_SUFFIX_RE, _STANDARD_CODE_RE, _MATH_RANGE_RE):
                btxt = pat.sub(lambda m: " " * len(m.group(0)), btxt)
            match = _BRACKET_RE.search(btxt)
            if match:
                fc.p2b("STYLE_TECH_BODY_BRACKET_FORBIDDEN", f"{sid} 技术正文出现括号表达: {match.group(0)}", severity="human_decision_required", target_id=sid, section_domain=domain, location=loc, matched=match.group(0), suggested_fix="改为逗号承接句或独立句，不自动改写")

        if domain == "tech_body" and sec.get("allow_bullet_list") is not True:
            explicit = bool(_LIST_LINE_RE.search(text)) or bool(re.search(r"(?:List\s+Bullet|List\s+Number)", str(sec.get("style") or ""))) or sec.get("has_numPr") is True
            pseudo = _PSEUDO_BULLET_RE.search(text)
            if explicit or pseudo:
                fc.p2b("STYLE_BULLET_OR_PSEUDO_ENUM_FORBIDDEN", f"{sid} 技术正文出现显式列表或伪分点表达", severity="human_decision_required", target_id=sid, section_domain=domain, location=loc, matched=pseudo.group(0) if pseudo else "", suggested_fix="改用承接句与句号组织自然段；仅在人工显式允许时保留列表")

        for pattern, label in pol.get("phase2b_forbidden_terms", ()):
            for match in pattern.finditer(text):
                fc.p2b("STYLE_FORBIDDEN_PHRASE_EXTENDED", f"{sid} 命中 Phase 2b 禁用词: {label}", target_id=sid, section_domain=domain, location=loc, matched=match.group(0), suggested_fix="删除或替换该词，保持事实陈述")

        if domain in {"tech_body", "deviation_response", "service_commitment"}:
            stxt = mask_literals(text, schedule_wl)
            for match in _SCHEDULE_BAD_PREFIX_RE.finditer(stxt):
                fc.p2b("STYLE_SCHEDULE_PREFIX_INVALID", f"{sid} 进度表达使用非 T 前缀: {match.group(0)}", severity="human_decision_required", target_id=sid, section_domain=domain, location=loc, matched=match.group(0), suggested_fix="统一改为 T+N天/T+N月")
            t_match = _SCHEDULE_T_RE.search(stxt)
            if t_match:
                definition = _SCHEDULE_T_DEF_RE.search(text)
                if definition is None:
                    fc.p2b("STYLE_SCHEDULE_T_ORIGIN_UNDEFINED", f"{sid} 使用 T+N 进度但未定义 T 的起算点", target_id=sid, section_domain=domain, location=loc, matched=t_match.group(0), suggested_fix="在节首或首次出现处定义 T，如“T 为合同签订生效日”")
                else:
                    declared = definition.group(1).strip()
                    baseline = str(sec.get("time_start_trigger") or "").strip()
                    if baseline and declared not in baseline and baseline not in declared:
                        fc.p2b("STYLE_SCHEDULE_T_ORIGIN_MISMATCH", f"{sid} 的 T 起算点“{declared}”与招标基线“{baseline}”不一致", target_id=sid, section_domain=domain, location=loc, matched=t_match.group(0), suggested_fix="按招标基线统一起算事件，不得混并多个事件")
    return fc.items


def det_021_commercial_schedule_findings(
    sections: Iterable[dict[str, Any] | str],
    *,
    policy: dict[str, Any] | None = None,
) -> list[Finding]:
    """DET-021F: commercial implementation schedule must use one defined T anchor.

    Reuses the exact same schedule regexes as :func:`det_021_style_rules_a_findings`
    so the chapter lint and the pack audit cannot drift apart.
    """
    pol = policy or load_phrase_policy()
    schedule_wl = pol.get("schedule_expression_whitelist") or []
    fc = FindingCollector("DET-021")
    for sec in _normalize_sections(sections):
        text = str(sec.get("text") or "")
        sid = str(sec.get("section_id") or sec.get("draft_id") or "section")
        loc = {k: sec.get(k) for k in ("doc_id", "section_path", "paragraph_id", "page_no")}
        loc["section_id"] = sid
        stxt = mask_literals(text, schedule_wl)
        for match in _SCHEDULE_BAD_PREFIX_RE.finditer(stxt):
            fc.p2b("COMMERCIAL_SCHEDULE_PREFIX_INVALID",
                   f"{sid} 商务实施进度使用非 T 前缀: {match.group(0)}",
                   target_id=sid, section_domain="service_commitment", location=loc,
                   matched=match.group(0), suggested_fix="统一改为 T+N天/T+N月，并声明 T 起算点")
        t_match = _SCHEDULE_T_RE.search(stxt)
        if t_match:
            definition = _SCHEDULE_T_DEF_RE.search(text)
            if definition is None:
                fc.p2b("COMMERCIAL_SCHEDULE_T_ORIGIN_UNDEFINED",
                       f"{sid} 使用 T+N 进度但未声明 T 的起算点",
                       target_id=sid, section_domain="service_commitment", location=loc,
                       matched=t_match.group(0),
                       suggested_fix="在首次出现处声明“其中 T 指合同签订生效之日”")
            else:
                declared = definition.group(1).strip()
                baseline = str(sec.get("time_start_trigger") or "").strip()
                if baseline and declared not in baseline and baseline not in declared:
                    fc.p2b("COMMERCIAL_SCHEDULE_T_ORIGIN_MISMATCH",
                           f"{sid} 的 T 起算点“{declared}”与招标基线“{baseline}”不一致",
                           target_id=sid, section_domain="service_commitment", location=loc,
                           matched=t_match.group(0),
                           suggested_fix="按招标基线统一起算事件，不得混并多个事件")
    return fc.items


def det_022_style_rules_b_and_desensitize_findings(
    rows: Iterable[dict[str, Any]] = (),
    *,
    texts: Iterable[dict[str, Any] | str] = (),
    external_reference_texts: Iterable[str] = (),
    authorized_entities: Iterable[str] = (),
    project_facts: Iterable[str] = (),
    phase: str = "drafting",
    target_id: str = "style_b",
) -> list[Finding]:
    """DET-022A minimal-edit checks + DET-022B external-reference entity leakage."""
    fc = FindingCollector("DET-022")
    num_re = re.compile(r"\d+(?:\.\d+)?\s*(?:GB|TB|个月|年|天|%|台|套|个)?")
    for idx, row in enumerate(rows):
        rid = str(row.get("row_id") or row.get("req_id") or f"ROW-{idx + 1}")
        baseline = str(row.get("baseline_source_quote") or row.get("source_quote") or row.get("tender_baseline") or "")
        tender = str(row.get("tender_verbatim") or row.get("tender_text") or "")
        response = str(row.get("bidder_response_text") or row.get("response_text") or "")
        loc = {"section_id": rid, "table_cell": row.get("table_cell")}
        if baseline and tender.strip() != baseline.strip():
            fc.p2b("MINIMAL_EDIT_VERBATIM_TAMPERED", f"{rid} 原文列相对招标基线发生改动（含错别字、标点、单位或条款拆分）", target_id=rid, section_domain="deviation_response", location=loc, matched=tender, suggested_fix="恢复原文列为逐字基线；错别字仅提示澄清，不修改原文", non_disableable=True)
        if baseline and response:
            weakened = bool(_WEAKENING_RE.search(response)) and bool(_MODAL_RE.search(baseline))
            b_nums = [re.sub(r"\s+", "", x) for x in num_re.findall(baseline)]
            r_nums = [re.sub(r"\s+", "", x) for x in num_re.findall(response)]
            modal_drop = bool(re.search(r"(?:应|须|必须)", baseline)) and bool(re.search(r"(?:可|可以|酌情|视情况)", response))
            if weakened or (bool(b_nums) and b_nums != r_nums) or modal_drop:
                fc.p2b("MINIMAL_EDIT_CONDITION_WEAKENED_OR_ALTERED", f"{rid} 应答列相对招标基线软化、加严或改变数值/范围/期限", target_id=rid, section_domain="deviation_response", location=loc, matched=response, suggested_fix="保持约束词、数值、单位与范围等价；不得改成“约/左右/可”", non_disableable=True)
        if baseline and any(hint in baseline for hint in _TYPO_HINTS):
            fc.p2b("TENDER_SOURCE_SUSPECTED_TYPO_ADVISORY", f"{rid} 招标原文疑似存在错别字，建议向招标人澄清，严禁修改原文列", severity="improvement", target_id=rid, section_domain="deviation_response", location=loc, matched=baseline, suggested_fix="保持原文列逐字不变，并另行向招标人发起澄清")

    allowed = {str(x).strip() for x in authorized_entities} | {str(x).strip() for x in project_facts}
    external_entities: set[str] = set()
    for ext in (str(x) for x in external_reference_texts):
        for pat in _CONTACT_PATTERNS:
            external_entities.update(m.group(0) for m in pat.finditer(ext))
        external_entities.update(m.group(0) for m in _OLD_DATE_RE.finditer(ext))

    for sec in _normalize_sections(texts):
        domain = str(sec.get("section_domain") or "tech_body")
        if domain in _EXEMPT_DOMAINS:
            continue
        text, sid = str(sec.get("text") or ""), str(sec.get("section_id") or target_id)
        loc = {"doc_id": sec.get("doc_id"), "section_id": sid}
        hits = [m.group(0) for pat in _CONTACT_PATTERNS for m in pat.finditer(text)]
        hits.extend(ent for ent in sorted(external_entities, key=len, reverse=True) if len(ent) >= 6 and ent in text)
        for entity in hits:
            if entity in allowed:
                continue
            redacted = mask_contact_number(entity)
            is_review = phase in {"external_review", "whole_bid_qa"}
            code = "STALE_REFERENCE_OR_CROSS_PROJECT_RESIDUE" if is_review else "EXTERNAL_REF_ENTITY_LEAK"
            severity = "human_decision_required" if is_review else "blocker"
            msg = f"{sid} {'外部直检/全本总检发现参考稿残留实体' if is_review else '起草/应答正文外泄参考稿实体'}: {redacted}"
            fc.p2b(code, msg, severity=severity, target_id=sid, section_domain=domain, location=loc, matched=redacted, suggested_fix="删除参考稿联系方式/旧日期，仅使用本项目已授权事实字段", non_disableable=(severity == "blocker"), extra={"in_reference_or_case_section": bool(sec.get("in_reference_or_case_section"))})
    return fc.items
