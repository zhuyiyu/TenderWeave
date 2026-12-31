"""PostgreSQL Phase 2 schema, RLS policies and migration helper."""

from __future__ import annotations

from core.storage.postgres.business_schema import (
    PHASE2_PG_BUSINESS_RLS_SQL,
    PHASE2_PG_BUSINESS_SQL,
    PHASE3_PG_BUSINESS_RLS_SQL,
    PHASE3_PG_BUSINESS_SQL,
    PHASE4_PG_BUSINESS_RLS_SQL,
    PHASE4_PG_BUSINESS_SQL,
    PHASE5_PG_BUSINESS_RLS_SQL,
    PHASE5_PG_BUSINESS_SQL,
    PHASE6_V11_BUSINESS_RLS_SQL,
    PHASE6_V11_BUSINESS_SQL,
    PHASE6_V11_FINAL_PRIVILEGES_SQL,
    PHASE6_V18_BUSINESS_RLS_SQL,
    PHASE6_V18_BUSINESS_SQL,
    PHASE6_V19_BUSINESS_RLS_SQL,
    PHASE6_V19_BUSINESS_SQL,
    PHASE6_V20_BUSINESS_SQL,
    PHASE6_V20_BUSINESS_RLS_SQL,
    PHASE6_V21_BUSINESS_SQL,
    PHASE6_V21_BUSINESS_RLS_SQL,
    PHASE6_V22_BUSINESS_SQL,
    PHASE6_V22_BUSINESS_RLS_SQL,
    PHASE6_V24_BUSINESS_SQL,
    PHASE6_V24_BUSINESS_RLS_SQL,
    GAW_STYLE_PG_SQL,
    GAW_STYLE_PG_RLS_SQL,
    GAW_ASSETS_PG_SQL,
    GAW_ASSETS_PG_RLS_SQL,
    PHASE7_V25_ORG_TENANCY_SQL,
    PHASE7_V25_ORG_RLS_SQL,
)

from core.storage.postgres.rag_schema import (
    RAG_PG_BUSINESS_RLS_SQL,
    RAG_PG_BUSINESS_SQL,
)

