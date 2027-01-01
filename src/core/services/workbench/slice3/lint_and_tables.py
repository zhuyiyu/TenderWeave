from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any
from core.errors import InvalidInputError
from core.services.workbench.repository import json_dump, new_id
from .prose_sanitize import _clean_pipe_row_text, _heal_broken_chinese_punctuation, _refresh_body_link_hashes, _sanitize_draft_quote, _sanitized_prompt_block, _strip_allowed_brackets, _strip_internal_ids_from_text, _tender_quant_anchors, _unwrap_prose_text
from .schemas import BRACKET_RE, FORBIDDEN_PROMISE_RE, INTERNAL_ID_RE, LIST_LINE_RE, NON_T_SCHEDULE_RE, PSEUDO_ORDINAL_RE, RAW_JSON_SYNTAX_RE, RAW_MARKDOWN_PIPE_RE, SENSITIVE_TERM_RE, SUBJECTLESS_VERB_RE, SUBJECT_OK_RE, T_ORIGIN_RE, T_SCHEDULE_RE, _AI_META_PHRASE_RE, _BROKEN_PUNCT_RE, _CN_NUMERAL_MASK_RE, _ChapterOut, _DEADLINE, _DraftParagraph, _DraftTable, _INTERNAL_META_RE, _NUM_UNIT, _PIPE_SEP_RE, _PLACEHOLDER_ONLY_RE, _PROCEDURAL_SECTION_RE, _SUBJECT, _SUPPLEMENT_ONLY_RE, _WHITELIST_RE
from .schemas import _pkg_attr

_STYLE_TERM_RISK: dict[str, tuple[str, str]] = {
    "零误码": ("绝对化承诺风险", "“零误码”容易被当成必须举证的硬指标，建议核实依据后改为可量化、可验证的客观表述。"),
    "零故障": ("绝对化承诺风险", "“零故障”属于绝对化承诺，建议核实依据后改为可验证的客观表述。"),
    "零事故": ("绝对化承诺风险", "“零事故”属于绝对化承诺，建议核实依据后改为可验证的客观表述。"),
    "零闪断": ("绝对化承诺风险", "“零闪断”属于绝对化承诺，建议核实依据后改为可验证的客观表述。"),
    "万无一失": ("绝对化承诺风险", "“万无一失”属于绝对化承诺，建议核实依据后改为可验证的客观表述。"),
    "杜绝": ("绝对化承诺风险", "“杜绝”属于绝对化承诺，建议核实依据后改为可验证的客观表述。"),
    "确保": ("承诺式表述风险", "“确保”属于承诺式表述，建议核实依据后改为客观能力或措施表述。"),
    "保证按期": ("承诺式表述风险", "“保证按期”属于承诺式表述，建议核实依据后改为可验证的进度安排。"),
    "保证交付": ("承诺式表述风险", "“保证交付”属于承诺式表述，建议核实依据后改为可验证的交付安排。"),
    "保证达到": ("承诺式表述风险", "“保证达到”属于承诺式表述，建议核实依据后改为可验证的指标表述。"),
    "完全满足": ("绝对化承诺风险", "“完全满足”属于绝对化表述，建议核实依据后改为逐项客观响应。"),
    "无条件满足": ("绝对化承诺风险", "“无条件满足”属于绝对化表述，建议核实依据后改为客观响应。"),
    "我方将": ("承诺式表述风险", "“我方将”属于未来承诺语气，建议确认是否改为客观能力或已落实安排。"),
    "我们将": ("承诺式表述风险", "“我们将”属于未来承诺语气，建议确认是否改为客观能力或已落实安排。"),
    "我司将": ("承诺式表述风险", "“我司将”属于未来承诺语气，建议确认是否改为客观能力或已落实安排。"),
    "我方承诺": ("承诺式表述风险", "“我方承诺”属于承诺式表述，建议确认是否改为可验证的履约安排。"),
    "我司承诺": ("承诺式表述风险", "“我司承诺”属于承诺式表述，建议确认是否改为可验证的履约安排。"),
    "我方计划": ("计划式表述风险", "“我方计划”属于计划式表述，建议确认是否改为明确可核的安排。"),
    "国产化替代": ("敏感口径风险", "“国产化替代”涉及招标口径和合规表述，建议核对原文依据后由你确认是否调整。"),
    "国产替代化": ("敏感口径风险", "“国产替代化”涉及招标口径和合规表述，建议核对原文依据后由你确认是否调整。"),
}
_TONE_SUGGESTION_TERMS = ("拟提供", "原则上", "视情况", "尽量", "另行商议", "参考历史项目")

