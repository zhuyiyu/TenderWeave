from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Sequence
from typing import Any
from core.errors import ScopeDeniedError
from core.models import ActorContext, Scope
from core.services.workbench.repository import json_dump
from .schemas import (
    BRACKET_RE,
    _COMMERCIAL_EXCLUDE_RE,
    _COMMERCIAL_INTENT_RE,
    _DraftParagraph,
    _INTERNAL_CODE_ALL_RE,
    _LEGAL_BRACKET_RE,
    _NUM_UNIT,
    _PIPE_SEP_RE,
    _PROCEDURAL_SECTION_RE,
    _TECHNICAL_KEEP_RE,
    _TEMPLATE_GAP_MARKER_RE,
    _TICKET_PHRASE_RULES,
)
from .schemas import _pkg_attr


def _wrap_untrusted_data(tag: str, text: str) -> str:
    from xml.sax.saxutils import escape

    safe_tag = re.sub(r"[^A-Za-z0-9_]", "", str(tag or "DATA")) or "DATA"
    return f'<{safe_tag} data-untrusted="true">{escape(str(text or ""))}</{safe_tag}>'


def _minimal_evidence_ids(batch_ids: set[str], facts: Sequence[Any], deviation_evidence: Sequence[Any]) -> list[str]:
    candidates: set[str] = {str(item) for item in batch_ids if str(item).strip()}
    for fact in facts:
        if not isinstance(fact, dict) and not hasattr(fact, "get"):
            continue
        req = str(fact.get("requirement_id") or fact.get("req_id") or "")
        if req and req not in batch_ids:
            continue
        for key in ("fact_id", "id", "requirement_id", "req_id", "source_doc_id", "sha256"):
            value = str(fact.get(key) or "").strip()
            if value:
                candidates.add(value)
    for dev in deviation_evidence:
        if not isinstance(dev, dict) and not hasattr(dev, "get"):
            continue
        req = str(dev.get("req_id") or "")
        if req and req not in batch_ids:
            continue
        for key in ("row_id", "req_id", "requirement_id"):
            value = str(dev.get(key) or "").strip()
            if value:
                candidates.add(value)
    clean = sorted({item[:128] for item in candidates if item and len(item) <= 128})
    return clean[:200]


def _prepare_sanitized_repair_message(payload: Any, *, terms: Sequence[str], env_active: bool) -> str:
    def clean(value: Any) -> Any:
        if isinstance(value, str):
            try:
                return _sanitize_draft_quote(value, terms)
            except ScopeDeniedError as exc:
                if getattr(exc, "code", "") == "DESENSITIZE_RESIDUAL_VIOLATION":
                    raise ScopeDeniedError("修复请求脱敏复扫未通过", code="DRAFT_REPAIR_DESENSITIZE_BLOCKED") from exc
                raise
        if isinstance(value, list):
            return [clean(item) for item in value]
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items()}
        return value

    serialized = json_dump(clean(payload))
    if env_active or terms:
        from core.security.desensitize import DesensitizationScanner

        scanner = DesensitizationScanner(denylist=[str(item) for item in terms])
        report = scanner.scan_text(serialized)
        if report.findings:
            raise ScopeDeniedError(
                "修复请求脱敏复扫未通过",
                code="DRAFT_REPAIR_DESENSITIZE_BLOCKED",
                details={"hits": len(report.findings)},
            )
    return serialized


def _read_draft_denylist() -> tuple[tuple[str, ...], bool]:
    from core.security.desensitize import load_env_export_denylist

    return load_env_export_denylist()


def _load_draft_denylist_terms() -> tuple[str, ...]:
    return _pkg_attr("_read_draft_denylist")()[0]


def _draft_denylist_unsafe() -> bool:
    return _pkg_attr("_read_draft_denylist")()[1]


def _replace_terms_with_role(text: str, terms: Sequence[str]) -> str:
    cleaned = text
    for term in terms:
        cleaned = cleaned.replace(term, "采购人")
    return cleaned


def _sanitize_draft_quote(text: str, denylist: Sequence[str]) -> str:
    import os
    from core.security.desensitize import sanitize_bench_export_text

    terms = [str(item) for item in denylist if str(item).strip()]
    env_active = bool((os.environ.get("GAW_DRAFT_DESENSITIZE_DENYLIST") or "").strip())
    if not terms and not env_active:
        return text
    return sanitize_bench_export_text(text, terms=terms, force=bool(terms) and not env_active)