PHASE2_PG_SCHEMA = r"""
DO $$
BEGIN
    CREATE EXTENSION IF NOT EXISTS pg_trgm;
EXCEPTION WHEN feature_not_supported OR undefined_file THEN
    -- pgserver test clusters may ship without contrib; production migration
    -- requires pg_trgm before enabling indexed search.
    NULL;
END $$;
CREATE SCHEMA IF NOT EXISTS gaw_business;
CREATE SCHEMA IF NOT EXISTS gaw_graph;

CREATE TABLE IF NOT EXISTS gaw_business.tasks (
    project_id text NOT NULL,
    lot_id text NOT NULL,
    task_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('start','rerun','export')),
    creator text NOT NULL,
    run_id text,
    plan_id text,
    pack_id text NOT NULL,
    pack_version text NOT NULL,
    state text NOT NULL CHECK (state IN ('queued','running','waiting_review','returned','completed','superseded','failed')),
    revision integer NOT NULL CHECK (revision > 0),
    operation_key text NOT NULL,
    request_digest text NOT NULL,
    next_attempt_at timestamptz,
    owner_epoch bigint NOT NULL DEFAULT 0,
    error_code text,
    error_message text,
    checkpoint_id text,
    checkpoint_revision integer,
    stage_num integer,
    result_id text,
    export_profile_id text,
    source_run_id text,
    source_revision integer,
    can_approve boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (project_id, lot_id, task_id),
    UNIQUE (project_id, lot_id, creator, kind, operation_key)
);
ALTER TABLE gaw_business.tasks ADD COLUMN IF NOT EXISTS export_profile_id text;
ALTER TABLE gaw_business.tasks ADD COLUMN IF NOT EXISTS source_run_id text;
ALTER TABLE gaw_business.tasks ADD COLUMN IF NOT EXISTS source_revision integer;
ALTER TABLE gaw_business.tasks ADD COLUMN IF NOT EXISTS can_approve boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS tasks_work ON gaw_business.tasks(project_id, lot_id, state, next_attempt_at);

CREATE TABLE IF NOT EXISTS gaw_business.task_work (
    project_id text NOT NULL,
    lot_id text NOT NULL,
    task_id text NOT NULL,
    work_id text NOT NULL,
    kind text NOT NULL,
    target_id text,
    state text NOT NULL CHECK (state IN ('pending','running','done','failed','superseded')),
    attempt integer NOT NULL DEFAULT 0 CHECK (attempt >= 0),
    not_before timestamptz,
    last_error text,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (project_id, lot_id, task_id, work_id),
    FOREIGN KEY (project_id, lot_id, task_id)
        REFERENCES gaw_business.tasks(project_id, lot_id, task_id)
);
CREATE INDEX IF NOT EXISTS task_work_ready ON gaw_business.task_work(project_id, lot_id, state, not_before);

CREATE TABLE IF NOT EXISTS gaw_business.task_events (
    project_id text NOT NULL,
    lot_id text NOT NULL,
    task_id text NOT NULL,
    event_id text NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    event_type text NOT NULL,
    state text NOT NULL,
    occurred_at timestamptz NOT NULL,
    details_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (project_id, lot_id, task_id, event_id),
    UNIQUE (project_id, lot_id, task_id, revision),
    FOREIGN KEY (project_id, lot_id, task_id)
        REFERENCES gaw_business.tasks(project_id, lot_id, task_id)
);

CREATE TABLE IF NOT EXISTS gaw_business.session_turns (
    subject_id text NOT NULL,
    session_id text NOT NULL,
    turn_id text NOT NULL,
    ordinal integer NOT NULL CHECK (ordinal > 0),
    state text NOT NULL CHECK (state IN ('queued','completed','failed','superseded')),
    parent_revision integer,
    request_digest text NOT NULL,
    content_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (subject_id, session_id, turn_id),
    UNIQUE (subject_id, session_id, ordinal)
);

CREATE TABLE IF NOT EXISTS gaw_business.uploads (
    project_id text NOT NULL, lot_id text NOT NULL, upload_id text NOT NULL,
    state text NOT NULL, original_filename text NOT NULL, content_type text NOT NULL,
    size_bytes bigint NOT NULL CHECK (size_bytes >= 0), sha256 text, storage_key text,
    source_doc_id text, error_code text, created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL, PRIMARY KEY (project_id, lot_id, upload_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.artifacts (
    rowid BIGSERIAL,
    project_id text NOT NULL, lot_id text NOT NULL, artifact_id text NOT NULL,
    state text NOT NULL CHECK (state IN ('pending','completed','failed')),
    source_run_id text NOT NULL, source_revision integer NOT NULL,
    pack_id text NOT NULL, pack_version text NOT NULL, sha256 text NOT NULL,
    size_bytes bigint NOT NULL, content_type text NOT NULL, storage_key text NOT NULL,
    created_at timestamptz NOT NULL, PRIMARY KEY (project_id, lot_id, artifact_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.assets (
    project_id text NOT NULL, lot_id text NOT NULL, asset_id text NOT NULL,
    asset_type text NOT NULL, name text NOT NULL, version text NOT NULL,
    valid_from date, valid_until date, covered_models_json jsonb NOT NULL DEFAULT '[]'::jsonb,
    source_doc_id text, state text NOT NULL, ext_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    operator text NOT NULL, revision integer NOT NULL, created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL, PRIMARY KEY (project_id, lot_id, asset_id, revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.placeholders (
    project_id text NOT NULL, lot_id text NOT NULL, placeholder_id text NOT NULL,
    item_id text NOT NULL, field_id text NOT NULL, label text NOT NULL, value text,
    state text NOT NULL, revision integer NOT NULL, operator text, source text,
    updated_at timestamptz NOT NULL, PRIMARY KEY (project_id, lot_id, placeholder_id)
);

CREATE TABLE IF NOT EXISTS gaw_business.acl_grants (
    subject_id text NOT NULL,
    project_id text NOT NULL,
    lot_id text NOT NULL,
    capabilities_json jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (subject_id, project_id, lot_id),
    CHECK (jsonb_typeof(capabilities_json) = 'array')
);
CREATE INDEX IF NOT EXISTS acl_grants_subject ON gaw_business.acl_grants(subject_id, project_id, lot_id);

-- Scope-local RLS: application connection sets these with SET LOCAL in a
-- transaction; migration/owner roles are separate from the business role.
ALTER TABLE gaw_business.tasks ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.task_work ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.task_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.uploads ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.artifacts ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.assets ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.placeholders ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.session_turns ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.acl_grants ENABLE ROW LEVEL SECURITY;

ALTER TABLE gaw_business.tasks FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.task_work FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.task_events FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.uploads FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.artifacts FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.assets FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.placeholders FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.session_turns FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.acl_grants FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS tasks_scope ON gaw_business.tasks;
CREATE POLICY tasks_scope ON gaw_business.tasks
    USING (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true))
    WITH CHECK (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true));
DROP POLICY IF EXISTS work_scope ON gaw_business.task_work;
CREATE POLICY work_scope ON gaw_business.task_work
    USING (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true))
    WITH CHECK (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true));
DROP POLICY IF EXISTS events_scope ON gaw_business.task_events;
CREATE POLICY events_scope ON gaw_business.task_events
    USING (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true))
    WITH CHECK (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true));
DROP POLICY IF EXISTS uploads_scope ON gaw_business.uploads;
CREATE POLICY uploads_scope ON gaw_business.uploads
    USING (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true))
    WITH CHECK (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true));
DROP POLICY IF EXISTS artifacts_scope ON gaw_business.artifacts;
CREATE POLICY artifacts_scope ON gaw_business.artifacts
    USING (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true))
    WITH CHECK (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true));
DROP POLICY IF EXISTS assets_scope ON gaw_business.assets;
CREATE POLICY assets_scope ON gaw_business.assets
    USING (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true))
    WITH CHECK (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true));
DROP POLICY IF EXISTS placeholders_scope ON gaw_business.placeholders;
CREATE POLICY placeholders_scope ON gaw_business.placeholders
    USING (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true))
    WITH CHECK (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true));
DROP POLICY IF EXISTS session_scope ON gaw_business.session_turns;
CREATE POLICY session_scope ON gaw_business.session_turns
    USING (subject_id = current_setting('gaw.subject', true))
    WITH CHECK (subject_id = current_setting('gaw.subject', true));
DROP POLICY IF EXISTS acl_subject_scope ON gaw_business.acl_grants;
CREATE POLICY acl_subject_scope ON gaw_business.acl_grants
    USING (subject_id = current_setting('gaw.subject', true))
    WITH CHECK (subject_id = current_setting('gaw.subject', true));
"""


