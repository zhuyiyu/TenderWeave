"""Vendor visual OCR evidence budgets and verification timeout settings."""

from __future__ import annotations

from typing import Any
from xml.sax.saxutils import escape


def _vendor_verify_deadline_seconds() -> float:
    import os

    raw = (os.environ.get("GAW_VENDOR_VERIFY_TIMEOUT_SECONDS") or "").strip()
    try:
        value = float(raw) if raw else 120.0
    except ValueError:
        value = 120.0
    return max(60.0, min(240.0, value))


MAX_VISUAL_OCR_CHARS = 4000


def _escaped_len(text: str) -> int:
    """Return length after xml.sax.saxutils.escape for XML payload budgeting."""
    return len(escape(text))


def _min_escaped_char_len(text: str) -> int:
    """Return escaped length required to preserve the first non-whitespace char."""
    for idx, ch in enumerate(text):
        if not ch.isspace():
            return _escaped_len(text[: idx + 1])
    return 0


def _truncate_to_escaped_budget(text: str, max_escaped: int) -> str:
    """Truncate raw text on character boundaries so escape(snippet) fits max_escaped."""
    if max_escaped <= 0 or not text:
        return ""
    if _escaped_len(text) <= max_escaped:
        return text.strip()
    total = 0
    end = 0
    for idx, ch in enumerate(text):
        ch_len = 5 if ch == "&" else 4 if ch in "<>" else 1
        if total + ch_len > max_escaped:
            break
        total += ch_len
        end = idx + 1
    return text[:end].strip()


def _allocate_visual_page_budgets(pages: list[int], page_bodies: dict[int, str], budget: int) -> dict[int, int] | None:
    """Water-fill XML-escaped character budgets across pages so short pages keep full text."""
    if not pages:
        return {}
    prefixes = {page: f"[视觉OCR 第{page}页] " for page in pages}
    sep_cost = len(pages) - 1
    min_needed = {page: _min_escaped_char_len(page_bodies[page]) for page in pages}
    if any(min_needed[p] <= 0 for p in pages):
        return None
    body_budget = budget - sep_cost - sum(_escaped_len(prefixes[p]) for p in pages)
    if body_budget < sum(min_needed.values()):
        return None
    escaped_totals = {page: _escaped_len(page_bodies[page]) for page in pages}
    remaining = set(pages)
    left = body_budget
    allocs: dict[int, int] = {}
    while remaining:
        fair = left // len(remaining)
        settled = [page for page in remaining if escaped_totals[page] <= fair]
        if not settled:
            base, rem = divmod(left, len(remaining))
            for idx, page in enumerate(p for p in pages if p in remaining):
                allocs[page] = min(escaped_totals[page], base + (1 if idx < rem else 0))
            break
        for page in settled:
            allocs[page] = escaped_totals[page]
            left -= allocs[page]
            remaining.remove(page)
    if any(allocs.get(page, 0) < min_needed[page] for page in pages):
        return None
    return allocs


def _fit_optional_snippets(optional_pages: list[int], page_bodies: dict[int, str], budget: int) -> dict[int, str]:
    """Fit as many leading optional pages as possible inside remaining escaped budget."""
    trimmed = list(optional_pages)
    opt_allocs = _allocate_visual_page_budgets(trimmed, page_bodies, budget)
    while trimmed and opt_allocs is None:
        trimmed.pop()
        opt_allocs = _allocate_visual_page_budgets(trimmed, page_bodies, budget) if trimmed else None
    if not opt_allocs:
        return {}
    snippets: dict[int, str] = {}
    for page in trimmed:
        snippet = _truncate_to_escaped_budget(page_bodies[page], opt_allocs[page])
        if snippet:
            snippets[page] = snippet
    return snippets