def _style_suggestion(index: int, block_id: str, paragraph: str, term: str, *,
                      risk: str = "", advice: str = "",
                      code: str = "FORBIDDEN_PROMISE_OR_SENSITIVE") -> dict[str, Any]:
    default_risk, default_advice = _STYLE_TERM_RISK.get(
        term, ("措辞或承诺风险", "建议核对招标原文和上下文后由你确认是否调整，系统不会自动改写原句。"))
    risk = risk or default_risk
    advice = advice or default_advice
    return {
        "code": code, "severity": "warning",
        "paragraph_index": index, "paragraph": index + 1,
        "block_id": block_id, "original_term": term, "term": term,
        "quote": paragraph[:160], "risk": risk, "suggestion": advice,
        "message": f"{risk}：{advice}",
        "user_message": f"第{index + 1}段出现“{term}”，{risk}：{advice}系统不会自动改写原句。",
        "evidence_fact_unchanged": True,
    }

def _deterministic_lint_remediate(blocks: Sequence[dict[str, Any]], *,
                                  writing_mode: str = "standard_prose",
                                  allowed_quotes: Sequence[str] = ()) -> list[dict[str, Any]]:
    """Structural cleanup only; never silently rewrite commitments, comparators, tone or brackets (S08/S09)."""
    import copy as _copy
    from core.services.workbench.rewrite import _INJECTION_RE
    out: list[dict[str, Any]] = []
    for raw in blocks:
        if not isinstance(raw, dict):
            continue
        block = _copy.deepcopy(raw)
        text = str(block.get("text") or "")
        if (writing_mode == "clause_by_clause"
                and text.strip() in {str(quote).strip() for quote in allowed_quotes}
                and not text.strip().startswith("我方响应")
                and not _INJECTION_RE.search(text)):
            out.append(block)
            continue
        text = re.sub(r"```json\s*|```", "", text, flags=re.I)
        text = RAW_JSON_SYNTAX_RE.sub("", text)
        text = _clean_pipe_row_text(text)
        text = _strip_internal_ids_from_text(text)
        text = re.sub(r"(?i)x{3,}", "待核实", text)
        text = re.sub(r"(?i)\b(?:TBD|TODO)\b", "待核实", text)
        text = re.sub(r"(?<![\u4e00-\u9fff])略(?![\u4e00-\u9fff])", "简要说明", text)
        # Replace bare placeholder words outside structured 【待补充：...】 gaps.
        parts = re.split(r"(【待补充[^】]*】)", text)
        text = "".join(part if part.startswith("【待补充") else part.replace("待补充", "待核实")
                       for part in parts)
        text = _INTERNAL_META_RE.sub("", text)
        text = _heal_broken_chinese_punctuation(text)
        text = re.sub(r"\s{2,}", " ", text).strip()
        if (_SUPPLEMENT_ONLY_RE.fullmatch(text)
                and str(block.get("kind") or "") == "table_cell"):
            inner = re.sub(r"^\s*【待补充[：:]?|】\s*$", "", text).strip() or "具体口径"
            title = re.sub(r"\s+", "", inner)[:16] or "待确认事项"
            text = "【待填" + title + "】"
        block["text"] = text
        out.append(block)
    return out