PHASE2_PG_SCHEMA = (
    PHASE2_PG_SCHEMA
    + PHASE2_PG_BUSINESS_SQL
    + PHASE2_PG_BUSINESS_RLS_SQL
    + PHASE3_PG_BUSINESS_SQL
    + PHASE3_PG_BUSINESS_RLS_SQL
    + PHASE4_PG_BUSINESS_SQL
    + PHASE4_PG_BUSINESS_RLS_SQL
    + PHASE5_PG_BUSINESS_SQL
    + PHASE5_PG_BUSINESS_RLS_SQL
    + PHASE6_V11_BUSINESS_SQL
    + PHASE6_V11_BUSINESS_RLS_SQL
    + RAG_PG_BUSINESS_SQL
    + RAG_PG_BUSINESS_RLS_SQL
    + r"""
ALTER TABLE gaw_business.llm_invocation_logs
  ADD COLUMN IF NOT EXISTS cached_input_tokens bigint;
ALTER TABLE gaw_business.llm_invocation_logs
  ADD COLUMN IF NOT EXISTS cache_write_tokens bigint;
ALTER TABLE gaw_business.llm_invocation_logs
  ADD COLUMN IF NOT EXISTS cache_hit boolean NOT NULL DEFAULT false;
ALTER TABLE gaw_business.llm_invocation_logs
  ADD COLUMN IF NOT EXISTS origin_log_id text;
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint WHERE conname = 'llm_invocation_logs_cache_origin'
  ) THEN
    ALTER TABLE gaw_business.llm_invocation_logs
      ADD CONSTRAINT llm_invocation_logs_cache_origin CHECK (
        (cache_hit AND origin_log_id IS NOT NULL)
        OR (NOT cache_hit AND origin_log_id IS NULL)
      );
  END IF;
END $$;
ALTER TABLE gaw_business.copilot_sessions ADD COLUMN IF NOT EXISTS summary_text text;
ALTER TABLE gaw_business.copilot_sessions
  ADD COLUMN IF NOT EXISTS summary_upto_seq integer NOT NULL DEFAULT 0;
ALTER TABLE gaw_business.copilot_sessions ADD COLUMN IF NOT EXISTS last_chapter_sha256 text;
ALTER TABLE gaw_business.copilot_sessions
  ADD COLUMN IF NOT EXISTS last_chapter_seq integer NOT NULL DEFAULT 0;
ALTER TABLE gaw_business.copilot_messages ADD COLUMN IF NOT EXISTS prompt_text text;
CREATE TABLE IF NOT EXISTS gaw_business.workbench_llm_result_cache (
    project_id text NOT NULL,
    lot_id text NOT NULL,
    cache_namespace text NOT NULL CHECK (cache_namespace IN ('tender_batch','review_slice','copilot_quick')),
    cache_key text NOT NULL,
    provider_id text NOT NULL,
    model_id text NOT NULL,
    thinking text NOT NULL,
    schema_version text NOT NULL,
    prompt_version text NOT NULL,
    prompt_override_sha12 text NOT NULL DEFAULT '',
    result_json jsonb NOT NULL,
    result_bytes integer NOT NULL DEFAULT 0 CHECK (result_bytes >= 0),
    origin_log_id text NOT NULL,
    hit_count integer NOT NULL DEFAULT 0 CHECK (hit_count >= 0),
    created_at text NOT NULL,
    expires_at text NOT NULL,
    last_hit_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, cache_namespace, cache_key)
);
CREATE INDEX IF NOT EXISTS workbench_llm_result_cache_lru
  ON gaw_business.workbench_llm_result_cache(project_id, lot_id, last_hit_at ASC);
CREATE INDEX IF NOT EXISTS workbench_llm_result_cache_expiry
  ON gaw_business.workbench_llm_result_cache(project_id, lot_id, expires_at);
ALTER TABLE gaw_business.workbench_llm_result_cache ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.workbench_llm_result_cache FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workbench_llm_result_cache_scope ON gaw_business.workbench_llm_result_cache;
CREATE POLICY workbench_llm_result_cache_scope ON gaw_business.workbench_llm_result_cache
  USING (project_id = current_setting('gaw.project_id', true)
         AND lot_id = current_setting('gaw.lot_id', true))
  WITH CHECK (project_id = current_setting('gaw.project_id', true)
              AND lot_id = current_setting('gaw.lot_id', true));
"""
    + r"""
-- Apply runtime privileges after all business tables exist, in the schema
-- migration transaction. Clear the old bootstrap defaults on upgrade.
REVOKE ALL ON TABLE gaw_business.worker_scopes FROM PUBLIC;
REVOKE ALL (project_id, lot_id, next_attempt_at) ON TABLE gaw_business.worker_scopes FROM PUBLIC;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gaw_app') THEN
    GRANT USAGE ON SCHEMA gaw_business TO gaw_app;
    ALTER DEFAULT PRIVILEGES IN SCHEMA gaw_business
      REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA gaw_business TO gaw_app;
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA gaw_business TO gaw_app;

    -- Discovery orders by next_attempt_at and enqueue uses INSERT ON CONFLICT
    -- DO NOTHING. Grant only their three scheduling columns.
    REVOKE ALL ON TABLE gaw_business.worker_scopes FROM gaw_app;
    REVOKE ALL (project_id, lot_id, next_attempt_at) ON TABLE gaw_business.worker_scopes FROM gaw_app;
    GRANT SELECT (project_id, lot_id, next_attempt_at), INSERT (project_id, lot_id, next_attempt_at)
      ON TABLE gaw_business.worker_scopes TO gaw_app;
  END IF;
END $$;
"""
    + PHASE6_V11_FINAL_PRIVILEGES_SQL
    + PHASE6_V18_BUSINESS_SQL
    + PHASE6_V18_BUSINESS_RLS_SQL
    + PHASE6_V19_BUSINESS_SQL
    + PHASE6_V19_BUSINESS_RLS_SQL
    + PHASE6_V20_BUSINESS_SQL
    + PHASE6_V20_BUSINESS_RLS_SQL
    + PHASE6_V21_BUSINESS_SQL
    + PHASE6_V21_BUSINESS_RLS_SQL
    + GAW_ASSETS_PG_SQL
    + GAW_ASSETS_PG_RLS_SQL
    + PHASE6_V22_BUSINESS_SQL
    + PHASE6_V22_BUSINESS_RLS_SQL
    + PHASE6_V24_BUSINESS_SQL
    + PHASE6_V24_BUSINESS_RLS_SQL
    + GAW_STYLE_PG_SQL
    + GAW_STYLE_PG_RLS_SQL
    + PHASE7_V25_ORG_TENANCY_SQL
    + PHASE7_V25_ORG_RLS_SQL
)