def _outbound_desens_active(denylist: Sequence[str]) -> bool:
    return bool([str(item) for item in denylist if str(item).strip()]) or bool(
        (os.environ.get("GAW_DRAFT_DESENSITIZE_DENYLIST") or "").strip()
    )


def _assert_outbound_messages_safe(messages: Sequence[Any], denylist: Sequence[str]) -> None:
    """Fail closed when a final model message still carries protected text."""
    if not _outbound_desens_active(denylist):
        return
    combined = "\n".join(str(getattr(item, "content", item) or "") for item in messages)
    folded = combined.casefold()
    for term in denylist:
        value = str(term or "").strip()
        if value and value.casefold() in folded:
            raise ScopeDeniedError(
                "出站模型消息脱敏预检未通过",
                code="DRAFT_OUTBOUND_DESENSITIZE_BLOCKED",
                details={"stage": "outbound", "hits": 1},
            )
    from core.security.desensitize import DesensitizationScanner

    report = DesensitizationScanner(denylist=[str(item) for item in denylist if str(item).strip()]).scan_text(combined)
    if report.findings:
        raise ScopeDeniedError(
            "出站模型消息脱敏预检未通过",
            code="DRAFT_OUTBOUND_DESENSITIZE_BLOCKED",
            details={"stage": "outbound", "hits": len(report.findings)},
        )


def _sanitized_prompt_block(prompt_bundle: Any, denylist: Sequence[str]) -> str:
    """Rebuild the two override blocks without slicing escaped XML tags."""
    from xml.sax.saxutils import escape
    from core.services.writing_prompts import BLOCK_LIMIT_BYTES

    global_text = _sanitize_draft_quote(str(getattr(prompt_bundle, "global_text", "") or ""), denylist)
    request_text = _sanitize_draft_quote(str(getattr(prompt_bundle, "request_text", "") or ""), denylist)
    parts: list[str] = []
    if global_text:
        parts.append('<USER_WRITING_PROMPT scope="global">' + escape(global_text) + "</USER_WRITING_PROMPT>")
    if request_text:
        parts.append('<USER_WRITING_PROMPT scope="request">' + escape(request_text) + "</USER_WRITING_PROMPT>")
    joined = "\n".join(parts)
    if len(joined.encode("utf-8")) > BLOCK_LIMIT_BYTES:
        raise ScopeDeniedError("写作提示词覆盖块超过安全上限", code="PROMPT_CONTEXT_LIMIT")
    return joined


def _refresh_body_link_hashes(blocks: Sequence[dict[str, Any]], body_links: Sequence[dict[str, Any]]) -> None:
    by_id = {str(block.get("block_id")): block for block in blocks}
    for link in body_links:
        block = by_id.get(str(link.get("block_id")))
        if block is not None:
            link["text_sha256"] = hashlib.sha256(str(block.get("text") or "").encode("utf-8")).hexdigest()


def _normalize_batch_citations(
    paragraphs: Sequence[_DraftParagraph], batch_rows: Sequence[Any]
) -> list[_DraftParagraph]:
    labels: dict[str, set[str]] = {}
    for row in batch_rows:
        req_id = str(row["req_id"])
        mapping = row.keys() if hasattr(row, "keys") else ()
        for key in ("clause_label", "title"):
            if key not in mapping:
                continue
            value = str(row[key] or "").strip()
            if value:
                labels.setdefault(value, set()).add(req_id)
    unique = {label: next(iter(ids)) for label, ids in labels.items() if len(ids) == 1}
    normalized: list[_DraftParagraph] = []
    for paragraph in paragraphs:
        cited: list[str] = []
        for raw in paragraph.cited_req_ids:
            value = str(raw or "").strip()
            if not value:
                continue
            mapped = value if value in {str(row["req_id"]) for row in batch_rows} else unique.get(value, value)
            if mapped not in cited:
                cited.append(mapped)
        normalized.append(
            _DraftParagraph(
                text=paragraph.text,
                cited_req_ids=cited,
                evidence_refs=list(dict.fromkeys(paragraph.evidence_refs)),
            )
        )
    return normalized