def _visual_ocr_evidence(state: dict[str, Any] | None) -> str:
    if not isinstance(state, dict) or state.get("needs_manual_review"):
        return ""
    visual = state.get("visual") or {}
    sent_pages = set(visual.get("page_refs") or []) if isinstance(visual, dict) else set()
    raw_scanned = visual.get("scanned_pages") if isinstance(visual, dict) else None
    scanned_pages: list[int] = []
    if isinstance(raw_scanned, list):
        for page in raw_scanned:
            if type(page) is int and page not in scanned_pages:
                scanned_pages.append(page)
    page_excerpts: dict[int, list[str]] = {}
    page_order: list[int] = []
    for fact in state.get("verified_facts") or []:
        if not isinstance(fact, dict):
            continue
        page = fact.get("page_ref")
        excerpt = str(fact.get("source_excerpt") or fact.get("observed_value") or "").strip()
        if type(page) is not int or page not in sent_pages or not excerpt:
            continue
        if page not in page_excerpts:
            page_excerpts[page] = []
            page_order.append(page)
        if excerpt not in page_excerpts[page]:
            page_excerpts[page].append(excerpt)
    if scanned_pages and any(page not in sent_pages or page not in page_excerpts for page in scanned_pages):
        return ""
    if not page_order:
        return ""
    page_bodies = {page: "；".join(excerpts) for page, excerpts in page_excerpts.items()}
    scanned_set = set(scanned_pages)
    optional_pages = [page for page in page_order if page not in scanned_set]
    snippets: dict[int, str] = {}
    if scanned_pages:
        req_allocs = _allocate_visual_page_budgets(scanned_pages, page_bodies, MAX_VISUAL_OCR_CHARS)
        if req_allocs is None:
            return ""
        for page in scanned_pages:
            snippet = _truncate_to_escaped_budget(page_bodies[page], req_allocs[page])
            if not snippet:
                return ""
            snippets[page] = snippet
        req_used = sum(_escaped_len(f"[视觉OCR 第{p}页] {snippets[p]}") for p in scanned_pages) + max(
            0, len(scanned_pages) - 1
        )
        spare = MAX_VISUAL_OCR_CHARS - req_used
        if optional_pages and spare > 1:
            snippets.update(_fit_optional_snippets(optional_pages, page_bodies, spare - 1))
    else:
        snippets = _fit_optional_snippets(optional_pages, page_bodies, MAX_VISUAL_OCR_CHARS)
        if not snippets:
            return ""
    lines: list[str] = []
    for page in scanned_pages + [p for p in optional_pages if p in snippets]:
        snippet = snippets.get(page, "")
        if not snippet:
            if page in scanned_set:
                return ""
            continue
        lines.append(f"[视觉OCR 第{page}页] {snippet}")
    output = "\n".join(lines)
    if _escaped_len(output) > MAX_VISUAL_OCR_CHARS:
        return ""
    for page in scanned_pages:
        marker = f"[视觉OCR 第{page}页] "
        matched_line = next((line for line in lines if line.startswith(marker)), None)
        if matched_line is None or not matched_line[len(marker) :].strip():
            return ""
    return output


def _visual_ocr_evidence_long(state: dict[str, Any] | None) -> str:
    """V1.6: no 24-page/4000-char cap for long scanned vendor bundles."""
    if not isinstance(state, dict) or state.get("needs_manual_review"):
        return ""
    visual = state.get("visual") or {}
    page_refs = list(visual.get("page_refs") or [])
    excerpts: dict[int, list[str]] = {}
    for fact in state.get("verified_facts") or []:
        if not isinstance(fact, dict):
            continue
        page = fact.get("page_ref")
        excerpt = str(fact.get("source_excerpt") or fact.get("observed_value") or "").strip()
        if type(page) is int and excerpt:
            excerpts.setdefault(page, []).append(excerpt)
    lines = [
        f"[视觉OCR 第{p}页] " + "；".join(dict.fromkeys(excerpts.get(p, []))) for p in page_refs if excerpts.get(p)
    ]
    return "\n".join(lines)
