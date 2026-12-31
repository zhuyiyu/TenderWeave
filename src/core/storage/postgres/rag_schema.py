"""PostgreSQL business schema v7 (derived retrieval tables + FORCE RLS)."""

from __future__ import annotations

RAG_PG_BUSINESS_SQL = r"""
CREATE TABLE IF NOT EXISTS gaw_business.retrieval_index_generations (
    project_id text NOT NULL,
    lot_id text NOT NULL,
    generation_id text NOT NULL,
    chunker_version text NOT NULL,
    chunk_target_chars integer NOT NULL CHECK (chunk_target_chars BETWEEN 200 AND 2600),
    chunk_overlap_percent integer NOT NULL CHECK (chunk_overlap_percent BETWEEN 0 AND 25),
    embedding_fingerprint text NOT NULL DEFAULT '',
    state text NOT NULL CHECK (state IN ('building', 'ready', 'failed', 'superseded')),
    source_count integer NOT NULL DEFAULT 0 CHECK (source_count >= 0),
    chunk_count integer NOT NULL DEFAULT 0 CHECK (chunk_count >= 0),
    created_at text NOT NULL,
    published_at text,
    PRIMARY KEY (project_id, lot_id, generation_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES gaw_business.lots(project_id, lot_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS retrieval_generations_ready_idx
    ON gaw_business.retrieval_index_generations(project_id, lot_id, state, published_at);

CREATE TABLE IF NOT EXISTS gaw_business.source_chunks (
    project_id text NOT NULL,
    lot_id text NOT NULL,
    chunk_id text NOT NULL,
    generation_id text NOT NULL,
    source_doc_id text NOT NULL,
    source_version integer NOT NULL CHECK (source_version > 0),
    source_kind text NOT NULL CHECK (source_kind IN ('procurement', 'addendum', 'response', 'reference')),
    source_sha256 text NOT NULL CHECK (length(source_sha256) = 64),
    chunker_version text NOT NULL,
    ordinal integer NOT NULL CHECK (ordinal > 0),
    chunk_kind text NOT NULL CHECK (
        chunk_kind IN ('paragraph', 'table_row', 'table_group', 'heading_merged', 'ocr_confirmed', 'legacy_unit')
    ),
    heading_path text NOT NULL DEFAULT '',
    page_or_section text NOT NULL,
    raw_text text NOT NULL,
    search_text text NOT NULL,
    header_anchor_json text NOT NULL DEFAULT '{}',
    row_anchor_json text NOT NULL DEFAULT '{}',
    unit_ids_json text NOT NULL DEFAULT '[]',
    is_ocr_confirmed integer NOT NULL DEFAULT 0 CHECK (is_ocr_confirmed IN (0, 1)),
    ocr_revision integer,
    token_count integer NOT NULL DEFAULT 0 CHECK (token_count >= 0),
    created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, chunk_id),
    FOREIGN KEY (project_id, lot_id, generation_id)
        REFERENCES gaw_business.retrieval_index_generations(project_id, lot_id, generation_id) ON DELETE CASCADE,
    FOREIGN KEY (project_id, lot_id, source_doc_id)
        REFERENCES gaw_business.sources(project_id, lot_id, source_doc_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS source_chunks_gen_source_idx
    ON gaw_business.source_chunks(project_id, lot_id, generation_id, source_doc_id, ordinal);
CREATE INDEX IF NOT EXISTS source_chunks_gen_kind_idx
    ON gaw_business.source_chunks(project_id, lot_id, generation_id, source_kind, is_ocr_confirmed);

CREATE TABLE IF NOT EXISTS gaw_business.chunk_lex_terms (
    project_id text NOT NULL,
    lot_id text NOT NULL,
    term text NOT NULL,
    chunk_id text NOT NULL,
    generation_id text NOT NULL,
    tf integer NOT NULL CHECK (tf > 0),
    PRIMARY KEY (project_id, lot_id, term, chunk_id),
    FOREIGN KEY (project_id, lot_id, chunk_id)
        REFERENCES gaw_business.source_chunks(project_id, lot_id, chunk_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS chunk_lex_terms_scope_term_idx
    ON gaw_business.chunk_lex_terms(project_id, lot_id, generation_id, term);

CREATE TABLE IF NOT EXISTS gaw_business.chunk_embeddings (
    project_id text NOT NULL,
    lot_id text NOT NULL,
    chunk_id text NOT NULL,
    model_fingerprint text NOT NULL,
    generation_id text NOT NULL,
    provider_id text NOT NULL,
    target text NOT NULL,
    model_id text NOT NULL,
    dimensions integer NOT NULL CHECK (dimensions > 0),
    preprocess_version text NOT NULL,
    vector_blob bytea NOT NULL CHECK (octet_length(vector_blob) = dimensions * 4),
    l2_norm double precision NOT NULL CHECK (l2_norm > 0),
    created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, chunk_id, model_fingerprint),
    FOREIGN KEY (project_id, lot_id, chunk_id)
        REFERENCES gaw_business.source_chunks(project_id, lot_id, chunk_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS chunk_embeddings_gen_fp_idx
    ON gaw_business.chunk_embeddings(project_id, lot_id, generation_id, model_fingerprint);

"""

RAG_PG_BUSINESS_RLS_SQL = r"""
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'retrieval_index_generations','source_chunks','chunk_lex_terms','chunk_embeddings'
  ] LOOP
    EXECUTE format('ALTER TABLE gaw_business.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE gaw_business.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS %I_scope ON gaw_business.%I', t, t);
    EXECUTE format(
      'CREATE POLICY %I_scope ON gaw_business.%I USING '
      '(project_id = current_setting(''gaw.project_id'', true) AND lot_id = current_setting(''gaw.lot_id'', true)) '
      'WITH CHECK (project_id = current_setting(''gaw.project_id'', true) AND lot_id = current_setting(''gaw.lot_id'', true))',
      t, t
    );
  END LOOP;
END $$;
"""