def _desens_prompt_suffix() -> str:
    import os

    if not (os.environ.get("GAW_DRAFT_DESENSITIZE_DENYLIST") or "").strip():
        return ""
    return "涉及具体客户/单位名称时统一使用“采购人”“招标人”“本项目建设单位”等角色称谓，不得写入真实单位或客户实名。"


def _extract_quote_bracket_spans(allowed_quotes: Sequence[str]) -> frozenset[str]:
    spans: set[str] = set()
    for quote in allowed_quotes:
        for match in BRACKET_RE.finditer(str(quote or "")):
            span = match.group(0)
            if len(span) <= 32 and "\n" not in span and "；" not in span and ";" not in span:
                spans.add(span)
    return frozenset(spans)


def _strip_allowed_brackets(paragraph: str, allowed_quotes: Sequence[str] = ()) -> str:
    cleaned = re.sub(r"[（(]\s*T\s*[)）]", lambda m: " " * len(m.group(0)), paragraph)
    cleaned = _LEGAL_BRACKET_RE.sub(lambda m: " " * len(m.group(0)), cleaned)
    allowed = _extract_quote_bracket_spans(allowed_quotes)
    if allowed:
        cleaned = BRACKET_RE.sub(
            lambda m: " " * len(m.group(0)) if m.group(0) in allowed else m.group(0),
            cleaned,
        )
    return cleaned


def _content_numbers(text: str) -> list[str]:
    masked = re.sub(
        r"(?<![A-Za-z0-9_])(?:REQ|MOD|DEV|BLK|ART|ASM|TSK|LOG|EVD)-[A-Za-z0-9_]{2,}(?![A-Za-z0-9_])",
        "",
        str(text or ""),
    )
    return [re.sub(r"\s+", "", item.group(0)) for item in _NUM_UNIT.finditer(masked)]


def _strip_unmatched_open_parens(text: str) -> str:
    """Remove only truly unmatched opening parens while preserving nested pairs."""
    pairs = {"（": "）", "(": ")"}
    closers = {"）": "（", ")": "("}
    stack: list[tuple[int, str]] = []
    for idx, ch in enumerate(text):
        if ch in pairs:
            stack.append((idx, ch))
        elif ch in closers:
            want = closers[ch]
            for pos in range(len(stack) - 1, -1, -1):
                if stack[pos][1] == want:
                    del stack[pos]
                    break
    if not stack:
        return text
    drop = {idx for idx, _ch in stack}
    return "".join(ch for idx, ch in enumerate(text) if idx not in drop)


def _heal_broken_chinese_punctuation(text: str) -> str:
    value = str(text or "")
    # Remove empty-reference shells left after stripping internal codes (REQ-/GAP-/etc.).
    value = re.sub(
        r"(?:该响应|本响应|该条|本条|该项|本项|上述响应|相关内容)?\s*(?:与|和|及|以及|针对|围绕|对照|按照|依据)\s*[、，,；;]+\s*(?:对应|相对应|相关联|保持一致|一致|匹配|相符)?(?=[。！？；;]|$)",
        "",
        value,
    )
    value = re.sub(r"(?:与|和|及|以及)\s*[、，,]+\s*(?=对应|相对应|一致|匹配|相符|相关)", "", value)
    value = re.sub(r"(?:以及|及|和|与)\s*[、，,]+(?=[。！？；;\s]|$)", "", value)
    value = re.sub(r"(?<=[。！？；;\n])\s*(?:对应|相对应)(?=[。！？；;]|$)[。！？]?\s*", "", value)
    value = re.sub(r"（[、，,；;。．]+", "（", value)
    value = re.sub(r"[、，,；;]+）", "）", value)
    value = re.sub(r"[。！？；][、，,]+", lambda m: m.group(0)[0], value)
    value = re.sub(r"[，,][、]+|[、]+[，,]", "，", value)
    value = re.sub(r"、。", "。", value)
    value = re.sub(r"[、]{2,}", "、", value)
    value = re.sub(r"[。]{2,}", "。", value)
    value = re.sub(r"(?<=[按依根照据就对能])\s*[、，]\s*(?=[载规约明要所列述的])", "", value)
    value = re.sub(r"(第[一二三四五六七八九十百\d]+[章节条款])\s*、\s*(?=[关于所列载明要求规定])", r"\1", value)
    value = re.sub(r"（\s*）|\(\s*\)|【\s*】", "", value)
    value = re.sub(r"[（(]\s*$", "", value)
    value = _strip_unmatched_open_parens(value)
    value = re.sub(r"(?m)^[、，,；;。]+\s*", "", value)
    value = re.sub(r"[、，,]{2,}", "、", value)
    value = re.sub(r"\s{2,}", " ", value)
    return value.strip()