def _build_batch_inputs(
        rows: Sequence[Any], *, compact: bool,
        batch_char_budget: int, facts: Sequence[Any],
        deviation_evidence: Sequence[Any], prompt_bundle: Any,
        deny_terms: Sequence[str]) -> tuple[list[dict[str, Any]], str, str]:
    def _row_field(row: Any, key: str) -> Any:
        try:
            keys = row.keys() if hasattr(row, "keys") else ()
            return row[key] if key in keys else ""
        except Exception:
            return ""

    level_symbols = {"star_disqualify": "★", "triangle_key": "▲",
                     "scoring": "评分", "normal": "普通"}
    payload = []
    for row in rows:
        raw_level = str(_row_field(row, "requirement_level") or "normal")
        payload.append({
            "req_id": row["req_id"], "revision": int(row["revision"]),
            "title": _sanitize_draft_quote(str(row["title"] or ""), deny_terms),
            "source_quote": _sanitize_draft_quote(
                str(row["source_quote"] or ""), deny_terms),
            "requirement_level": level_symbols.get(raw_level, "普通"),
            "requirement_level_code": raw_level,
            "clause_label": str(_row_field(row, "clause_label") or ""),
            "score_points": str(_row_field(row, "score_points") or ""),
        })
    safe_prompt_block = _sanitized_prompt_block(prompt_bundle, deny_terms)
    prefix_text = ((safe_prompt_block + "\n")
                   if safe_prompt_block and getattr(prompt_bundle, "override_applied", False)
                   else "")
    ids = {str(row["req_id"]) for row in rows}
    exact_facts = [fact for fact in facts
                   if str(fact.get("requirement_id") or fact.get("req_id") or "") in ids]
    generic_facts = [fact for fact in facts if fact not in exact_facts]
    selected_facts = [*exact_facts, *generic_facts]
    selected_deviations = [item for item in deviation_evidence if item["req_id"] in ids]
    evidence = {"verified_facts": selected_facts, "deviation_rows": selected_deviations}
    evidence_cap = (3000 if compact
                    else min(12_000, max(6_000, batch_char_budget // 4)))
    while len(json_dump(evidence)) > evidence_cap and (
            selected_facts or selected_deviations):
        if selected_deviations:
            non_red = next((i for i in range(len(selected_deviations) - 1, -1, -1)
                            if selected_deviations[i].get("readiness_color") != "red_gap"),
                           None)
            selected_deviations.pop(non_red if non_red is not None
                                    else len(selected_deviations) - 1)
        else:
            selected_facts.pop()
    evidence_text = _sanitize_draft_quote(json_dump(evidence), deny_terms)
    payload_cap = max(800, batch_char_budget - len(prefix_text)
                      - len(evidence_text) - 800)
    while len(json_dump(payload)) > payload_cap:
        longest = max(payload, key=lambda item: len(item["source_quote"]))
        quote = longest["source_quote"]
        if len(quote) <= 200:
            break
        longest["source_quote"] = quote[:max(200, len(quote) - 400)]
    return payload, prefix_text, evidence_text

def _deterministic_finalize_blocks(
        blocks: list[dict[str, Any]], *, writing_mode: str,
        allowed_quotes: Sequence[str], rules: dict[str, Any],
        body_links: list[dict[str, Any]],
        repair_fixes_applied: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any], set[str]]:
    blocking_codes = {str(item.get("code")) for item in rules.get("findings") or []
                      if item.get("severity") == "blocking"}
    if (blocking_codes
            and "DESENSITIZE_DENYLIST_UNSAFE" not in blocking_codes
            and "DESENSITIZE_ENTITY_LEAK" not in blocking_codes
            and "PROMPT_INJECTION_LEAK" not in blocking_codes
            and (repair_fixes_applied
                 or bool(blocking_codes - {"FORBIDDEN_PROMISE_OR_SENSITIVE"}))):
        remediated = _deterministic_lint_remediate(
            blocks, writing_mode=writing_mode, allowed_quotes=allowed_quotes)
        if remediated != blocks:
            blocks = remediated
            _refresh_body_link_hashes(blocks, body_links)
            rules = lint_chapter_text(
                "\n".join(block["text"] for block in blocks),
                writing_mode=writing_mode, allowed_quotes=allowed_quotes,
                blocks=blocks)
            blocking_codes = {str(item.get("code"))
                              for item in rules.get("findings") or []
                              if item.get("severity") == "blocking"}
    return blocks, rules, blocking_codes

def _build_draft_user_message(
        *, payload: list[dict[str, Any]], prefix_text: str, evidence_text: str,
        anchor: str | None, hint: Any, plain_text: bool,
        t_origin: str, module_title: str, subsection_titles: Sequence[str],
        writing_mode: str, target_characters: int | None,
        length_target: Any, deny_terms: Sequence[str]) -> str:
    from xml.sax.saxutils import escape
    continuation = ""
    if anchor:
        continuation = (
            "<CONTINUE_FROM>" + escape(_sanitize_draft_quote(anchor, deny_terms))
            + "</CONTINUE_FROM>\n"
            "上文已写至锚点末尾。禁止重复锚点内容，直接从锚点之后继续完成剩余条款的正文；"
            + ("仅输出续写正文的纯文本自然段，每段独立成行，禁止输出键名、花括号或代码围栏。\n"
               if plain_text else "仅输出续写正文的 JSON 段落。\n"))
    if hint is not None and hint.round_index > 0:
        continuation += (
            f"<CONTINUE_ROUND>{hint.round_index}</CONTINUE_ROUND>\n"
            f"<REMAINING_CHARS>{hint.remaining_chars}</REMAINING_CHARS>\n"
            f"<CARRY_OVER>{escape(_sanitize_draft_quote(hint.carry_over, deny_terms))}</CARRY_OVER>\n"
            "本章尚未达到目标篇幅；请从锚点后继续写满剩余字数，禁止重复上文或锚点。\n")
    quant_anchors = _tender_quant_anchors(payload)
    safe_titles = [_sanitize_draft_quote(str(title), deny_terms)
                   for title in subsection_titles]
    return (prefix_text + continuation +
            f"<T_ORIGIN>{escape(_sanitize_draft_quote(t_origin, deny_terms))}</T_ORIGIN>\n"
            f"<CHAPTER>{escape(_sanitize_draft_quote(module_title, deny_terms))}</CHAPTER>\n"
            f"<SUBSECTIONS>{escape(json_dump(safe_titles))}</SUBSECTIONS>\n"
            f"<WRITING_MODE>{escape(writing_mode)}</WRITING_MODE>\n"
            f"<LENGTH_TARGET>{target_characters if length_target is not None else 0}</LENGTH_TARGET>\n"
            f"<TENDER_QUANT_ANCHORS>{escape(json_dump(quant_anchors))}</TENDER_QUANT_ANCHORS>\n"
            f"<MAPPED_REQUIREMENTS>{escape(json_dump(payload))}</MAPPED_REQUIREMENTS>\n"
            f"<EVIDENCE>{escape(evidence_text)}</EVIDENCE>")

def _prose_to_chapter_out(text: str, writing_mode: str,
                          warnings: tuple[str, ...]) -> Any:
    import json as _json
    raw = str(text or "")
    unwrapped = _unwrap_prose_text(raw)
    lines = [line.strip() for line in unwrapped.splitlines()]
    cleaned_lines: list[str] = []
    for line in lines:
        if not line:
            continue
        if re.fullmatch(r"[\[\]{},:]+", line):
            continue
        if RAW_JSON_SYNTAX_RE.search(line):
            line = RAW_JSON_SYNTAX_RE.sub("", line).strip()
        line = line.strip().strip('",').strip()
        if line and not re.fullmatch(r"[\[\]{},:]+", line):
            cleaned_lines.append(line)
    paragraphs = [_DraftParagraph(text=line) for line in cleaned_lines if line]
    if not paragraphs:
        raise InvalidInputError("模型没有返回任何可采用的章节正文", field="paragraphs")
    tables: list[_DraftTable] = []
    candidate = raw.strip()
    fenced = re.match(r"^```(?:json)?\s*(.*?)\s*```$", candidate, re.S | re.I)
    if fenced:
        candidate = fenced.group(1).strip()
    try:
        parsed = _json.loads(candidate)
    except Exception:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("tables"), list):
        for item in parsed["tables"]:
            if isinstance(item, dict):
                try:
                    tables.append(_DraftTable.model_validate(item))
                except Exception:
                    continue
    return _ChapterOut(
        writing_mode=writing_mode, paragraphs=paragraphs,
        tables=tables, pending_placeholders=list(warnings))

def _normalize_outline_writing_modes(chapters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Assign deterministic writing modes to default standard_prose outline nodes."""
    clause_re = re.compile(r"逐条响应|关键条款|实质性条款|核心指标响应|重要指标|偏离说明|条款响应")
    commercial_re = re.compile(
        r"实施计划|交付验收|质量控制|运维保障|运维售后|SLA|备件|培训|应急保障|维保服务|实施与质控")

    def walk(nodes: list[dict[str, Any]]):
        for node in nodes:
            if isinstance(node, dict):
                yield node
                yield from walk(list(node.get("children") or []))

    def subtree_ids(node: dict[str, Any]) -> list[str]:
        ids: list[str] = []
        for item in walk([node]):
            ids.extend(str(rid) for rid in (item.get("mapped_requirement_ids")
                                            or item.get("mapped_requirements") or []))
        return list(dict.fromkeys(ids))

    all_nodes = list(walk(chapters))
    for node in all_nodes:
        title = str(node.get("title") or "")
        if _PROCEDURAL_SECTION_RE.search(title):
            continue
        if str(node.get("writing_mode") or "standard_prose") != "standard_prose":
            continue
        if clause_re.search(title) and subtree_ids(node):
            node["writing_mode"] = "clause_by_clause"
        elif commercial_re.search(title):
            node["writing_mode"] = "commercial_draft"
    # Ensure at least one clause_by_clause pillar with mapped requirements.
    has_clause = any(str(node.get("writing_mode")) == "clause_by_clause"
                     and subtree_ids(node) for node in all_nodes)
    if not has_clause:
        candidates = [node for node in all_nodes
                      if not _PROCEDURAL_SECTION_RE.search(str(node.get("title") or ""))
                      and str(node.get("writing_mode")) != "commercial_draft"
                      and subtree_ids(node)]
        candidates.sort(key=lambda node: (0 if clause_re.search(str(node.get("title") or "")) else 1,
                                          -len(subtree_ids(node))))
        if candidates:
            candidates[0]["writing_mode"] = "clause_by_clause"
    # Keep 1..2 commercial pillars when possible.
    top_node_ids = {id(node) for node in chapters if isinstance(node, dict)}
    commercial_nodes = [node for node in all_nodes
                        if str(node.get("writing_mode")) == "commercial_draft"
                        and not _PROCEDURAL_SECTION_RE.search(str(node.get("title") or ""))]
    commercial_nodes.sort(key=lambda node: 0 if id(node) in top_node_ids else 1)
    if len(commercial_nodes) > 2:
        for extra_node in commercial_nodes[2:]:
            extra_node["writing_mode"] = "standard_prose"
        commercial_nodes = commercial_nodes[:2]
    if not commercial_nodes:
        candidates = [node for node in all_nodes
                      if not _PROCEDURAL_SECTION_RE.search(str(node.get("title") or ""))
                      and subtree_ids(node)
                      and str(node.get("writing_mode")) != "clause_by_clause"]
        candidates.sort(key=lambda node: (0 if commercial_re.search(str(node.get("title") or "")) else 1,
                                          -len(subtree_ids(node))))
        if candidates:
            candidates[0]["writing_mode"] = "commercial_draft"
    return chapters

def _clean_clause_response_text(text: str, source_quote: str = "") -> str:
    value = _strip_internal_ids_from_text(_clean_pipe_row_text(text))
    value = re.sub(r"我方响应\s*[：:]", "我方响应：", value)
    if "我方响应：" in value:
        head, tail = value.split("我方响应：", 1)
        tail = tail.replace("我方响应：", "").strip()
        drop_head = not head.strip()
        if head.strip() and source_quote:
            head_norm = re.sub(r"\s+", "", head)
            src_norm = re.sub(r"\s+", "", source_quote)
            if src_norm and (src_norm in head_norm or head_norm in src_norm):
                drop_head = True
            elif head_norm and src_norm:
                common = sum(1 for ch in set(head_norm) if ch in src_norm)
                drop_head = common / max(1, len(set(head_norm))) >= 0.75
        value = ("我方响应：" + tail) if drop_head else (head.rstrip() + " 我方响应：" + tail)
    return value.strip()

def _clean_table_cell(value: Any, terms: Sequence[str]) -> str:
    return _sanitize_draft_quote(_strip_internal_ids_from_text(
        _clean_pipe_row_text(str(value or ""))), terms)

def _table_cells_to_blocks(title: str, headers: Sequence[Any], rows: Sequence[Sequence[Any]],
                           table_seq: int, *, deny_terms: Sequence[str],
                           include_title: bool = True) -> list[dict[str, Any]]:
    cols = min(len(headers), 12)
    if cols < 2:
        return []
    clean_headers = [_clean_table_cell(item, deny_terms) for item in list(headers)[:cols]]
    clean_rows = []
    for row in list(rows)[:60]:
        items = [_clean_table_cell(row[c] if c < len(row) else "", deny_terms)
                 for c in range(cols)]
        clean_rows.append(items)
    if not clean_rows:
        return []
    blocks: list[dict[str, Any]] = []
    table_id = f"TBL-{table_seq:02d}"
    clean_title = re.sub(
        r"^\s*(?:\d+(?:\.\d+)*[.\s、]|第[一二三四五六七八九十\d]+[章节])\s*",
        "", _strip_internal_ids_from_text(str(title or ""))).strip()
    if include_title and clean_title:
        blocks.append({"block_id": f"BLK-T{table_seq:02d}-00-T", "kind": "heading",
                       "text": _sanitize_draft_quote(clean_title, deny_terms), "level": 3,
                       "inline_marks": [], "paragraph_style": "plain"})
    for r, row in enumerate([clean_headers, *clean_rows]):
        for c, text in enumerate(row):
            blocks.append({
                "block_id": f"BLK-T{table_seq:02d}-{r:02d}-{c:02d}",
                "kind": "table_cell", "table_id": table_id, "row": r, "column": c,
                "row_span": 1, "col_span": 1, "text": text, "level": None,
                "inline_marks": [], "paragraph_style": "plain",
            })
    return blocks

def _parse_markdown_table_to_blocks(text: str, *, deny_terms: Sequence[str] = (),
                                    table_seq: int = 1) -> list[dict[str, Any]]:
    lines = [line.strip() for line in str(text or "").splitlines()]
    output: list[dict[str, Any]] = []
    seq = table_seq
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line:
            index += 1
            continue
        heading_match = re.match(r"^(#{1,6})\s+(.+)$", line)
        if heading_match:
            output.append({"block_id": new_id("BLK"), "kind": "heading",
                           "text": _sanitize_draft_quote(_strip_internal_ids_from_text(
                               heading_match.group(2)), deny_terms),
                           "level": max(3, min(6, len(heading_match.group(1)))),
                           "inline_marks": [], "paragraph_style": "plain"})
            index += 1
            continue
        if line.startswith("|") or line.count("|") >= 3:
            table_lines: list[str] = []
            while index < len(lines) and (lines[index].startswith("|") or lines[index].count("|") >= 3):
                table_lines.append(lines[index])
                index += 1
            rows = []
            for row_line in table_lines:
                if _PIPE_SEP_RE.fullmatch(row_line):
                    continue
                cells = [cell.strip() for cell in row_line.strip("|").split("|")]
                if cells:
                    rows.append(cells)
            if len(rows) >= 2:
                blocks_table = _table_cells_to_blocks(
                    "", rows[0], rows[1:], seq, deny_terms=deny_terms, include_title=False)
                if blocks_table:
                    output.extend(blocks_table)
                    seq += 1
            continue
        plain_lines = [line]
        index += 1
        while index < len(lines):
            nxt = lines[index]
            if (nxt and (nxt.startswith("|") or nxt.count("|") >= 3
                         or re.match(r"^#{1,6}\s+", nxt))):
                break
            if nxt:
                plain_lines.append(nxt)
            index += 1
        plain = _sanitize_draft_quote(_strip_internal_ids_from_text(
            _clean_pipe_row_text("\n".join(plain_lines))), deny_terms)
        if plain:
            output.append({"block_id": new_id("BLK"), "kind": "paragraph", "text": plain,
                           "level": None, "inline_marks": [], "paragraph_style": "plain"})
    return output

def _mask(text: str, pattern: re.Pattern[str] | None = None) -> str:
    masked = _CN_NUMERAL_MASK_RE.sub(lambda m: " " * len(m.group(0)), text)
    if pattern is not None:
        masked = pattern.sub(lambda m: " " * len(m.group(0)), masked)
    return masked

def _load_r3_policy() -> tuple[list[tuple[re.Pattern[str], str]], list[str]]:
    try:
        import importlib
        policy_module = importlib.import_module("packs.bidding.primitives.policy")
        policy = policy_module.load_phrase_policy()
        patterns: list[tuple[re.Pattern[str], str]] = []
        for key in ("phrases", "extreme_claims", "tense_pollution", "technical_prose_forbidden"):
            patterns.extend(list(policy.get(key) or ()))
        return patterns, [str(item) for item in (policy.get("contract_term_whitelist") or ())]
    except Exception:
        return [], []

def _mask_r3_text(text: str, whitelist: Sequence[str]) -> str:
    masked = re.sub(r"【待补充[^】]{0,80}】", lambda m: " " * len(m.group(0)), str(text or ""))
    for item in whitelist:
        if item:
            masked = masked.replace(item, " " * len(item))
    return masked

def lint_chapter_text(text: str, *, writing_mode: str = "standard_prose",
                      allowed_quotes: Sequence[str] = (),
                      blocks: Sequence[dict[str, Any]] | None = None) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    denylist_terms, denylist_unsafe = _pkg_attr("_read_draft_denylist")()
    if denylist_unsafe:
        findings.append({"code": "DESENSITIZE_DENYLIST_UNSAFE", "severity": "blocking",
                         "paragraph_index": None,
                         "message": "脱敏词表安全校验失败，已拒绝放行"})
    from core.security.desensitize import DesensitizationScanner
    from core.services.workbench.rewrite import _INJECTION_RE
    static_scanner = DesensitizationScanner(denylist=[])
    policy_patterns, policy_whitelist = _load_r3_policy()
    entries: list[tuple[int, str, str, str]] = []
    if blocks is not None:
        entries = [(index, str(block.get("kind") or "paragraph"),
                    str(block.get("text") or ""), str(block.get("block_id") or ""))
                   for index, block in enumerate(blocks) if isinstance(block, dict)]
    else:
        entries = [(index, "paragraph", paragraph, "")
                   for index, paragraph in enumerate(str(text or "").split("\n"))]
    for index, kind, paragraph, block_id in entries:
        if not paragraph.strip():
            continue
        masked_paragraph = _mask(paragraph, _WHITELIST_RE)
        masked_promise = re.sub(r"质量保证期|履约保证金|安全保障", "", masked_paragraph)
        has_injection = bool(_INJECTION_RE.search(paragraph))
        _clause_source_quote = (
            writing_mode == "clause_by_clause"
            and any(paragraph.strip() == str(quote).strip() for quote in allowed_quotes)
            and not paragraph.strip().startswith("我方响应")
            and not has_injection)
        policy_text = paragraph
        masked_r3 = _mask_r3_text(policy_text, policy_whitelist)
        policy_hit = any(pattern.search(masked_r3) for pattern, _label in policy_patterns)
        if not _clause_source_quote:
            suggestion_terms: list[str] = []
            for match in FORBIDDEN_PROMISE_RE.finditer(masked_promise):
                term = match.group(0)
                if term and term not in suggestion_terms:
                    suggestion_terms.append(term)
            for match in SENSITIVE_TERM_RE.finditer(masked_promise):
                term = match.group(0)
                if term and term not in suggestion_terms:
                    suggestion_terms.append(term)
            if policy_hit:
                for pattern, _label in policy_patterns:
                    match = pattern.search(masked_r3)
                    if match and match.group(0) and match.group(0) not in suggestion_terms:
                        suggestion_terms.append(match.group(0))
            for term in suggestion_terms:
                findings.append(_style_suggestion(index, block_id, paragraph, term))
            for term in _TONE_SUGGESTION_TERMS:
                if term in paragraph and term not in suggestion_terms:
                    findings.append(_style_suggestion(
                        index, block_id, paragraph, term, code="STYLE_TONE_SUGGESTION",
                        risk="意向性或弹性表述风险",
                        advice="已保留原文语气，建议你确认是否需要改为明确承诺或维持原意。"))
        if RAW_JSON_SYNTAX_RE.search(paragraph):
            findings.append({"code": "RAW_JSON_SYNTAX_LEAK", "severity": "blocking",
                             "paragraph_index": index,
                             "message": "正文不得出现原始 JSON 语法或围栏"})
        if has_injection:
            findings.append({"code": "PROMPT_INJECTION_LEAK", "severity": "blocking",
                             "paragraph_index": index,
                             "message": "正文不得包含试图改变操作流程的提示词指令"})
        if _AI_META_PHRASE_RE.search(paragraph):
            findings.append({"code": "STYLE_META_PHRASE_LEAK", "severity": "blocking",
                             "paragraph_index": index,
                             "message": "正文不得出现裸露 AI 待补充元话术"})
        if RAW_MARKDOWN_PIPE_RE.search(paragraph):
            findings.append({"code": "RAW_MARKDOWN_PIPE_LEAK", "severity": "blocking",
                             "paragraph_index": index,
                             "message": "正文不得出现原始 Markdown 管道符行"})
        if INTERNAL_ID_RE.search(paragraph):
            findings.append({"code": "INTERNAL_ID_OR_PLACEHOLDER_LEAK", "severity": "blocking",
                             "paragraph_index": index,
                             "message": "正文不得出现内部编号或示例邮箱"})
        if _INTERNAL_META_RE.search(paragraph):
            findings.append({"code": "INTERNAL_ORCHESTRATION_META_LEAK", "severity": "blocking",
                             "paragraph_index": index,
                             "message": "正文不得出现内部编排元语或模板标签"})
        if not _clause_source_quote and _BROKEN_PUNCT_RE.search(paragraph):
            findings.append({"code": "BROKEN_CN_PUNCTUATION", "severity": "blocking",
                             "paragraph_index": index,
                             "message": "正文存在残破中文标点，请修复后再写入"})
        if ((kind == "paragraph" and _PLACEHOLDER_ONLY_RE.fullmatch(paragraph.strip()))
                or (kind == "table_cell"
                    and _SUPPLEMENT_ONLY_RE.fullmatch(paragraph.strip()))):
            findings.append({"code": "STANDALONE_PLACEHOLDER_CELL_OR_PARA",
                             "severity": "blocking", "paragraph_index": index,
                             "message": "禁止整段或整格纯占位文本，请写入实质响应骨架或具名待决引用"})
        folded_paragraph = paragraph.casefold()
        if any(str(term).casefold() in folded_paragraph for term in denylist_terms):
            findings.append({"code": "DESENSITIZE_ENTITY_LEAK", "severity": "blocking",
                             "paragraph_index": index,
                             "message": "正文出现具体客户/单位实名，请改用角色称谓"})
        elif static_scanner.scan_text(paragraph).findings:
            findings.append({"code": "DESENSITIZE_ENTITY_LEAK", "severity": "blocking",
                             "paragraph_index": index,
                             "message": "正文出现敏感个人信息或业务标识，请脱敏后再写入"})
        if kind != "paragraph":
            continue
        if writing_mode in {"standard_prose", "commercial_draft"}:
            if not SUBJECT_OK_RE.search(paragraph) and SUBJECTLESS_VERB_RE.search(paragraph.strip()):
                findings.append({"code": "MISSING_FULFILLMENT_SUBJECT", "severity": "warning",
                                 "paragraph_index": index, "paragraph": index + 1,
                                 "block_id": block_id, "message": "自然段缺少明确履约主语",
                                 "user_message": f"第{index + 1}段缺少明确履约主语，建议补充“我方”等主体；已保留原文。"})
            bracket_text = _strip_allowed_brackets(paragraph, allowed_quotes)
            style_match = (LIST_LINE_RE.search(paragraph)
                           or PSEUDO_ORDINAL_RE.search(paragraph)
                           or BRACKET_RE.search(bracket_text))
            if style_match:
                term = style_match.group(0).strip()
                findings.append(_style_suggestion(
                    index, block_id, paragraph, term, code="STYLE_STRUCTURE_VIOLATION",
                    risk="排版风格提醒",
                    advice="已保留原文；如果招标文件未强制自然段格式，可自行决定是否调整分点、段内序数或括号。"))
        if (writing_mode == "clause_by_clause" and not _clause_source_quote
                and re.match(r"^\s*[A-Z]\s*\+\s*\d", paragraph)):
            findings.append(_style_suggestion(
                index, block_id, paragraph, paragraph.strip()[:20],
                code="COMMERCIAL_SCHEDULE_PREFIX_INVALID",
                risk="计时前缀风格提醒",
                advice="建议统一为 T+N 计时写法，已保留原文。"))
    if writing_mode == "commercial_draft":
        joined_text = "\n".join(item[2] for item in entries)
        if T_SCHEDULE_RE.search(joined_text) and not T_ORIGIN_RE.search(joined_text):
            findings.append({"code": "COMMERCIAL_SCHEDULE_T_ORIGIN_UNDEFINED",
                             "severity": "warning", "paragraph_index": None,
                             "message": "T+N 首次出现建议声明统一 T 起算点",
                             "user_message": "正文出现 T+N 计时但未说明起算点，建议补充统一 T 起算点；已保留原文。"})
        if NON_T_SCHEDULE_RE.search(joined_text):
            findings.append({"code": "COMMERCIAL_SCHEDULE_PREFIX_INVALID",
                             "severity": "warning", "paragraph_index": None,
                             "message": "建议统一使用 T+N 计时前缀",
                             "user_message": "正文混用了非 T+N 计时前缀，建议统一为 T+N；已保留原文。"})
    warnings = [item for item in findings if item.get("severity") == "warning"]
    return {"blocking_count": sum(item["severity"] == "blocking" for item in findings),
            "warning_count": len(warnings),
            "findings": findings, "suggestions": warnings}

def drift_guard(original: str, rewritten: str) -> dict[str, Any]:
    def norm_unit(unit: str) -> str:
        unit = (unit or "").lower()
        return "月" if unit == "个月" else unit

    def nums(text: str):
        return [(m.group(1).replace(",", ""), norm_unit(m.group(2) or "")) for m in _NUM_UNIT.finditer(text)]

    old_nums, new_nums = nums(original), nums(rewritten)
    old_numbers = sorted(number for number, _unit in old_nums)
    new_numbers = sorted(number for number, _unit in new_nums)
    numeric = old_numbers != new_numbers
    old_units = sorted(unit for _number, unit in old_nums if unit)
    new_units = sorted(unit for _number, unit in new_nums if unit)
    unit_changed = (not numeric) and old_units != new_units
    old_dead, new_dead = sorted(_DEADLINE.findall(original)), sorted(_DEADLINE.findall(rewritten))
    deadline = old_dead != new_dead
    old_subject = {key: len(pattern.findall(original)) for key, pattern in _SUBJECT.items()}
    new_subject = {key: len(pattern.findall(rewritten)) for key, pattern in _SUBJECT.items()}
    escalated = (old_subject["vendor"] == 0 and new_subject["vendor"] > 0) or \
                (new_subject["vendor"] > old_subject["vendor"]) or \
                (old_subject["tenderer"] > 0 and new_subject["tenderer"] == 0)

    def _fmt_nums(items: list[tuple[str, str]]) -> str:
        return "、".join(f"{number}{unit}" for number, unit in items) if items else "无"

    def _fmt_list(items: list[str]) -> str:
        return "、".join(items) if items else "无"

    details = []
    if numeric:
        details.append(f"数值发生变化：{_fmt_nums(old_nums)} → {_fmt_nums(new_nums)}")
    if unit_changed:
        details.append(f"数值单位发生变化：{_fmt_list(old_units)} → {_fmt_list(new_units)}")
    if deadline:
        details.append(f"期限节点发生变化：{_fmt_list(old_dead)} → {_fmt_list(new_dead)}")
    if escalated:
        details.append("责任主体可能发生升格或转移，请人工拍板确认")
    return {"numeric_changed": numeric, "unit_changed": unit_changed,
            "deadline_changed": deadline, "subject_escalated": escalated,
            "requires_human_confirm": bool(details), "drift_details": details}

def _table_to_blocks(table: _DraftTable, table_seq: int, *,
                     deny_terms: Sequence[str] = ()) -> list[dict[str, Any]]:
    return _table_cells_to_blocks(table.title, table.headers, table.rows, table_seq,
                                  deny_terms=deny_terms)

def lint_text(text: str) -> dict[str, Any]:
    return lint_chapter_text(text)

