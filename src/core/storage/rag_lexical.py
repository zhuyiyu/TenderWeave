"""Strictly scoped lexical BM25 and fallback queries for v7 retrieval storage."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

from core.models import Scope
from core.storage.contracts import ScopedConnection
from core.storage.text import normalize_for_match

ALLOWED_ROLES = frozenset({"procurement", "addendum", "response", "reference"})


def normalize_roles(source_roles: Iterable[str], *, include_reference: bool) -> tuple[str, ...]:
    roles = [r for r in source_roles if r in ALLOWED_ROLES]
    if not include_reference:
        roles = [r for r in roles if r != "reference"]
    return tuple(dict.fromkeys(roles))


def active_source_where(
    scope: Scope,
    *,
    roles: tuple[str, ...],
    active_version_only: bool,
    source_doc_id: str | None,
    alias: str = "sc",
) -> tuple[list[str], list[Any]]:
    where = [
        f"{alias}.project_id = ?",
        f"{alias}.lot_id = ?",
        "s.ingest_state = 'indexed'",
    ]
    params: list[Any] = [scope.project_id, scope.lot_id]
    if roles:
        marks = ",".join("?" for _ in roles)
        where.append(f"s.source_kind IN ({marks})")
        params.extend(roles)
    if source_doc_id:
        where.append(f"{alias}.source_doc_id = ?")
        params.append(source_doc_id)
    if active_version_only:
        where.append(
            "NOT EXISTS (SELECT 1 FROM sources s2 WHERE s2.project_id = s.project_id "
            "AND s2.lot_id = s.lot_id AND s2.supersedes_source_doc_id = s.source_doc_id)"
        )
    return where, params


def chunk_row_to_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "chunk_id": str(row["chunk_id"]),
        "generation_id": str(row["generation_id"]),
        "source_doc_id": str(row["source_doc_id"]),
        "source_version": int(row["source_version"]),
        "source_kind": str(row["source_kind"]),
        "source_sha256": str(row["source_sha256"]),
        "version_label": str(row["version_label"]),
        "origin_label": str(row["origin_label"]),
        "chunker_version": str(row["chunker_version"]),
        "ordinal": int(row["ordinal"]),
        "chunk_kind": str(row["chunk_kind"]),
        "heading_path": str(row["heading_path"]),
        "page_or_section": str(row["page_or_section"]),
        "raw_text": str(row["raw_text"]),
        "search_text": str(row["search_text"]),
        "header_anchor": json.loads(str(row["header_anchor_json"] or "{}")),
        "row_anchor": json.loads(str(row["row_anchor_json"] or "{}")),
        "unit_ids": json.loads(str(row["unit_ids_json"] or "[]")),
        "is_ocr_confirmed": bool(int(row["is_ocr_confirmed"])),
        "ocr_revision": int(row["ocr_revision"]) if row["ocr_revision"] is not None else None,
        "token_count": int(row["token_count"]),
    }


def scoped_lexical_candidates(
    conn: ScopedConnection,
    scope: Scope,
    generation_id: str,
    terms: list[str],
    *,
    raw_terms: list[str],
    source_roles: Iterable[str],
    active_version_only: bool = True,
    include_reference: bool = False,
    source_doc_id: str | None = None,
    limit: int = 40,
) -> list[tuple[float, dict[str, Any]]]:
    roles = normalize_roles(source_roles, include_reference=include_reference)
    if not roles or (not terms and not raw_terms):
        return []
    where, params = active_source_where(
        scope, roles=roles, active_version_only=active_version_only, source_doc_id=source_doc_id
    )
    where.append("sc.generation_id = ?")
    params.append(generation_id)
    stats = conn.execute(
        "SELECT COUNT(*) AS n_docs, COALESCE(AVG(sc.token_count), 1.0) AS avg_dl "
        "FROM source_chunks sc "
        "JOIN sources s ON s.project_id=sc.project_id AND s.lot_id=sc.lot_id "
        f"AND s.source_doc_id=sc.source_doc_id WHERE {' AND '.join(where)}",
        params,
    ).fetchone()
    n_docs = int(stats["n_docs"]) if stats else 0
    if n_docs == 0:
        return []
    avg_dl = max(float(stats["avg_dl"] or 1.0), 1.0)

    scores: dict[str, float] = defaultdict(float)
    chunks_by_id: dict[str, dict[str, Any]] = {}
    unique_terms = list(dict.fromkeys(t for t in terms if t))
    if unique_terms:
        t_marks = ",".join("?" for _ in unique_terms)
        postings = conn.execute(
            f"""SELECT clt.term, clt.chunk_id, clt.tf, sc.token_count,
                       sc.generation_id, sc.source_doc_id, sc.source_version, sc.source_kind,
                       sc.source_sha256, sc.chunker_version, sc.ordinal, sc.chunk_kind,
                       sc.heading_path, sc.page_or_section, sc.raw_text, sc.search_text,
                       sc.header_anchor_json, sc.row_anchor_json, sc.unit_ids_json,
                       sc.is_ocr_confirmed, sc.ocr_revision, s.version_label, s.origin_label
                FROM chunk_lex_terms clt
                JOIN source_chunks sc ON sc.project_id=clt.project_id AND sc.lot_id=clt.lot_id
                     AND sc.chunk_id=clt.chunk_id
                JOIN sources s ON s.project_id=sc.project_id AND s.lot_id=sc.lot_id
                     AND s.source_doc_id=sc.source_doc_id
                WHERE {' AND '.join(where)} AND clt.generation_id = ? AND clt.term IN ({t_marks})""",
            [*params, generation_id, *unique_terms],
        ).fetchall()
        df_map: dict[str, set[str]] = defaultdict(set)
        for row in postings:
            cid = str(row["chunk_id"])
            df_map[str(row["term"])].add(cid)
            if cid not in chunks_by_id:
                chunks_by_id[cid] = chunk_row_to_dict(row)
        k1, b = 1.2, 0.75
        for row in postings:
            term, cid = str(row["term"]), str(row["chunk_id"])
            tf = float(row["tf"])
            dl = max(float(row["token_count"] or 1), 1.0)
            df = len(df_map[term])
            idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
            scores[cid] += idf * ((tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * dl / avg_dl)))

    short_terms = [t for t in dict.fromkeys(raw_terms) if t]
    if not scores and short_terms:
        sub_where, sub_params = list(where), list(params)
        for st in short_terms[:8]:
            sub_where.append("instr(sc.search_text, ?) > 0")
            sub_params.append(st)
        rows = conn.execute(
            f"""SELECT sc.chunk_id, sc.generation_id, sc.source_doc_id, sc.source_version,
                       sc.source_kind, sc.source_sha256, sc.chunker_version, sc.ordinal,
                       sc.chunk_kind, sc.heading_path, sc.page_or_section, sc.raw_text,
                       sc.search_text, sc.header_anchor_json, sc.row_anchor_json, sc.unit_ids_json,
                       sc.is_ocr_confirmed, sc.ocr_revision, sc.token_count,
                       s.version_label, s.origin_label
                FROM source_chunks sc
                JOIN sources s ON s.project_id=sc.project_id AND s.lot_id=sc.lot_id
                     AND s.source_doc_id=sc.source_doc_id
                WHERE {' AND '.join(sub_where)}
                ORDER BY sc.chunk_id ASC LIMIT ?""",
            [*sub_params, max(1, min(limit, 40))],
        ).fetchall()
        for row in rows:
            cid = str(row["chunk_id"])
            chunks_by_id[cid] = chunk_row_to_dict(row)
            text = str(row["search_text"])
            scores[cid] = float(sum(text.count(st) for st in short_terms))

    ranked = [(scores[cid], chunks_by_id[cid]) for cid in scores]
    ranked.sort(key=lambda pair: (-pair[0], pair[1]["chunk_id"]))
    return ranked[: max(1, min(limit, 40))]


def legacy_unit_candidates(
    conn: ScopedConnection,
    scope: Scope,
    raw_terms: list[str],
    *,
    source_roles: Iterable[str],
    active_version_only: bool = True,
    include_reference: bool = False,
    source_doc_id: str | None = None,
    limit: int = 40,
) -> list[tuple[float, dict[str, Any]]]:
    roles = normalize_roles(source_roles, include_reference=include_reference)
    terms = [nt for t in raw_terms if (nt := normalize_for_match(t))]
    terms = list(dict.fromkeys(terms))
    if not roles or not terms:
        return []
    where, params = active_source_where(
        scope, roles=roles, active_version_only=active_version_only,
        source_doc_id=source_doc_id, alias="su",
    )
    rows = conn.execute(
        f"""SELECT su.unit_id, su.source_doc_id, su.page_or_section, su.ordinal,
                   su.raw_text, su.search_text, s.version, s.version_label,
                   s.source_kind, s.origin_label, s.sha256
            FROM source_units su
            JOIN sources s ON s.project_id=su.project_id AND s.lot_id=su.lot_id
                 AND s.source_doc_id=su.source_doc_id
            WHERE {' AND '.join(where)}
            ORDER BY su.unit_id ASC""",
        params,
    ).fetchall()
    scored: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        raw_search = str(row["search_text"] or row["raw_text"])
        norm_text = normalize_for_match(raw_search)
        hits = sum(1 for t in terms if t in norm_text)
        if hits <= 0:
            continue
        uid = int(row["unit_id"])
        text = raw_search
        scored.append((
            float(hits),
            {
                "chunk_id": f"LEGACY-{row['source_doc_id']}-U{uid}",
                "generation_id": "legacy",
                "source_doc_id": str(row["source_doc_id"]),
                "source_version": int(row["version"]),
                "source_kind": str(row["source_kind"]),
                "source_sha256": str(row["sha256"]),
                "version_label": str(row["version_label"]),
                "origin_label": str(row["origin_label"]),
                "chunker_version": "legacy-units",
                "ordinal": int(row["ordinal"]),
                "chunk_kind": "legacy_unit",
                "heading_path": "",
                "page_or_section": str(row["page_or_section"]),
                "raw_text": str(row["raw_text"]),
                "search_text": text,
                "header_anchor": {},
                "row_anchor": {"unit_id": uid, "page_or_section": str(row["page_or_section"])},
                "unit_ids": [uid],
                "is_ocr_confirmed": False,
                "ocr_revision": None,
                "token_count": len(text),
            },
        ))
    scored.sort(key=lambda pair: (-pair[0], pair[1]["chunk_id"]))
    return scored[: max(1, min(limit, 40))]