def is_procedural_requirement(title: str, text: str, domain: str | None = None) -> bool:
    title_text = str(title or "")
    body_text = str(text or "")
    if _tender_quant_anchors([{"title": title_text, "source_quote": body_text}]):
        return False
    if _TECHNICAL_KEEP_RE.search(f"{title_text} {body_text}"):
        return False
    return bool(_PROCEDURAL_SECTION_RE.search(f"{title_text} {body_text}"))


def _select_clause_requirements(rows: Sequence[Any], cap: int) -> list[Any]:
    def field(row: Any, key: str) -> Any:
        try:
            keys = row.keys() if hasattr(row, "keys") else ()
            return row[key] if key in keys else ""
        except Exception:
            return ""

    def is_proc(row: Any) -> bool:
        return is_procedural_requirement(
            str(field(row, "title") or ""),
            str(field(row, "source_quote") or ""),
            str(field(row, "requirement_domain") or "") or None,
        )

    nonproc = [row for row in rows if not is_proc(row)]
    proc = [row for row in rows if is_proc(row)]
    core_domains = {"technical", "architecture", "security", "performance", "hardware", "software"}
    rank = {"star_disqualify": 0, "triangle_key": 1, "important": 1, "scoring": 2, "normal": 3, "minor": 4}

    def tier1(row: Any) -> bool:
        level = str(field(row, "requirement_level") or "")
        domain = str(field(row, "requirement_domain") or "")
        return (
            level in {"star_disqualify", "triangle_key", "scoring", "important"}
            or bool(_tender_quant_anchors([{"title": field(row, "title"), "source_quote": field(row, "source_quote")}]))
            or domain in core_domains
        )

    first = [row for row in nonproc if tier1(row)]
    second = [row for row in nonproc if not tier1(row)]
    first.sort(
        key=lambda r: (
            rank.get(str(field(r, "requirement_level") or ""), 5),
            int(field(r, "source_order") or 999999999),
            str(field(r, "req_id")),
        )
    )
    second.sort(key=lambda r: (int(field(r, "source_order") or 999999999), str(field(r, "req_id"))))
    selected = [*first, *second][:cap]
    if len(nonproc) < 5:
        selected.extend(proc[: max(0, min(2, cap - len(selected)))])
    return selected


def _select_chapter_reqs(reqs: Sequence[Any], requested_mode: str, cap: int) -> list[Any]:
    rows = list(reqs)
    if requested_mode == "clause_by_clause":
        return _select_clause_requirements(rows, cap)

    def _field(row: Any, key: str) -> Any:
        try:
            keys = row.keys() if hasattr(row, "keys") else ()
            return row[key] if key in keys else ""
        except Exception:
            return ""

    nonproc = [
        row
        for row in rows
        if not is_procedural_requirement(
            str(_field(row, "title") or ""),
            str(_field(row, "source_quote") or ""),
            str(_field(row, "requirement_domain") or "") or None,
        )
    ]
    if nonproc:
        rows = nonproc
    if len(rows) <= cap:
        return rows
    _rank = {"star_disqualify": 0, "triangle_key": 1, "important": 1, "scoring": 2, "normal": 3, "minor": 4}
    return sorted(
        rows,
        key=lambda row: (
            _rank.get(str(row["requirement_level"] or ""), 5),
            int(row["source_order"] or 999999999),
            str(row["req_id"]),
        ),
    )[:cap]


