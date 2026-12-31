"""SQLite FTS5 trigram search with the mandated short-term fallback."""

from __future__ import annotations

import base64
import json
import re
import sqlite3

from core.models import Scope, SourceHit, SourceHitPage
from core.storage.text import collapse_ws, normalize_for_match

_TERM_SPLIT = re.compile(r"\s+")


def _quote_fts(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _encode_cursor(score: int, unit_id: int) -> str:
    raw = json.dumps({"s": score, "u": unit_id}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _decode_cursor(cursor: str | None) -> tuple[int, int] | None:
    if not cursor:
        return None
    try:
        raw = base64.urlsafe_b64decode(cursor.encode())
        payload = json.loads(raw)
        return int(payload["s"]), int(payload["u"])
    except Exception:  # malformed cursor behaves as the first page
        return None


def _search_sources_pg(
    conn,
    *,
    scope: Scope,
    terms: list[str],
    source_doc_id: str | None,
    include_history: bool,
    limit: int,
    cursor: str | None,
) -> SourceHitPage:
    where = ["su.project_id = %s", "su.lot_id = %s", "s.ingest_state = 'indexed'"]
    params: list[object] = [scope.project_id, scope.lot_id]
    if source_doc_id:
        where.append("su.source_doc_id = %s")
        params.append(source_doc_id)
    if not include_history:
        where.append(
            "NOT EXISTS (SELECT 1 FROM gaw_business.sources s2 WHERE s2.project_id=s.project_id"
            " AND s2.lot_id=s.lot_id AND s2.supersedes_source_doc_id=s.source_doc_id)"
        )
    for term in terms:
        where.append("strpos(su.search_text, %s) > 0")
        params.append(term)
    sql = f"""
        SELECT su.unit_id, su.source_doc_id, su.page_or_section, su.raw_text, su.search_text,
               s.version, s.version_label, s.source_kind, s.origin_label
        FROM gaw_business.source_units su
        JOIN gaw_business.sources s ON s.project_id=su.project_id AND s.lot_id=su.lot_id
             AND s.source_doc_id=su.source_doc_id
        WHERE {' AND '.join(where)}
    """
    rows = conn.execute(sql, params).fetchall()
    scored: list[tuple[int, SourceHit]] = []
    for row in rows:
        score = sum(1 for term in terms if term in row["search_text"])
        scored.append((score, SourceHit(
            unit_id=row["unit_id"], source_doc_id=row["source_doc_id"],
            version=row["version"], version_label=row["version_label"],
            source_kind=row["source_kind"], page_or_section=row["page_or_section"],
            excerpt=collapse_ws(row["raw_text"])[:240], origin_label=row["origin_label"], score=score,
        )))
    scored.sort(key=lambda pair: (-pair[0], pair[1].unit_id))
    decoded = _decode_cursor(cursor)
    if decoded is not None:
        last_score, last_unit = decoded
        scored = [(s, h) for s, h in scored if s < last_score or (s == last_score and h.unit_id > last_unit)]
    page = scored[:limit]
    next_cursor = _encode_cursor(page[-1][0], page[-1][1].unit_id) if len(scored) > limit and page else None
    return SourceHitPage(items=[hit for _, hit in page], next_cursor=next_cursor)


def search_sources(
    conn: sqlite3.Connection,
    *,
    scope: Scope,
    query: str,
    source_doc_id: str | None = None,
    include_history: bool = False,
    limit: int = 20,
    cursor: str | None = None,
) -> SourceHitPage:
    terms = [normalize_for_match(t) for t in _TERM_SPLIT.split(query.strip()) if t]
    terms = [t for t in terms if t]
    if not terms:
        return SourceHitPage(items=[])
    if getattr(conn, "is_postgres", False):
        return _search_sources_pg(
            conn, scope=scope, terms=terms, source_doc_id=source_doc_id,
            include_history=include_history, limit=limit, cursor=cursor,
        )

    where = [
        "su.project_id = ?",
        "su.lot_id = ?",
        "s.ingest_state = 'indexed'",
    ]
    params: list[object] = [scope.project_id, scope.lot_id]
    if source_doc_id:
        where.append("su.source_doc_id = ?")
        params.append(source_doc_id)
    if not include_history:
        where.append(
            "NOT EXISTS (SELECT 1 FROM sources s2 WHERE s2.project_id=s.project_id"
            " AND s2.lot_id=s.lot_id AND s2.supersedes_source_doc_id=s.source_doc_id)"
        )

    long_terms = [t for t in terms if len(t) >= 3]
    if long_terms:
        where.append("su.unit_id IN (SELECT rowid FROM source_fts WHERE source_fts MATCH ?)")
        params.append(_quote_fts(long_terms[0]))
    # Every term is re-checked as a literal substring on the normalized
    # projection, regardless of the tokenizer's behaviour.
    for term in terms:
        where.append("instr(su.search_text, ?) > 0")
        params.append(term)

    sql = f"""
        SELECT su.unit_id, su.source_doc_id, su.page_or_section, su.raw_text, su.search_text,
               s.version, s.version_label, s.source_kind, s.origin_label
        FROM source_units su
        JOIN sources s ON s.project_id=su.project_id AND s.lot_id=su.lot_id
             AND s.source_doc_id=su.source_doc_id
        WHERE {' AND '.join(where)}
    """
    rows = conn.execute(sql, params).fetchall()

    scored: list[tuple[int, SourceHit]] = []
    for row in rows:
        score = sum(1 for term in terms if term in row["search_text"])
        hit = SourceHit(
            unit_id=row["unit_id"],
            source_doc_id=row["source_doc_id"],
            version=row["version"],
            version_label=row["version_label"],
            source_kind=row["source_kind"],
            page_or_section=row["page_or_section"],
            excerpt=collapse_ws(row["raw_text"])[:240],
            origin_label=row["origin_label"],
            score=score,
        )
        scored.append((score, hit))
    scored.sort(key=lambda pair: (-pair[0], pair[1].unit_id))

    decoded = _decode_cursor(cursor)
    if decoded is not None:
        last_score, last_unit = decoded
        scored = [
            (score, hit)
            for score, hit in scored
            if (score < last_score) or (score == last_score and hit.unit_id > last_unit)
        ]

    page = scored[:limit]
    next_cursor = None
    if len(scored) > limit and page:
        next_cursor = _encode_cursor(page[-1][0], page[-1][1].unit_id)
    return SourceHitPage(items=[hit for _, hit in page], next_cursor=next_cursor)
