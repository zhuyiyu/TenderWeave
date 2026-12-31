"""SQLite business schema v7: derived retrieval chunks, scoped lexical terms, and embeddings."""

from __future__ import annotations

BUSINESS_V7_SQL = """
CREATE TABLE IF NOT EXISTS retrieval_index_generations (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    generation_id TEXT NOT NULL,
    chunker_version TEXT NOT NULL,
    chunk_target_chars INTEGER NOT NULL CHECK (chunk_target_chars BETWEEN 200 AND 2600),
    chunk_overlap_percent INTEGER NOT NULL CHECK (chunk_overlap_percent BETWEEN 0 AND 25),
    embedding_fingerprint TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL CHECK (state IN ('building', 'ready', 'failed', 'superseded')),
    source_count INTEGER NOT NULL DEFAULT 0 CHECK (source_count >= 0),
    chunk_count INTEGER NOT NULL DEFAULT 0 CHECK (chunk_count >= 0),
    created_at TEXT NOT NULL,
    published_at TEXT,
    PRIMARY KEY (project_id, lot_id, generation_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS retrieval_generations_ready_idx
    ON retrieval_index_generations(project_id, lot_id, state, published_at);

CREATE TABLE IF NOT EXISTS source_chunks (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    generation_id TEXT NOT NULL,
    source_doc_id TEXT NOT NULL,
    source_version INTEGER NOT NULL CHECK (source_version > 0),
    source_kind TEXT NOT NULL CHECK (source_kind IN ('procurement', 'addendum', 'response', 'reference')),
    source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64 AND source_sha256 NOT GLOB '*[^0-9a-f]*'),
    chunker_version TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal > 0),
    chunk_kind TEXT NOT NULL CHECK (
        chunk_kind IN ('paragraph', 'table_row', 'table_group', 'heading_merged', 'ocr_confirmed', 'legacy_unit')
    ),
    heading_path TEXT NOT NULL DEFAULT '',
    page_or_section TEXT NOT NULL,
    raw_text TEXT NOT NULL,
    search_text TEXT NOT NULL,
    header_anchor_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(header_anchor_json)),
    row_anchor_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(row_anchor_json)),
    unit_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(unit_ids_json)),
    is_ocr_confirmed INTEGER NOT NULL DEFAULT 0 CHECK (is_ocr_confirmed IN (0, 1)),
    ocr_revision INTEGER,
    token_count INTEGER NOT NULL DEFAULT 0 CHECK (token_count >= 0),
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, chunk_id),
    FOREIGN KEY (project_id, lot_id, generation_id)
        REFERENCES retrieval_index_generations(project_id, lot_id, generation_id) ON DELETE CASCADE,
    FOREIGN KEY (project_id, lot_id, source_doc_id)
        REFERENCES sources(project_id, lot_id, source_doc_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS source_chunks_gen_source_idx
    ON source_chunks(project_id, lot_id, generation_id, source_doc_id, ordinal);
CREATE INDEX IF NOT EXISTS source_chunks_gen_kind_idx
    ON source_chunks(project_id, lot_id, generation_id, source_kind, is_ocr_confirmed);

CREATE TABLE IF NOT EXISTS chunk_lex_terms (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    term TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    generation_id TEXT NOT NULL,
    tf INTEGER NOT NULL CHECK (tf > 0),
    PRIMARY KEY (project_id, lot_id, term, chunk_id),
    FOREIGN KEY (project_id, lot_id, chunk_id)
        REFERENCES source_chunks(project_id, lot_id, chunk_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS chunk_lex_terms_scope_term_idx
    ON chunk_lex_terms(project_id, lot_id, generation_id, term);

CREATE TABLE IF NOT EXISTS chunk_embeddings (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    model_fingerprint TEXT NOT NULL,
    generation_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    target TEXT NOT NULL,
    model_id TEXT NOT NULL,
    dimensions INTEGER NOT NULL CHECK (dimensions > 0),
    preprocess_version TEXT NOT NULL,
    vector_blob BLOB NOT NULL CHECK (length(vector_blob) = dimensions * 4),
    l2_norm REAL NOT NULL CHECK (l2_norm > 0),
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, chunk_id, model_fingerprint),
    FOREIGN KEY (project_id, lot_id, chunk_id)
        REFERENCES source_chunks(project_id, lot_id, chunk_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS chunk_embeddings_gen_fp_idx
    ON chunk_embeddings(project_id, lot_id, generation_id, model_fingerprint);

PRAGMA user_version = 7;
"""