def _materialize_chapter_gaps(
    service: Any,
    scope: Scope,
    actor: ActorContext,
    module_id: str,
    blocks: list[dict[str, Any]],
    body_links: list[dict[str, Any]],
    operation_key: str,
) -> list[dict[str, Any]]:
    if not any(
        (
            "{{GAP:" in str(block.get("text") or "")
            or "GAP-" in str(block.get("text") or "")
            or "【待补充" in str(block.get("text") or "")
        )
        for block in blocks
    ):
        return blocks
    updated = service.core.workbench.gaps.materialize_markers(
        scope, actor, module_id, blocks, operation_key=operation_key
    )
    _refresh_body_link_hashes(updated, body_links)
    return updated


def _resolve_writing_mode_intent(requested_mode: str, title: str, meta: dict[str, Any]) -> str:
    if requested_mode != "commercial_draft":
        return requested_mode
    if str(meta.get("template_kind") or "") == "commercial":
        return requested_mode
    value = str(title or "")
    if _COMMERCIAL_EXCLUDE_RE.search(value):
        return "standard_prose"
    if _COMMERCIAL_INTENT_RE.search(value):
        return requested_mode
    return "standard_prose" if value.strip() else requested_mode


def _clean_pipe_row_text(text: str) -> str:
    old = str(text or "")
    lines = old.splitlines()
    if not any(line.strip().startswith("|") or line.count("|") >= 3 for line in lines):
        return old
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("|") or stripped.count("|") >= 3:
            if _PIPE_SEP_RE.fullmatch(stripped):
                continue
            cells = [cell.strip() for cell in stripped.strip("|").split("|") if cell.strip()]
            if cells:
                out.append("；".join(cells))
        else:
            out.append(stripped)
    return "\n".join(out)


def _strip_internal_ids_from_text(text: str) -> str:
    original = str(text or "")
    before_numbers = _content_numbers(original)
    value = original
    id_class = r"[A-Za-z0-9_]{2,}"
    # Step 1: remove bracketed internal references together with their brackets.
    value = re.sub(
        r"[（(]\s*(?:对应|参见|详见|依据|见)?\s*(?:招标条款)?第?\s*"
        r"(?<![A-Za-z0-9_])(?:REQ|MOD|DEV|BLK|ART|ASM|TSK|LOG|EVD)-" + id_class + r"(?![A-Za-z0-9_])\s*[)）]",
        "",
        value,
    )
    value = re.sub(
        r"(?:对应|参见|详见|依据|见)?\s*(?:招标条款)?第?\s*[（(]?"
        r"(?<![A-Za-z0-9_])(?:REQ|MOD|DEV|BLK|ART|ASM|TSK|LOG|EVD)-" + id_class + r"(?![A-Za-z0-9_])[)）]?\s*条?",
        "",
        value,
    )
    value = re.sub(
        r"(?<![A-Za-z0-9_])(?:REQ|MOD|DEV|BLK|ART|ASM|TSK|LOG|EVD)-" + id_class + r"(?![A-Za-z0-9_])", "", value
    )
    value = re.sub(r"(?:对应|参见|详见|依据|见)?\s*招标条款第?[\s、，,；;]*条?", "", value)
    value = re.sub(
        r"(?<![A-Za-z0-9_])[\w.+-]+@(?:example|test)\.(?:com|org|net)(?![A-Za-z0-9_])"
        r"|(?<![A-Za-z0-9_])example\.com(?![A-Za-z0-9_])",
        "指定业务邮箱",
        value,
    )
    value = re.sub(r"[（(]\s*[)）]|\(\s*\)|\[\s*\]|【\s*】", "", value)
    value = re.sub(r"^[、，,；;]+|[、，,；;]+$", "", value)
    # Step 2: heal broken Chinese punctuation; numbers must be conserved.
    healed = _heal_broken_chinese_punctuation(value)
    if _content_numbers(healed) == before_numbers:
        return healed.strip()
    return original.strip()


def _external_bracket_clean(text: str, allowed_spans: frozenset[str] = frozenset()) -> str:
    def repl(match: re.Match[str]) -> str:
        span = match.group(0)
        if _LEGAL_BRACKET_RE.fullmatch(span) or span in allowed_spans:
            return span
        inner = span[1:-1].strip()
        return inner

    return BRACKET_RE.sub(repl, text)


