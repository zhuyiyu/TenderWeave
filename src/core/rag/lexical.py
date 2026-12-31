"""Domain-aware lexical tokenizer for bidding documents (Chinese + models/clauses/units)."""

from __future__ import annotations

import re
from collections import Counter

from core.storage.text import normalize_for_match

_CODE_AND_UNIT_RE = re.compile(
    r"[a-z0-9]+(?:[./_-][a-z0-9]+)*%?"
)
_CLAUSE_RE = re.compile(r"第[0-9一二三四五六七八九十百千万]+(?:\.[0-9]+)*[章节条款项]")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_SPLIT_RE = re.compile(r"\s+")


def _cjk_ngrams(run: str, *, include_unigrams_if_short: bool) -> list[str]:
    tokens: list[str] = []
    n = len(run)
    if n == 1:
        if include_unigrams_if_short:
            tokens.append(run)
        return tokens
    if n <= 4:
        tokens.append(run)
    for size in (2, 3):
        if n >= size:
            for i in range(n - size + 1):
                tokens.append(run[i : i + size])
    return tokens


def tokenize_text(text: str, *, for_query: bool = False) -> list[str]:
    """Extract normalized bidding tokens: model codes, clauses, units, and CJK n-grams."""
    if not text or not text.strip():
        return []
    tokens: list[str] = []
    for piece in _SPLIT_RE.split(text.strip()):
        norm = normalize_for_match(piece)
        if not norm:
            continue
        for match in _CLAUSE_RE.finditer(norm):
            tokens.append(match.group(0))
        for match in _CODE_AND_UNIT_RE.finditer(norm):
            tok = match.group(0).strip("./_-")
            if tok:
                tokens.append(tok)
        for match in _CJK_RUN_RE.finditer(norm):
            tokens.extend(
                _cjk_ngrams(
                    match.group(0),
                    include_unigrams_if_short=for_query or len(match.group(0)) == 1,
                )
            )
    return tokens


def term_frequencies(text: str) -> dict[str, int]:
    """Return per-chunk term frequency map for scoped BM25 indexing."""
    return dict(Counter(tokenize_text(text, for_query=False)))


def _expand_query_terms(raw_terms: list[str], query: str, *,
                          custom_json: str | dict | None = None) -> list[str]:
    """Deterministic zero-LLM ICT synonym/unit expansion, capped at +8 terms."""
    from core.rag.synonyms import query_synonym_expansions
    return query_synonym_expansions(query, raw_terms, custom_json=custom_json)


def query_terms(query: str, *, synonyms_json: str | dict | None = None) -> tuple[list[str], list[str]]:
    """Return (indexed_tokens, normalized_raw_terms) for lexical matching + short-term expansion."""
    if not query or not query.strip():
        return [], []
    raw_terms = [nt for piece in _SPLIT_RE.split(query.strip()) if (nt := normalize_for_match(piece))]
    raw_terms = list(dict.fromkeys(raw_terms))
    for extra in _expand_query_terms(raw_terms, query, custom_json=synonyms_json):
        if extra not in raw_terms:
            raw_terms.append(extra)
    tokens = list(dict.fromkeys(tokenize_text(query, for_query=True)))
    for extra in raw_terms:
        for token in tokenize_text(extra, for_query=True):
            if token not in tokens:
                tokens.append(token)
    return tokens, raw_terms