def _sanitize_external_prose_blocks(
    blocks: Sequence[dict[str, Any]],
    *,
    writing_mode: str = "standard_prose",
    allowed_quotes: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Clean public-facing prose: no internal codes, ticket tone, brackets or comparators."""
    import copy as _copy

    allowed_spans = _extract_quote_bracket_spans(allowed_quotes)
    quote_set = {str(item).strip() for item in allowed_quotes if str(item).strip()}
    out: list[dict[str, Any]] = []
    for raw in blocks:
        if not isinstance(raw, dict):
            continue
        block = _copy.deepcopy(raw)
        text = str(block.get("text") or "")
        if (
            writing_mode == "clause_by_clause"
            and text.strip() in quote_set
            and str(block.get("kind") or "") != "table_cell"
        ):
            if str(block.get("kind") or "") == "heading":
                continue
            out.append(block)
            continue
        value = text
        value = _TEMPLATE_GAP_MARKER_RE.sub(
            lambda m: f"【待填{re.sub(r'\\s+', '', str(m.group(2) or ''))[:12] or '相关参数'}】", value
        )
        value = re.sub(
            r"待确认\s*[（(]\s*GAP-[A-Za-z0-9xX_-]{1,12}\s*[：:]\s*([^）)]{1,40})[）)]",
            lambda m: f"【待填{re.sub(r'\s+', '', str(m.group(1) or ''))[:12]}】",
            value,
        )
        value = re.sub(
            r"待确认\s*[：:]\s*([^\n，。；]{1,80})",
            lambda m: f"【待填{re.sub(r'\s+', '', str(m.group(1) or ''))[:12]}】",
            value,
        )
        value = re.sub(
            r"待确认\s*[（(]([^）)]{1,40})[）)]",
            lambda m: f"【待填{re.sub(r'\s+', '', str(m.group(1) or ''))[:12]}】",
            value,
        )
        for pattern, replacement in _TICKET_PHRASE_RULES:
            value = pattern.sub(replacement, value)
        value = _INTERNAL_CODE_ALL_RE.sub("", value)
        value = re.sub(r"待确认", "【待填相关信息】", value)
        value = re.sub(r"【待填\s*】", "【待填相关信息】", value)
        # Comparison operators in outward response prose are replaced by affirmative values.
        value = re.sub(r"(?:≥|≤|>=|<=|不低于|不少于|不大于|不超过|大于等于|小于等于)\s*", "", value)
        value = _external_bracket_clean(value, allowed_spans)
        value = value.replace("我方承诺将", "我方").replace("我方将", "我方")
        value = value.replace("我们将", "我方").replace("我司将", "我方")
        value = value.replace("拟提供", "提供")
        value = re.sub(r"[（(]\s*[)）]|\(\s*\)", "", value)
        value = _heal_broken_chinese_punctuation(value)
        value = re.sub(r"\s{2,}", " ", value).strip()
        block["text"] = value
        out.append(block)
    return out


def _placeholder_entries_from_blocks(
    blocks: Sequence[dict[str, Any]],
    *,
    module_id: str = "",
    category: str = "",
    product_group: str = "",
    gap_ids_by_block: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        block_id = str(block.get("block_id") or "")
        text = str(block.get("text") or "")
        counts: dict[str, int] = {}
        for match in re.finditer(r"【待填([^】]{1,12})】", text):
            placeholder_text = match.group(0)
            occurrence = counts.get(placeholder_text, 0)
            counts[placeholder_text] = occurrence + 1
            digest = hashlib.sha1(f"{module_id}|{block_id}|{placeholder_text}|{occurrence}".encode()).hexdigest()[:8]
            entries.append(
                {
                    "placeholder_id": f"PH-{digest.upper()}",
                    "block_id": block_id,
                    "gap_id": (gap_ids_by_block or {}).get(block_id, ""),
                    "category": category or "commercial_commitment",
                    "product_group": product_group or "",
                    "placeholder_text": placeholder_text,
                    "occurrence_index": occurrence,
                    "status": "open",
                    "resolved_text": None,
                    "prev_block_text": None,
                    "resolved_by": None,
                    "resolved_at": None,
                }
            )
    return entries


def _dedup_clause_requirements(
    rows: Sequence[Any],
    *,
    chapter_key: str = "",
) -> list[dict[str, Any]]:
    """Deterministically merge duplicate clause requirements into the most complete row."""
    from difflib import SequenceMatcher
    import hashlib as _hashlib

    def _norm(value: Any) -> str:
        return re.sub(r"[\s\W_]+", "", str(value or ""), flags=re.UNICODE).lower()

    def _rank(row: dict[str, Any]) -> int:
        level = str(row.get("requirement_level") or row.get("importance_level") or "")
        marker = str(row.get("original_marker") or "")
        if level == "star_disqualify" or marker == "★" or "★" in str(row.get("source_quote") or ""):
            return 5
        if level == "triangle_key" or marker in {"▲", "#"} or "▲" in str(row.get("source_quote") or ""):
            return 4
        if level == "scoring":
            return 3
        if level == "normal":
            return 2
        return 1

    out: list[dict[str, Any]] = []
    meta: list[dict[str, Any]] = []
    for raw in rows:
        item = dict(raw) if hasattr(raw, "keys") else dict(raw)
        quote = str(item.get("source_quote") or "")
        norm_quote = _norm(quote)[:240]
        fp = _hashlib.sha1(norm_quote.encode("utf-8")).hexdigest()
        clause_norm = _norm(item.get("clause_label") or "")
        chap = str(chapter_key or item.get("chapter_path") or item.get("source_chapter_path") or "")
        score = (_rank(item), len(quote), len(str(item.get("title") or "")))
        match_idx = None
        for idx, rep in enumerate(out):
            info = meta[idx]
            if info["chapter"] != chap:
                continue
            if fp and info["fp"] == fp:
                match_idx = idx
                break
            if clause_norm and info["clause"] == clause_norm:
                rep_quote = _norm(str(rep.get("source_quote") or ""))[:1000]
                new_quote = _norm(quote)[:1000]
                if rep_quote and new_quote:
                    ratio = SequenceMatcher(None, rep_quote, new_quote).ratio()
                else:
                    ratio = 0.0
                if ratio >= 0.92:
                    match_idx = idx
                    break
        if match_idx is None:
            item["merged_req_ids"] = []
            out.append(item)
            meta.append({"fp": fp, "clause": clause_norm, "chapter": chap, "score": score})
            continue
        rep = out[match_idx]
        info = meta[match_idx]
        rep_id = str(rep.get("req_id") or "")
        new_id = str(item.get("req_id") or "")
        if score > info["score"]:
            merged = list(rep.get("merged_req_ids") or [])
            for rid in [rep_id, *merged]:
                if rid and rid != new_id and rid not in merged:
                    merged.append(rid)
            for rid in item.get("merged_req_ids") or []:
                if rid and rid != new_id and rid not in merged:
                    merged.append(rid)
            item["merged_req_ids"] = merged
            out[match_idx] = item
            meta[match_idx] = {"fp": fp, "clause": clause_norm, "chapter": chap, "score": score}
        else:
            merged = list(rep.get("merged_req_ids") or [])
            if new_id and new_id != rep_id and new_id not in merged:
                merged.append(new_id)
            for rid in item.get("merged_req_ids") or []:
                if rid and rid != rep_id and rid not in merged:
                    merged.append(rid)
            rep["merged_req_ids"] = merged
    return out


def _unwrap_prose_text(text: str) -> str:
    """Extract plain paragraphs from fenced/JSON/truncated model prose."""
    import json as _json

    raw = str(text or "").strip()
    if not raw:
        return ""
    candidate = raw
    fenced = re.match(r"^```(?:json)?\s*(.*?)\s*```$", raw, re.S | re.I)
    if fenced:
        candidate = fenced.group(1).strip()
    parsed: Any = None
    try:
        parsed = _json.loads(candidate)
    except Exception:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("paragraphs"), list):
        values = [
            str(item.get("text") or "")
            for item in parsed["paragraphs"]
            if isinstance(item, dict) and str(item.get("text") or "").strip()
        ]
        if values:
            return "\n".join(values)
    if isinstance(parsed, list):
        values = [str(item.get("text") or "") if isinstance(item, dict) else str(item) for item in parsed]
        values = [item for item in values if item.strip()]
        if values:
            return "\n".join(values)
    # Extract complete "text": "..." values even from truncated JSON.
    extracted: list[str] = []
    for match in re.finditer(r'"text"\s*:\s*("(?:\\.|[^"\\])*")', candidate):
        try:
            value = _json.loads(match.group(1))
        except Exception:
            continue
        if str(value).strip():
            extracted.append(str(value))
    if extracted:
        return "\n".join(extracted)
    lines: list[str] = []
    for line in candidate.splitlines():
        item = line.strip()
        if not item:
            continue
        if re.fullmatch(r"[\[\]{},]+", item):
            continue
        if re.match(
            r'^(?:"paragraphs"|"cited_req_ids"|"evidence_refs"|"sub_heading"|'
            r'"writing_mode"|"tables"|"text"|```json)\s*[:\[]?',
            item,
        ):
            continue
        item = re.sub(r'^"text"\s*:\s*', "", item)
        item = item.strip().strip('",')
        if item and not re.fullmatch(r"[\[\]{},:]+", item):
            lines.append(item)
    return "\n".join(lines)


def _sanitize_clause_source_quote(text: str) -> str:
    """Preserve quantities while replacing non-quantitative R3 phrases."""
    replacements = (
        ("原则上", "一般情形下"),
        ("视情况", "按实际情形"),
        ("尽量", "充分"),
        ("另行商议", "另行书面约定"),
        ("参考历史项目", "结合项目实际"),
        ("将不少于", "不少于"),
        ("将不低于", "不低于"),
        ("将不小于", "不小于"),
        ("将不超过", "不超过"),
        ("我方将", "我方"),
        ("我们将", "我方"),
        ("我司将", "我方"),
        ("我方承诺", "我方"),
        ("我司承诺", "我方"),
        ("我方计划", "我方"),
        ("保证按期", "按计划"),
        ("保证交付", "按期交付"),
        ("保证达到", "达到"),
        ("确保", "保障"),
        ("零事故", "安全运行"),
        ("零故障", "稳定运行"),
        ("零误码", "准确传输"),
        ("零闪断", "持续运行"),
        ("万无一失", "可靠"),
        ("杜绝", "避免"),
        ("完全满足", "满足"),
        ("无条件满足", "满足"),
    )
    value = str(text or "")
    for old, new in replacements:
        value = value.replace(old, new)
    value = re.sub(r"(?i)x{3,}", "待核实", value)
    value = re.sub(r"(?i)\b(?:TBD|TODO)\b", "待核实", value)
    value = re.sub(r"(?<![\u4e00-\u9fff])略(?![\u4e00-\u9fff])", "简要说明", value)
    parts = re.split(r"(【待补充[^】]*】)", value)
    value = "".join(
        part if part.startswith("【待补充") else part.replace("待补充", "待核实").replace("待定", "待核实")
        for part in parts
    )
    return value


def _tender_quant_anchors(rows: Sequence[Any], *, limit: int = 60) -> list[str]:
    """Deterministically extract comparator/number/unit anchors from tender rows."""
    import re as _re

    unit = (
        r"Tbps|Gbps|Mbps|Mpps|TB|GB|MB|km|ms|Hz|dB|m|s|W|V|U|"
        r"万元|小时|分钟|%|‰|℃|年|个月|月|日|天|周|台|套|个|项|人|次|元|"
        r"口|路|核|层|颗|块|条|张"
    )
    pattern = _re.compile(
        r"(?:[≥≤<>]=?|不少于|不低于|不超过|不高于|至少|最多|最小|最大)?\s*"
        r"\d+(?:\.\d+)?\s*(?:" + unit + r")"
        r"|T\s*\+\s*\d+(?:\.\d+)?\s*(?:天|日|工作日|月|个月)"
        r"|\d+(?:\.\d+)?\s*(?:年|个月|天|工作日|小时|分钟)(?:内|以内)?"
    )
    found: list[str] = []
    for row in rows:
        if isinstance(row, dict):
            text = f"{row.get('title') or ''} {row.get('source_quote') or ''}"
        else:
            keys = row.keys() if hasattr(row, "keys") else ()
            title = row["title"] if "title" in keys else ""
            quote = row["source_quote"] if "source_quote" in keys else ""
            text = f"{title or ''} {quote or ''}"
        for match in pattern.finditer(str(text)):
            value = re.sub(r"\s+", "", match.group(0))
            if value and value not in found:
                found.append(value)
                if len(found) >= limit:
                    return found
    return found
