"""PostgreSQL business tables matching the Phase 1 repository contract.

The SQLite repository intentionally owns the portable SQL surface; these
tables keep the same column names/types (text timestamps and JSON text) so the
same repository/service code can run against a restricted PostgreSQL role.
"""

PHASE2_PG_BUSINESS_SQL = r"""
CREATE TABLE IF NOT EXISTS gaw_business.projects (
    rowid BIGSERIAL,
    project_id text PRIMARY KEY NOT NULL,
    name text NOT NULL,
    operator text NOT NULL,
    pack_id text NOT NULL,
    pack_version text NOT NULL,
    created_at text NOT NULL
);
CREATE TABLE IF NOT EXISTS gaw_business.lots (
    rowid BIGSERIAL,
    project_id text NOT NULL,
    lot_id text NOT NULL,
    name text NOT NULL,
    ext_json text NOT NULL DEFAULT '{}',
    PRIMARY KEY (project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.sources (
    rowid BIGSERIAL,
    project_id text NOT NULL, lot_id text NOT NULL, source_doc_id text NOT NULL,
    source_key text NOT NULL, version integer NOT NULL, version_label text NOT NULL,
    source_kind text NOT NULL, relative_path text NOT NULL, origin_label text NOT NULL,
    sha256 text NOT NULL, ingest_state text NOT NULL, ext_json text NOT NULL DEFAULT '{}',
    supersedes_source_doc_id text, operator text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, source_doc_id),
    UNIQUE (project_id, lot_id, source_key, version)
);
CREATE TABLE IF NOT EXISTS gaw_business.source_units (
    unit_id BIGSERIAL PRIMARY KEY,
    rowid BIGSERIAL,
    project_id text NOT NULL, lot_id text NOT NULL, source_doc_id text NOT NULL,
    page_or_section text NOT NULL, ordinal integer NOT NULL, raw_text text NOT NULL,
    search_text text NOT NULL,
    UNIQUE (project_id, lot_id, source_doc_id, unit_id),
    UNIQUE (project_id, lot_id, source_doc_id, ordinal)
);
CREATE TABLE IF NOT EXISTS gaw_business.evidences (
    rowid BIGSERIAL,
    project_id text NOT NULL, lot_id text NOT NULL, evidence_id text NOT NULL,
    source_doc_id text NOT NULL, unit_id integer NOT NULL, source_quote text NOT NULL,
    locator_json text NOT NULL, supersedes_evidence_id text, operator text NOT NULL,
    created_at text NOT NULL, PRIMARY KEY (project_id, lot_id, evidence_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.ledger_items (
    rowid BIGSERIAL,
    project_id text NOT NULL, lot_id text NOT NULL, item_id text NOT NULL,
    revision integer NOT NULL, item_kind text NOT NULL, stage integer NOT NULL,
    is_current integer NOT NULL, status text NOT NULL, source_doc_id text,
    source_unit_id integer, evidence_id text, operator text NOT NULL, approver text,
    approved_at text, pack_id text NOT NULL, pack_version text NOT NULL,
    body_json text NOT NULL, ext_json text NOT NULL DEFAULT '{}', created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, item_id, revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS ledger_current_pg ON gaw_business.ledger_items(project_id, lot_id, item_id) WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS ledger_work_pg ON gaw_business.ledger_items(project_id, lot_id, stage, status) WHERE is_current = 1;
CREATE TABLE IF NOT EXISTS gaw_business.dependency_edges (
    rowid BIGSERIAL,
    project_id text NOT NULL, lot_id text NOT NULL, prerequisite_item_id text NOT NULL,
    prerequisite_revision integer NOT NULL, dependent_item_id text NOT NULL,
    dependent_revision integer NOT NULL, relation text NOT NULL,
    PRIMARY KEY (project_id, lot_id, prerequisite_item_id, prerequisite_revision,
                 dependent_item_id, dependent_revision, relation)
);
CREATE TABLE IF NOT EXISTS gaw_business.rerun_plans (
    rowid BIGSERIAL,
    project_id text NOT NULL, lot_id text NOT NULL, plan_id text NOT NULL,
    cause_source_doc_id text, earliest_stage integer NOT NULL, operator text NOT NULL,
    created_at text NOT NULL, PRIMARY KEY (project_id, lot_id, plan_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.rerun_plan_items (
    rowid BIGSERIAL,
    project_id text NOT NULL, lot_id text NOT NULL, plan_id text NOT NULL,
    stage integer NOT NULL, item_id text NOT NULL, expected_revision integer,
    action text NOT NULL, PRIMARY KEY (project_id, lot_id, plan_id, stage, item_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.workflow_runs (
    rowid BIGSERIAL,
    project_id text NOT NULL, lot_id text NOT NULL, run_id text NOT NULL,
    plan_id text, graph_version text NOT NULL, pack_id text NOT NULL,
    pack_version text NOT NULL, operator text NOT NULL, status text NOT NULL,
    created_at text NOT NULL, PRIMARY KEY (project_id, lot_id, run_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS live_run_pg ON gaw_business.workflow_runs(project_id, lot_id)
    WHERE status IN ('queued','running','waiting_review');
CREATE TABLE IF NOT EXISTS gaw_business.stage_attempts (
    rowid BIGSERIAL,
    project_id text NOT NULL, lot_id text NOT NULL, run_id text NOT NULL,
    stage integer NOT NULL, attempt integer NOT NULL, input_digest text NOT NULL,
    committed_at text NOT NULL, PRIMARY KEY (project_id, lot_id, run_id, stage, attempt)
);
CREATE TABLE IF NOT EXISTS gaw_business.checkpoints (
    rowid BIGSERIAL,
    project_id text NOT NULL, lot_id text NOT NULL, checkpoint_id text NOT NULL,
    run_id text NOT NULL, stage integer NOT NULL, attempt integer NOT NULL,
    revision integer NOT NULL, scope_digest text NOT NULL, interrupt_id text,
    status text NOT NULL, decision_id text, action text, reason text,
    return_stage integer, operator text NOT NULL, approver text, approved_at text,
    decided_at text, pack_id text NOT NULL, pack_version text NOT NULL,
    ext_json text NOT NULL DEFAULT '{}', created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, checkpoint_id),
    UNIQUE (project_id, lot_id, run_id, stage, attempt)
);
CREATE TABLE IF NOT EXISTS gaw_business.checkpoint_items (
    rowid BIGSERIAL,
    project_id text NOT NULL, lot_id text NOT NULL, checkpoint_id text NOT NULL,
    item_id text NOT NULL, item_revision integer NOT NULL,
    PRIMARY KEY (project_id, lot_id, checkpoint_id, item_id, item_revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.checkpoint_sources (
    rowid BIGSERIAL,
    project_id text NOT NULL, lot_id text NOT NULL, checkpoint_id text NOT NULL,
    source_doc_id text NOT NULL, PRIMARY KEY (project_id, lot_id, checkpoint_id, source_doc_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.audit_logs (
    rowid BIGSERIAL,
    project_id text NOT NULL, lot_id text NOT NULL, audit_id text NOT NULL,
    event_type text NOT NULL, target_type text NOT NULL, target_id text NOT NULL,
    operator text NOT NULL, operation_key text, request_digest text,
    details_json text NOT NULL DEFAULT '{}', occurred_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, audit_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS audit_operation_pg ON gaw_business.audit_logs(project_id, lot_id, operator, event_type, operation_key)
    WHERE operation_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS gaw_business.worker_scopes (
    project_id text NOT NULL, lot_id text NOT NULL,
    next_attempt_at text, PRIMARY KEY (project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.artifact_blobs (
    project_id text NOT NULL, lot_id text NOT NULL, artifact_id text NOT NULL,
    chunk_no integer NOT NULL, data bytea NOT NULL,
    PRIMARY KEY (project_id, lot_id, artifact_id, chunk_no)
);
"""

PHASE2_PG_BUSINESS_RLS_SQL = r"""
ALTER TABLE gaw_business.projects ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.projects FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.lots ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.lots FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.sources ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.sources FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.source_units ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.source_units FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.evidences ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.evidences FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.ledger_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.ledger_items FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.dependency_edges ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.dependency_edges FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.rerun_plans ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.rerun_plans FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.rerun_plan_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.rerun_plan_items FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.workflow_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.workflow_runs FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.stage_attempts ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.stage_attempts FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.checkpoints ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.checkpoints FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.checkpoint_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.checkpoint_items FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.checkpoint_sources ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.checkpoint_sources FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.audit_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.audit_logs FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.artifact_blobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.artifact_blobs FORCE ROW LEVEL SECURITY;

DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'lots','sources','source_units','evidences','ledger_items',
    'dependency_edges','rerun_plans','rerun_plan_items','workflow_runs',
    'stage_attempts','checkpoints','checkpoint_items','checkpoint_sources',
    'audit_logs','artifact_blobs'
  ] LOOP
    EXECUTE format('DROP POLICY IF EXISTS %I_scope ON gaw_business.%I', t, t);
    EXECUTE format(
      'CREATE POLICY %I_scope ON gaw_business.%I USING '
      '(project_id = current_setting(''gaw.project_id'', true) AND lot_id = current_setting(''gaw.lot_id'', true)) '
      'WITH CHECK (project_id = current_setting(''gaw.project_id'', true) AND lot_id = current_setting(''gaw.lot_id'', true))',
      t, t
    );
  END LOOP;
END $$;

DROP POLICY IF EXISTS projects_scope ON gaw_business.projects;
CREATE POLICY projects_scope ON gaw_business.projects
    USING (project_id = current_setting('gaw.project_id', true))
    WITH CHECK (project_id = current_setting('gaw.project_id', true));

-- Worker discovery uses an unscoped connection to read scheduling metadata.
-- In a scoped transaction, enqueue can read and register that scope only.
ALTER TABLE gaw_business.worker_scopes ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.worker_scopes FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS worker_scopes_discovery ON gaw_business.worker_scopes;
CREATE POLICY worker_scopes_discovery ON gaw_business.worker_scopes FOR SELECT
    USING (
        (NULLIF(current_setting('gaw.project_id', true), '') IS NULL
         AND NULLIF(current_setting('gaw.lot_id', true), '') IS NULL
         AND NULLIF(current_setting('gaw.subject', true), '') IS NULL)
        OR (project_id = current_setting('gaw.project_id', true)
            AND lot_id = current_setting('gaw.lot_id', true))
    );
DROP POLICY IF EXISTS worker_scopes_enqueue ON gaw_business.worker_scopes;
CREATE POLICY worker_scopes_enqueue ON gaw_business.worker_scopes FOR INSERT
    WITH CHECK (project_id = current_setting('gaw.project_id', true)
                AND lot_id = current_setting('gaw.lot_id', true));
"""

PHASE3_PG_BUSINESS_SQL = r"""
CREATE TABLE IF NOT EXISTS gaw_business.lot_phase3_state (
    project_id text NOT NULL, lot_id text NOT NULL,
    annotation_revision integer NOT NULL DEFAULT 1,
    outline_revision integer NOT NULL DEFAULT 1,
    PRIMARY KEY (project_id, lot_id)
);
ALTER TABLE gaw_business.workflow_runs ADD COLUMN IF NOT EXISTS pack_profile text;
ALTER TABLE gaw_business.artifacts ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
ALTER TABLE gaw_business.artifacts ADD COLUMN IF NOT EXISTS artifact_role text NOT NULL DEFAULT 'document';
ALTER TABLE gaw_business.artifacts ADD COLUMN IF NOT EXISTS export_group_id text;
ALTER TABLE gaw_business.rerun_plan_items ADD COLUMN IF NOT EXISTS confirmed_addendum_directive text;
ALTER TABLE gaw_business.tasks DROP CONSTRAINT IF EXISTS tasks_kind_check;
ALTER TABLE gaw_business.tasks ADD CONSTRAINT tasks_kind_check CHECK (kind IN (
    'start','rerun','export','annotation_recognition','template_extract',
    'deviation_assist','reconcile'
));

CREATE TABLE IF NOT EXISTS gaw_business.source_annotations (
    project_id text NOT NULL, lot_id text NOT NULL, annotation_id text NOT NULL,
    revision integer NOT NULL, is_current integer NOT NULL, annotation_revision integer NOT NULL,
    run_id text NOT NULL, checkpoint_id text NOT NULL, checkpoint_revision integer NOT NULL,
    state text NOT NULL, tag_type text NOT NULL, note text NOT NULL DEFAULT '',
    source_doc_id text NOT NULL, source_version text NOT NULL, source_sha256 text NOT NULL,
    unit_id integer NOT NULL, page_or_section text NOT NULL, locator_json text NOT NULL DEFAULT '{}'::text,
    char_start integer NOT NULL, char_end integer NOT NULL, quote text NOT NULL,
    operator text NOT NULL, created_at text NOT NULL, withdrawn_by text, withdrawn_at text,
    PRIMARY KEY (project_id, lot_id, annotation_id, revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS source_annotations_current_pg
    ON gaw_business.source_annotations(project_id, lot_id, annotation_id) WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS source_annotations_source_pg
    ON gaw_business.source_annotations(project_id, lot_id, checkpoint_id, source_doc_id);

CREATE TABLE IF NOT EXISTS gaw_business.outline_cards (
    project_id text NOT NULL, lot_id text NOT NULL, section_id text NOT NULL,
    revision integer NOT NULL, is_current integer NOT NULL, active integer NOT NULL,
    parent_section_id text, sort_order integer NOT NULL, title text NOT NULL,
    body_text text NOT NULL DEFAULT '', body_revision integer NOT NULL,
    writing_register text NOT NULL DEFAULT 'technical', ledger_bindings_json text NOT NULL DEFAULT '[]'::text,
    outline_revision integer NOT NULL, format_spec_id text, template_id text,
    template_revision integer, operator text NOT NULL, created_at text NOT NULL,
    updated_at text NOT NULL, PRIMARY KEY (project_id, lot_id, section_id, revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS outline_cards_current_pg
    ON gaw_business.outline_cards(project_id, lot_id, section_id) WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS outline_cards_order_pg
    ON gaw_business.outline_cards(project_id, lot_id, parent_section_id, sort_order) WHERE is_current = 1;

CREATE TABLE IF NOT EXISTS gaw_business.outline_revision_members (
    project_id text NOT NULL, lot_id text NOT NULL, outline_revision integer NOT NULL,
    section_id text NOT NULL, card_revision integer NOT NULL,
    PRIMARY KEY (project_id, lot_id, outline_revision, section_id)
);

CREATE TABLE IF NOT EXISTS gaw_business.section_cross_refs (
    project_id text NOT NULL, lot_id text NOT NULL, origin_kind text NOT NULL,
    origin_id text NOT NULL, origin_revision integer NOT NULL, occurrence_index integer NOT NULL,
    target_section_id text NOT NULL, mode text NOT NULL, char_start integer NOT NULL,
    char_end integer NOT NULL,
    PRIMARY KEY (project_id, lot_id, origin_kind, origin_id, origin_revision, occurrence_index)
);

CREATE TABLE IF NOT EXISTS gaw_business.table_templates (
    project_id text NOT NULL, lot_id text NOT NULL, template_id text NOT NULL,
    revision integer NOT NULL, is_current integer NOT NULL, state text NOT NULL,
    template_kind text NOT NULL, source_doc_id text NOT NULL, source_version text NOT NULL,
    source_sha256 text NOT NULL, unit_id integer NOT NULL,
    locator_json text NOT NULL DEFAULT '{}'::text, extractor_version text NOT NULL,
    structure_json text NOT NULL, snapshot_sha256 text NOT NULL,
    uncertain_cells_json text NOT NULL DEFAULT '[]'::text, review_receipt_json text,
    target_section_id text, operator text NOT NULL, created_at text NOT NULL, confirmed_at text,
    PRIMARY KEY (project_id, lot_id, template_id, revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS table_templates_current_pg
    ON gaw_business.table_templates(project_id, lot_id, template_id) WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS table_templates_source_pg
    ON gaw_business.table_templates(project_id, lot_id, source_doc_id, state);

CREATE TABLE IF NOT EXISTS gaw_business.deviation_rows (
    project_id text NOT NULL, lot_id text NOT NULL, row_id text NOT NULL,
    revision integer NOT NULL, is_current integer NOT NULL, template_id text NOT NULL,
    template_revision integer NOT NULL, row_ordinal integer NOT NULL, req_id text NOT NULL,
    requirement_revision integer NOT NULL, section_id text,
    source_json text NOT NULL, response_json text NOT NULL DEFAULT '{}'::text,
    grounding_json text NOT NULL DEFAULT '{}'::text, review_state text NOT NULL,
    review_receipt_json text, disposition_json text, operator text NOT NULL,
    created_at text NOT NULL, updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, row_id, revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS deviation_rows_current_pg
    ON gaw_business.deviation_rows(project_id, lot_id, row_id) WHERE is_current = 1;
CREATE UNIQUE INDEX IF NOT EXISTS deviation_rows_template_order_pg
    ON gaw_business.deviation_rows(project_id, lot_id, template_id, template_revision, row_ordinal)
    WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS deviation_rows_grounding_pg
    ON gaw_business.deviation_rows(project_id, lot_id, review_state);

CREATE TABLE IF NOT EXISTS gaw_business.ledger_milestones (
    project_id text NOT NULL, lot_id text NOT NULL, item_id text NOT NULL,
    item_revision integer NOT NULL, milestone text NOT NULL, state text NOT NULL,
    basis_refs_json text NOT NULL DEFAULT '[]'::text, receipt_id text,
    recorded_at text, actor text,
    PRIMARY KEY (project_id, lot_id, item_id, item_revision, milestone)
);

CREATE TABLE IF NOT EXISTS gaw_business.reconciliation_reports (
    project_id text NOT NULL, lot_id text NOT NULL, report_id text NOT NULL,
    revision integer NOT NULL, is_current integer NOT NULL, template_id text NOT NULL,
    template_revision integer NOT NULL, baseline_side text NOT NULL,
    inputs_json text NOT NULL, report_json text NOT NULL, snapshot_sha256 text NOT NULL,
    operator text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, report_id, revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS reconciliation_reports_current_pg
    ON gaw_business.reconciliation_reports(project_id, lot_id, report_id) WHERE is_current = 1;

CREATE TABLE IF NOT EXISTS gaw_business.annotation_recognition_batches (
    project_id text NOT NULL, lot_id text NOT NULL, batch_id text NOT NULL,
    revision integer NOT NULL, is_current integer NOT NULL, run_id text NOT NULL,
    checkpoint_id text NOT NULL, checkpoint_revision integer NOT NULL,
    annotation_revision integer NOT NULL, input_sha256 text NOT NULL, state text NOT NULL,
    suggestions_json text NOT NULL DEFAULT '[]'::text,
    conflicts_json text NOT NULL DEFAULT '[]'::text,
    notices_json text NOT NULL DEFAULT '[]'::text,
    operator text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, batch_id, revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS annotation_batches_current_pg
    ON gaw_business.annotation_recognition_batches(project_id, lot_id, batch_id) WHERE is_current = 1;
"""

PHASE3_PG_BUSINESS_RLS_SQL = r"""
DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'lot_phase3_state','source_annotations','outline_cards','outline_revision_members','section_cross_refs',
    'table_templates','deviation_rows','ledger_milestones','reconciliation_reports',
    'annotation_recognition_batches'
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

PHASE4_PG_BUSINESS_SQL = r"""
ALTER TABLE gaw_business.tasks DROP CONSTRAINT IF EXISTS tasks_kind_check;
ALTER TABLE gaw_business.tasks ADD CONSTRAINT tasks_kind_check CHECK (kind IN (
    'start','rerun','export','annotation_recognition','template_extract',
    'deviation_assist','reconcile','paragraph_assist'
));
CREATE TABLE IF NOT EXISTS gaw_business.working_document_state (
    project_id text NOT NULL, lot_id text NOT NULL,
    document_revision integer NOT NULL DEFAULT 1, marks_revision integer NOT NULL DEFAULT 1,
    updated_at text NOT NULL, PRIMARY KEY (project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.document_block_versions (
    project_id text NOT NULL, lot_id text NOT NULL, document_kind text NOT NULL,
    document_id text NOT NULL, paragraph_id text NOT NULL, content_revision integer NOT NULL,
    block_kind text NOT NULL, target_kind text, target_id text, target_revision integer,
    body_revision integer, field text, paragraph_index integer NOT NULL,
    locator_json text NOT NULL DEFAULT '{}', content_digest text NOT NULL,
    is_current integer NOT NULL DEFAULT 1, is_tombstone integer NOT NULL DEFAULT 0,
    created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, document_kind, document_id, paragraph_id, content_revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS document_block_current_pg
    ON gaw_business.document_block_versions(project_id, lot_id, document_kind, document_id, paragraph_id)
    WHERE is_current = 1;
CREATE TABLE IF NOT EXISTS gaw_business.document_marks (
    project_id text NOT NULL, lot_id text NOT NULL, mark_id text NOT NULL,
    document_kind text NOT NULL, document_id text NOT NULL, target_kind text, target_id text,
    target_revision integer, paragraph_id text NOT NULL, paragraph_index integer NOT NULL,
    content_revision integer NOT NULL, quote text NOT NULL, locator_json text NOT NULL DEFAULT '{}', mark_type text NOT NULL,
    note text NOT NULL DEFAULT '', state text NOT NULL, revision integer NOT NULL DEFAULT 1,
    operator text NOT NULL, created_at text NOT NULL, updated_at text NOT NULL,
    resolved_by text, resolved_at text, resolution_reason text, resolved_content_revision integer,
    dismissed_by text, dismissed_at text,
    PRIMARY KEY (project_id, lot_id, mark_id)
);
CREATE INDEX IF NOT EXISTS document_marks_state_pg
    ON gaw_business.document_marks(project_id, lot_id, state, mark_type, mark_id);
CREATE TABLE IF NOT EXISTS gaw_business.document_assists (
    project_id text NOT NULL, lot_id text NOT NULL, assist_id text NOT NULL, task_id text,
    mode text NOT NULL, writing_register text NOT NULL, target_kind text NOT NULL,
    target_id text NOT NULL, base_revision integer NOT NULL, base_outline_revision integer NOT NULL,
    input_sha256 text NOT NULL, pack_id text NOT NULL, pack_version text NOT NULL, run_id text,
    instruction text NOT NULL DEFAULT '', linked_mark_ids_json text NOT NULL DEFAULT '[]',
    evidence_bindings_json text NOT NULL DEFAULT '{}', state text NOT NULL,
    revision integer NOT NULL DEFAULT 1, output_json text, findings_json text NOT NULL DEFAULT '[]',
    applied_revision text, previous_text_snapshot text, undone_by_revision text,
    operator text NOT NULL, applied_by text, applied_at text, created_at text NOT NULL,
    updated_at text NOT NULL, PRIMARY KEY (project_id, lot_id, assist_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.document_assist_targets (
    project_id text NOT NULL, lot_id text NOT NULL, assist_id text NOT NULL,
    ordinal integer NOT NULL, paragraph_id text NOT NULL, expected_revision integer NOT NULL,
    expected_content_revision integer NOT NULL, target_kind text NOT NULL, target_id text NOT NULL,
    target_revision integer NOT NULL,
    PRIMARY KEY (project_id, lot_id, assist_id, ordinal)
);
"""

PHASE4_PG_BUSINESS_RLS_SQL = r"""
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'working_document_state','document_block_versions','document_marks',
    'document_assists','document_assist_targets'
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

PHASE5_PG_BUSINESS_SQL = r"""
ALTER TABLE gaw_business.tasks DROP CONSTRAINT IF EXISTS tasks_kind_check;
ALTER TABLE gaw_business.tasks ADD CONSTRAINT tasks_kind_check CHECK (kind IN (
    'start','rerun','export','annotation_recognition','template_extract',
    'deviation_assist','reconcile','paragraph_assist',
    'phase2b_ingest','media_render','ocr_extract','vendor_reconciliation',
    'external_technical_review','whole_bid_assembly_qa'
));
CREATE TABLE IF NOT EXISTS gaw_business.phase2b_task_payloads (
    project_id text NOT NULL, lot_id text NOT NULL, task_id text NOT NULL,
    payload_json text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, task_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.phase2b_lot_state (
    project_id text NOT NULL, lot_id text NOT NULL,
    ledger_revision integer NOT NULL DEFAULT 1, intake_revision integer NOT NULL DEFAULT 1,
    policy_revision integer NOT NULL DEFAULT 1, require_assembly_review integer NOT NULL DEFAULT 0,
    updated_at text NOT NULL, PRIMARY KEY (project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.requirement_material_reviews (
    project_id text NOT NULL, lot_id text NOT NULL, item_id text NOT NULL, item_revision integer NOT NULL,
    material_owner text, deliverable_kind text, is_quote_stage_vendor_item integer NOT NULL DEFAULT 0,
    vendor_label text, state text NOT NULL, anchor_json text NOT NULL DEFAULT '{}',
    context_digest text NOT NULL, reviewed_by text, reviewed_at text, reason text NOT NULL DEFAULT '',
    audit_id text NOT NULL, created_at text NOT NULL, updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, item_id, item_revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.phase2b_ocr_units (
    project_id text NOT NULL, lot_id text NOT NULL, ocr_unit_id text NOT NULL, revision integer NOT NULL,
    source_doc_id text NOT NULL, physical_page_no integer NOT NULL, reading_order integer NOT NULL DEFAULT 0,
    extraction_method text NOT NULL, adapter_version text NOT NULL, model_id text,
    ocr_unverified integer NOT NULL DEFAULT 1, review_state text NOT NULL,
    raw_text text NOT NULL DEFAULT '', reviewed_text text, reviewed_by text, reviewed_at text,
    reason text NOT NULL DEFAULT '', audit_id text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, ocr_unit_id, revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.outline_media_attachments (
    project_id text NOT NULL, lot_id text NOT NULL, attachment_id text NOT NULL, revision integer NOT NULL,
    section_id text NOT NULL, card_revision integer NOT NULL, outline_revision integer NOT NULL,
    source_doc_id text NOT NULL, source_sha256 text NOT NULL, physical_pages_json text NOT NULL DEFAULT '[]',
    position integer NOT NULL DEFAULT 0, caption text NOT NULL DEFAULT '', state text NOT NULL,
    audit_id text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, attachment_id, revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.outline_media_revision_members (
    project_id text NOT NULL, lot_id text NOT NULL, outline_revision integer NOT NULL,
    attachment_id text NOT NULL, attachment_revision integer NOT NULL,
    PRIMARY KEY (project_id, lot_id, outline_revision, attachment_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.vendor_intake_batches (
    project_id text NOT NULL, lot_id text NOT NULL, batch_id text NOT NULL, revision integer NOT NULL,
    vendor_label text, received_on text NOT NULL, channel text NOT NULL DEFAULT '',
    note text NOT NULL DEFAULT '', state text NOT NULL DEFAULT 'open', operator text NOT NULL,
    audit_id text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, batch_id, revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.vendor_intake_files (
    project_id text NOT NULL, lot_id text NOT NULL, file_id text NOT NULL, batch_id text NOT NULL,
    source_doc_id text NOT NULL, source_sha256 text NOT NULL, media_type text NOT NULL,
    material_kind text NOT NULL, state text NOT NULL, replaces_file_ref text,
    operator text NOT NULL, audit_id text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, file_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.vendor_intake_requirement_links (
    project_id text NOT NULL, lot_id text NOT NULL, file_id text NOT NULL, req_id text NOT NULL,
    item_revision integer NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, file_id, req_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.phase2b_review_runs (
    project_id text NOT NULL, lot_id text NOT NULL, review_run_id text NOT NULL, review_kind text NOT NULL,
    report_revision integer NOT NULL DEFAULT 1, task_id text, ledger_revision integer NOT NULL,
    baseline_run_id text, pack_id text NOT NULL, pack_version text NOT NULL,
    rule_set_version text NOT NULL DEFAULT 'phase2b-det-v1', policy_revision integer NOT NULL DEFAULT 1,
    input_digest text NOT NULL, input_roles_json text NOT NULL DEFAULT '[]', state text NOT NULL,
    report_json text, unverified_scopes_json text NOT NULL DEFAULT '[]', operator text NOT NULL,
    created_at text NOT NULL, updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, review_run_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.phase2b_review_inputs (
    project_id text NOT NULL, lot_id text NOT NULL, review_run_id text NOT NULL, ordinal integer NOT NULL,
    input_role text NOT NULL, source_doc_id text, source_sha256 text, artifact_id text, artifact_sha256 text,
    created_at text NOT NULL, PRIMARY KEY (project_id, lot_id, review_run_id, ordinal)
);
CREATE TABLE IF NOT EXISTS gaw_business.phase2b_review_findings (
    project_id text NOT NULL, lot_id text NOT NULL, review_run_id text NOT NULL, finding_id text NOT NULL,
    rule_id text NOT NULL, finding_type text NOT NULL, severity text NOT NULL, req_id text,
    input_side text, baseline_location_json text NOT NULL DEFAULT '{}',
    input_location_json text NOT NULL DEFAULT '{}', redacted_excerpt text NOT NULL DEFAULT '',
    message text NOT NULL, suggested_fix text NOT NULL DEFAULT '', checked integer NOT NULL DEFAULT 1,
    in_reference_or_case_section integer NOT NULL DEFAULT 0, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, review_run_id, finding_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.phase2b_finding_dispositions (
    project_id text NOT NULL, lot_id text NOT NULL, review_run_id text NOT NULL, finding_id text NOT NULL,
    revision integer NOT NULL, report_revision integer NOT NULL, state text NOT NULL,
    reason text NOT NULL DEFAULT '', reviewed_by text NOT NULL, reviewed_at text NOT NULL,
    audit_id text NOT NULL,
    PRIMARY KEY (project_id, lot_id, review_run_id, finding_id, revision)
);
"""

PHASE5_PG_BUSINESS_RLS_SQL = r"""
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'phase2b_task_payloads','phase2b_lot_state','requirement_material_reviews','phase2b_ocr_units',
    'outline_media_attachments','outline_media_revision_members','vendor_intake_batches',
    'vendor_intake_files','vendor_intake_requirement_links','phase2b_review_runs',
    'phase2b_review_inputs','phase2b_review_findings','phase2b_finding_dispositions'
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

PHASE6_V11_BUSINESS_SQL = r"""
CREATE TABLE IF NOT EXISTS gaw_business.schema_migrations (
    version integer PRIMARY KEY,
    migration_name text NOT NULL,
    installed_at text NOT NULL
);
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (7, 'existing_phase2_v7_bootstrap', '2026-01-01T00:00:00Z')
ON CONFLICT (version) DO NOTHING;
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (8, 'v8_workbench', '2026-01-01T00:00:00Z')
ON CONFLICT (version) DO NOTHING;

CREATE TABLE IF NOT EXISTS gaw_business.lot_workbench_state (
    project_id text NOT NULL, lot_id text NOT NULL,
    mode text NOT NULL DEFAULT 'v11', baseline_revision integer NOT NULL DEFAULT 0,
    assignment_revision integer NOT NULL DEFAULT 0, intake_revision integer NOT NULL DEFAULT 0,
    deviation_revision integer NOT NULL DEFAULT 0, document_revision integer NOT NULL DEFAULT 0,
    current_assembly_id text, current_assembly_revision integer NOT NULL DEFAULT 0,
    deadline_at text, deadline_revision integer NOT NULL DEFAULT 0,
    temporary_owner text, expires_at text, operator text NOT NULL, updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.workbench_resumes (
    project_id text NOT NULL, lot_id text NOT NULL, actor_subject text NOT NULL,
    module text NOT NULL, entity_id text, updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, actor_subject)
);
CREATE TABLE IF NOT EXISTS gaw_business.workbench_commands (
    project_id text NOT NULL, lot_id text NOT NULL, actor_subject text NOT NULL,
    command text NOT NULL, operation_key text NOT NULL, request_digest text NOT NULL,
    receipt_json text NOT NULL, task_id text, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, actor_subject, command, operation_key)
);
CREATE TABLE IF NOT EXISTS gaw_business.quick_workspaces (
    project_id text NOT NULL, lot_id text NOT NULL, actor_subject text NOT NULL,
    purpose text NOT NULL, operation_key text NOT NULL, expires_at text NOT NULL,
    promoted integer NOT NULL DEFAULT 0, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id), UNIQUE (actor_subject, purpose, operation_key)
);
CREATE TABLE IF NOT EXISTS gaw_business.workbench_tasks (
    project_id text NOT NULL, lot_id text NOT NULL, task_id text NOT NULL,
    kind text NOT NULL, zone_id text NOT NULL, state text NOT NULL,
    revision integer NOT NULL, progress_json text, result_json text, error_json text,
    subject_type text, subject_id text, actor_subject text NOT NULL,
    operation_key text NOT NULL, created_at text NOT NULL, updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, task_id), UNIQUE (project_id, lot_id, actor_subject, operation_key)
);
CREATE TABLE IF NOT EXISTS gaw_business.workbench_task_events (
    project_id text NOT NULL, lot_id text NOT NULL, task_id text NOT NULL,
    event_id text NOT NULL, revision integer NOT NULL, event_type text NOT NULL,
    state text NOT NULL, payload_json text NOT NULL, occurred_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, task_id, event_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.workbench_zone_locks (
    project_id text NOT NULL, lot_id text NOT NULL, zone_id text NOT NULL,
    task_id text NOT NULL, epoch bigint NOT NULL DEFAULT 1, lease_until text NOT NULL,
    updated_at text NOT NULL, PRIMARY KEY (project_id, lot_id, zone_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.v11_requirements (
    project_id text NOT NULL, lot_id text NOT NULL, req_id text NOT NULL,
    revision integer NOT NULL, requirement_level text NOT NULL, original_marker text,
    clause_label text, title text NOT NULL, source_doc_id text NOT NULL,
    source_version integer NOT NULL, source_sha256 text NOT NULL, source_quote text NOT NULL,
    score_points text, level_needs_review integer NOT NULL DEFAULT 0,
    change_kind text NOT NULL DEFAULT 'unchanged', is_current integer NOT NULL DEFAULT 1,
    body_json text NOT NULL, operator text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, req_id, revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.document_previews (
    project_id text NOT NULL, lot_id text NOT NULL, preview_id text NOT NULL,
    source_doc_id text, source_version integer, original_sha256 text, artifact_id text,
    pdf_artifact_id text NOT NULL, pdf_sha256 text NOT NULL, renderer_version text NOT NULL,
    sanitizer_mode text NOT NULL, sanitizer_version text NOT NULL, font_profile text NOT NULL,
    preview_format_version text NOT NULL, indexer_version text NOT NULL,
    page_count integer NOT NULL, notice_json text, operator text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, preview_id), UNIQUE (project_id, lot_id, pdf_artifact_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.document_anchors (
    project_id text NOT NULL, lot_id text NOT NULL, anchor_id text NOT NULL,
    preview_id text NOT NULL, subject_type text NOT NULL, subject_id text NOT NULL,
    subject_revision integer NOT NULL, page integer, method text NOT NULL,
    rects_json text NOT NULL, quote text, operator text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, anchor_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.addendum_changes (
    project_id text NOT NULL, lot_id text NOT NULL, addendum_id text NOT NULL,
    change_id text NOT NULL, source_doc_id text NOT NULL, baseline_revision integer NOT NULL,
    req_id text, old_revision integer, change_kind text NOT NULL, match_state text NOT NULL,
    new_quote text, state text NOT NULL, operator text NOT NULL, approver text, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, addendum_id, change_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.workbench_impacts (
    project_id text NOT NULL, lot_id text NOT NULL, addendum_id text NOT NULL,
    req_id text NOT NULL, module text NOT NULL, target_id text NOT NULL,
    target_revision integer NOT NULL, old_requirement_revision integer,
    new_requirement_revision integer, state text NOT NULL, created_at text NOT NULL, resolved_at text,
    PRIMARY KEY (project_id, lot_id, addendum_id, req_id, module, target_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.vendor_parties (
    project_id text NOT NULL, lot_id text NOT NULL, vendor_id text NOT NULL,
    display_name text NOT NULL, normalized_name text NOT NULL, operator text NOT NULL,
    created_at text NOT NULL, PRIMARY KEY (project_id, lot_id, vendor_id),
    UNIQUE (project_id, lot_id, normalized_name)
);
CREATE TABLE IF NOT EXISTS gaw_business.vendor_batches_v11 (
    project_id text NOT NULL, lot_id text NOT NULL, vendor_id text NOT NULL,
    batch_id text NOT NULL, revision integer NOT NULL, state text NOT NULL,
    received_at text NOT NULL, operator text NOT NULL,
    PRIMARY KEY (project_id, lot_id, batch_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.vendor_files_v11 (
    project_id text NOT NULL, lot_id text NOT NULL, vendor_id text NOT NULL,
    file_id text NOT NULL, batch_id text NOT NULL, revision integer NOT NULL,
    display_name text NOT NULL, source_doc_id text, source_sha256 text,
    material_kind text NOT NULL, requirement_ids_json text NOT NULL DEFAULT '[]',
    state text NOT NULL, risks_json text NOT NULL DEFAULT '[]', risk_summary text,
    return_reason text, replaces_file_id text, preview_id text, error_json text,
    operator text NOT NULL, approver text, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, file_id, revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.vendor_assignments_v11 (
    project_id text NOT NULL, lot_id text NOT NULL, req_id text NOT NULL,
    requirement_revision integer NOT NULL, owner text NOT NULL, vendor_id text,
    material_kind text, state text NOT NULL, updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, req_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.deviation_rows_v11 (
    project_id text NOT NULL, lot_id text NOT NULL, row_id text NOT NULL,
    revision integer NOT NULL, req_id text, requirement_revision integer,
    response_text text NOT NULL DEFAULT '', verdict text NOT NULL,
    evidence_ids_json text NOT NULL DEFAULT '[]', vendor_anchors_json text NOT NULL DEFAULT '[]',
    needs_sync integer NOT NULL DEFAULT 0, body_json text NOT NULL DEFAULT '{}',
    operator text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, row_id, revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.deviation_imports (
    project_id text NOT NULL, lot_id text NOT NULL, import_id text NOT NULL,
    revision integer NOT NULL, base_deviation_revision integer NOT NULL,
    source_doc_id text, status text NOT NULL, operator text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, import_id, revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.deviation_import_diffs (
    project_id text NOT NULL, lot_id text NOT NULL, import_id text NOT NULL,
    diff_id text NOT NULL, row_id text, base_row_revision integer, match_state text NOT NULL,
    proposal_json text NOT NULL, risks_json text NOT NULL DEFAULT '[]',
    decided_action text, decided_row_id text, operator text, decided_at text,
    PRIMARY KEY (project_id, lot_id, import_id, diff_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.document_modules (
    project_id text NOT NULL, lot_id text NOT NULL, module_id text NOT NULL,
    kind text NOT NULL, parent_module_id text, ordinal integer NOT NULL,
    current_revision integer NOT NULL, state text NOT NULL, operator text NOT NULL,
    created_at text NOT NULL, PRIMARY KEY (project_id, lot_id, module_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.document_module_revisions (
    project_id text NOT NULL, lot_id text NOT NULL, module_id text NOT NULL,
    revision integer NOT NULL, title text NOT NULL, state text NOT NULL,
    artifact_id text, source_refs_json text NOT NULL DEFAULT '[]',
    blocks_index_json text NOT NULL DEFAULT '[]', operator text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, module_id, revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.assembly_versions (
    project_id text NOT NULL, lot_id text NOT NULL, assembly_id text NOT NULL,
    revision integer NOT NULL, version_no integer NOT NULL, parent_assembly_id text,
    parent_revision integer, previous_revision integer, baseline_revision integer NOT NULL,
    document_revision integer NOT NULL, artifact_id text NOT NULL, preview_id text,
    report_id text NOT NULL, placeholders_json text NOT NULL DEFAULT '[]',
    summary_json text NOT NULL DEFAULT '{}', operator text NOT NULL, approver text,
    created_at text NOT NULL, PRIMARY KEY (project_id, lot_id, assembly_id, revision),
    UNIQUE (project_id, lot_id, assembly_id, version_no, revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.assembly_version_members (
    project_id text NOT NULL, lot_id text NOT NULL, assembly_id text NOT NULL,
    revision integer NOT NULL, module_id text NOT NULL, module_revision integer NOT NULL,
    selection_mode text NOT NULL, ordinal integer NOT NULL,
    PRIMARY KEY (project_id, lot_id, assembly_id, revision, module_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.assembly_edit_revisions (
    project_id text NOT NULL, lot_id text NOT NULL, assembly_id text NOT NULL,
    document_revision integer NOT NULL, base_assembly_revision integer NOT NULL,
    artifact_id text NOT NULL, blocks_index_json text NOT NULL DEFAULT '[]',
    operator text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, assembly_id, document_revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.editor_documents (
    project_id text NOT NULL, lot_id text NOT NULL, target_kind text NOT NULL,
    target_id text NOT NULL, revision integer NOT NULL, artifact_id text NOT NULL,
    blocks_json text NOT NULL DEFAULT '[]', operator text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, target_kind, target_id, revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.rewrite_suggestions (
    project_id text NOT NULL, lot_id text NOT NULL, target_kind text NOT NULL,
    target_id text NOT NULL, suggestion_id text NOT NULL, document_revision integer NOT NULL,
    selection_json text NOT NULL, instruction text NOT NULL, original_text text NOT NULL,
    proposed_text text NOT NULL, diff_json text NOT NULL, risks_json text NOT NULL DEFAULT '[]',
    state text NOT NULL, expires_at text NOT NULL, operator text NOT NULL, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, target_kind, target_id, suggestion_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.compliance_runs (
    project_id text NOT NULL, lot_id text NOT NULL, report_id text NOT NULL,
    revision integer NOT NULL, mode text NOT NULL, baseline_revision integer,
    compliance_redlines_locked integer NOT NULL DEFAULT 1,
    standalone_quick integer NOT NULL DEFAULT 0, input_refs_json text NOT NULL,
    cards_json text NOT NULL, unchecked_count integer NOT NULL DEFAULT 0,
    unchecked_scope_json text NOT NULL DEFAULT '[]', state text NOT NULL,
    operator text NOT NULL, created_at text NOT NULL, updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, report_id, revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.compliance_findings (
    project_id text NOT NULL, lot_id text NOT NULL, report_id text NOT NULL,
    report_revision integer NOT NULL, finding_id text NOT NULL,
    finding_revision integer NOT NULL, kind text NOT NULL, title text NOT NULL,
    reason text NOT NULL, next_step text NOT NULL, tender_anchors_json text NOT NULL DEFAULT '[]',
    bid_anchors_json text NOT NULL DEFAULT '[]', disposition text NOT NULL DEFAULT 'open',
    actions_json text NOT NULL DEFAULT '[]', technical_json text NOT NULL DEFAULT '{}',
    PRIMARY KEY (project_id, lot_id, report_id, finding_id, finding_revision)
);
CREATE TABLE IF NOT EXISTS gaw_business.override_challenges (
    project_id text NOT NULL, lot_id text NOT NULL, challenge_id text NOT NULL,
    action text NOT NULL, target_type text NOT NULL, target_id text NOT NULL,
    target_revision integer NOT NULL, risk_summary text NOT NULL, risks_json text NOT NULL DEFAULT '[]',
    statement_text text NOT NULL, statement_version text NOT NULL DEFAULT 'v1.1',
    command_digest text NOT NULL, risk_digest text NOT NULL, operation_key text NOT NULL,
    operator text NOT NULL, expires_at text NOT NULL, bound_task_id text,
    consumed_at text, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, challenge_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.override_audit_log (
    project_id text NOT NULL, lot_id text NOT NULL, sequence integer NOT NULL,
    audit_id text NOT NULL, challenge_id text NOT NULL, occurred_at text NOT NULL,
    operator text NOT NULL, approver text NOT NULL,
    action text NOT NULL CHECK (action IN ('replace_ai_text','replace_existing_version',
                                           'qualify_risky_vendor_material','export_deviation_with_pending')),
    target_type text NOT NULL, target_id text NOT NULL, target_revision integer NOT NULL,
    risk_summary text NOT NULL, statement_text text NOT NULL, statement_version text NOT NULL,
    acknowledged integer NOT NULL CHECK (acknowledged = 1), note text NOT NULL DEFAULT '',
    request_digest text NOT NULL, prev_hash text NOT NULL, entry_hash text NOT NULL,
    PRIMARY KEY (project_id, lot_id, sequence),
    UNIQUE (project_id, lot_id, audit_id), UNIQUE (project_id, lot_id, challenge_id)
);
CREATE INDEX IF NOT EXISTS v11_requirements_current_idx
    ON gaw_business.v11_requirements(project_id, lot_id, requirement_level, is_current);
CREATE OR REPLACE FUNCTION gaw_business.reject_override_audit_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'override_audit_log is append-only';
END $$;
DROP TRIGGER IF EXISTS override_audit_no_update_delete ON gaw_business.override_audit_log;
CREATE TRIGGER override_audit_no_update_delete
    BEFORE UPDATE OR DELETE ON gaw_business.override_audit_log
    FOR EACH ROW EXECUTE FUNCTION gaw_business.reject_override_audit_mutation();
DROP TRIGGER IF EXISTS override_audit_no_truncate ON gaw_business.override_audit_log;
CREATE TRIGGER override_audit_no_truncate
    BEFORE TRUNCATE ON gaw_business.override_audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION gaw_business.reject_override_audit_mutation();

INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (9, 'v9_llm_audit_and_task_leases', '2026-12-01T00:00:00Z')
ON CONFLICT (version) DO NOTHING;

ALTER TABLE gaw_business.workbench_tasks ADD COLUMN IF NOT EXISTS owner_epoch bigint NOT NULL DEFAULT 0;
ALTER TABLE gaw_business.workbench_tasks ADD COLUMN IF NOT EXISTS lease_until text;
ALTER TABLE gaw_business.workbench_tasks ADD COLUMN IF NOT EXISTS started_at text;
CREATE INDEX IF NOT EXISTS workbench_tasks_claim_pg
    ON gaw_business.workbench_tasks(state, lease_until, updated_at);
CREATE TABLE IF NOT EXISTS gaw_business.workbench_task_inputs (
    project_id text NOT NULL, lot_id text NOT NULL, task_id text NOT NULL,
    actor_subject text NOT NULL, kind text NOT NULL, blob_id text NOT NULL,
    blob_path text NOT NULL, sha256 text NOT NULL, size_bytes bigint NOT NULL,
    command_json text NOT NULL, max_bytes bigint NOT NULL, max_expanded_bytes bigint NOT NULL,
    created_at text NOT NULL, PRIMARY KEY (project_id, lot_id, task_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.llm_invocation_logs (
    log_id text PRIMARY KEY, project_id text NOT NULL, lot_id text NOT NULL,
    slot text NOT NULL, provider_id text, model_id text, status text NOT NULL,
    error_code text, input_tokens bigint, output_tokens bigint, latency_ms bigint,
    created_at text NOT NULL
);
CREATE INDEX IF NOT EXISTS llm_invocation_scope_time_pg
    ON gaw_business.llm_invocation_logs(project_id, lot_id, created_at);
CREATE TABLE IF NOT EXISTS gaw_business.llm_invocation_outbox (
    log_id text PRIMARY KEY, project_id text NOT NULL, lot_id text NOT NULL, delivered_at text
);
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (10, 'v10_slice2_tender_deviation', '2026-12-02T00:00:00Z') ON CONFLICT (version) DO NOTHING;
ALTER TABLE gaw_business.deviation_imports ADD COLUMN IF NOT EXISTS source_version integer;
ALTER TABLE gaw_business.deviation_imports ADD COLUMN IF NOT EXISTS source_sha256 text;
ALTER TABLE gaw_business.deviation_imports ADD COLUMN IF NOT EXISTS baseline_revision integer;
CREATE TABLE IF NOT EXISTS gaw_business.tender_timelines (
  project_id text NOT NULL, lot_id text NOT NULL, baseline_revision integer NOT NULL,
  extracted_clarification_deadline text, extracted_bid_deadline text, extracted_submission_mode text,
  extracted_presentation_required integer, extracted_bid_validity_days integer, manual_json text NOT NULL DEFAULT '{}',
  source_quotes_json text NOT NULL DEFAULT '[]', conflicts_json text NOT NULL DEFAULT '[]',
  operator text NOT NULL, created_at text NOT NULL, PRIMARY KEY(project_id,lot_id,baseline_revision));
CREATE TABLE IF NOT EXISTS gaw_business.tender_source_pairs (
  project_id text NOT NULL, lot_id text NOT NULL, source_doc_id text NOT NULL, source_version integer NOT NULL,
  companion_source_doc_id text NOT NULL, companion_version integer NOT NULL, companion_sha256 text NOT NULL,
  created_at text NOT NULL, PRIMARY KEY(project_id,lot_id,source_doc_id,source_version));
CREATE TABLE IF NOT EXISTS gaw_business.tender_preview_text_pages (
  project_id text NOT NULL, lot_id text NOT NULL, preview_id text NOT NULL, index_version text NOT NULL,
  page integer NOT NULL, pdf_sha256 text NOT NULL, payload_json text NOT NULL, created_at text NOT NULL,
  PRIMARY KEY(project_id,lot_id,preview_id,index_version,page));
CREATE TABLE IF NOT EXISTS gaw_business.tender_requirement_locators (
  project_id text NOT NULL, lot_id text NOT NULL, req_id text NOT NULL, revision integer NOT NULL,
  locator_json text NOT NULL, PRIMARY KEY(project_id,lot_id,req_id,revision));
CREATE TABLE IF NOT EXISTS gaw_business.tender_addenda_v12 (
  project_id text NOT NULL, lot_id text NOT NULL, addendum_id text NOT NULL, revision integer NOT NULL,
  source_ref_json text NOT NULL, baseline_revision integer NOT NULL, changes_json text NOT NULL DEFAULT '[]',
  timeline_json text, state text NOT NULL DEFAULT 'candidate', operator text NOT NULL, created_at text NOT NULL,
  PRIMARY KEY(project_id,lot_id,addendum_id,revision));
CREATE TABLE IF NOT EXISTS gaw_business.tender_addendum_change_details (
  project_id text NOT NULL, lot_id text NOT NULL, addendum_id text NOT NULL, revision integer NOT NULL,
  change_id text NOT NULL, change_type text NOT NULL, target_section_path text, original_quote text,
  addendum_quote text, impact_summary text, affected_surfaces_json text NOT NULL DEFAULT '[]',
  details_json text NOT NULL DEFAULT '{}', state text NOT NULL DEFAULT 'candidate',
  PRIMARY KEY(project_id,lot_id,addendum_id,revision,change_id));
CREATE TABLE IF NOT EXISTS gaw_business.deviation_current (
  project_id text NOT NULL, lot_id text NOT NULL, row_id text NOT NULL, current_revision integer NOT NULL,
  level_rank integer NOT NULL, owner text, readiness text, verdict text, is_deleted integer NOT NULL DEFAULT 0,
  display_order integer NOT NULL, search_text text NOT NULL DEFAULT '', deleted_batch_id text, merged_into text,
  PRIMARY KEY(project_id,lot_id,row_id));
CREATE TABLE IF NOT EXISTS gaw_business.deviation_edit_batches (
  project_id text NOT NULL, lot_id text NOT NULL, batch_id text NOT NULL, kind text NOT NULL,
  actor text NOT NULL, operation_key text NOT NULL, base_revision integer NOT NULL, target_revision integer NOT NULL,
  reason text, members_json text NOT NULL, created_at text NOT NULL,
  PRIMARY KEY(project_id,lot_id,batch_id));
CREATE TABLE IF NOT EXISTS gaw_business.deviation_audit_events (
  project_id text NOT NULL, lot_id text NOT NULL, event_id text NOT NULL, row_id text, event_type text NOT NULL,
  payload_json text NOT NULL, operator text NOT NULL, created_at text NOT NULL,
  PRIMARY KEY(project_id,lot_id,event_id));
CREATE TABLE IF NOT EXISTS gaw_business.workbench_task_input_parts (
  project_id text NOT NULL, lot_id text NOT NULL, task_id text NOT NULL, part_role text NOT NULL,
  blob_id text NOT NULL, blob_path text NOT NULL, size_bytes bigint NOT NULL, sha256 text NOT NULL,
  created_at text NOT NULL, PRIMARY KEY(project_id,lot_id,task_id,part_role));
CREATE OR REPLACE FUNCTION gaw_business.reject_deviation_audit_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'deviation_audit_events is append-only';
END $$;
DROP TRIGGER IF EXISTS deviation_audit_no_update_delete ON gaw_business.deviation_audit_events;
CREATE TRIGGER deviation_audit_no_update_delete
    BEFORE UPDATE OR DELETE ON gaw_business.deviation_audit_events
    FOR EACH ROW EXECUTE FUNCTION gaw_business.reject_deviation_audit_mutation();
DROP TRIGGER IF EXISTS deviation_audit_no_truncate ON gaw_business.deviation_audit_events;
CREATE TRIGGER deviation_audit_no_truncate
    BEFORE TRUNCATE ON gaw_business.deviation_audit_events
    FOR EACH STATEMENT EXECUTE FUNCTION gaw_business.reject_deviation_audit_mutation();
ALTER TABLE gaw_business.vendor_parties ADD COLUMN IF NOT EXISTS revision integer NOT NULL DEFAULT 1;
ALTER TABLE gaw_business.vendor_parties ADD COLUMN IF NOT EXISTS deleted_at text;
ALTER TABLE gaw_business.vendor_assignments_v11 ADD COLUMN IF NOT EXISTS material_responsibility text;
ALTER TABLE gaw_business.vendor_files_v11 ADD COLUMN IF NOT EXISTS verification_json text;
ALTER TABLE gaw_business.document_previews ADD COLUMN IF NOT EXISTS image_artifact_id text;
ALTER TABLE gaw_business.lot_workbench_state ADD COLUMN IF NOT EXISTS outline_revision integer NOT NULL DEFAULT 0;
ALTER TABLE gaw_business.document_modules ADD COLUMN IF NOT EXISTS outline_removed_at text;
ALTER TABLE gaw_business.document_module_revisions ADD COLUMN IF NOT EXISTS outline_meta_json text;
ALTER TABLE gaw_business.editor_documents ADD COLUMN IF NOT EXISTS composition_json text;
ALTER TABLE gaw_business.editor_documents ADD COLUMN IF NOT EXISTS body_links_json text NOT NULL DEFAULT '[]';
ALTER TABLE gaw_business.rewrite_suggestions ADD COLUMN IF NOT EXISTS rewrite_meta_json text;
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (11, 'v11_slice3_outline_vendor_preview', '2026-12-03T00:00:00Z')
ON CONFLICT (version) DO NOTHING;
ALTER TABLE gaw_business.compliance_runs ADD COLUMN IF NOT EXISTS graph_thread_id text;
ALTER TABLE gaw_business.compliance_runs ADD COLUMN IF NOT EXISTS graph_state_json text NOT NULL DEFAULT '{}';
ALTER TABLE gaw_business.compliance_runs ADD COLUMN IF NOT EXISTS unverified_scope_json text NOT NULL DEFAULT '[]';
ALTER TABLE gaw_business.compliance_runs ADD COLUMN IF NOT EXISTS target_files_json text NOT NULL DEFAULT '[]';
ALTER TABLE gaw_business.compliance_runs ADD COLUMN IF NOT EXISTS fallback_mode text;
ALTER TABLE gaw_business.llm_invocation_logs ADD COLUMN IF NOT EXISTS prompt_override_applied boolean NOT NULL DEFAULT false;
ALTER TABLE gaw_business.llm_invocation_logs ADD COLUMN IF NOT EXISTS prompt_override_slot text;
ALTER TABLE gaw_business.llm_invocation_logs ADD COLUMN IF NOT EXISTS prompt_override_sha12 text;
ALTER TABLE gaw_business.llm_invocation_logs ADD COLUMN IF NOT EXISTS prompt_settings_revision integer;
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (13, 'v13_writing_prompt_audit', '2026-12-04T00:00:00Z')
ON CONFLICT (version) DO NOTHING;
ALTER TABLE gaw_business.llm_invocation_logs ADD COLUMN IF NOT EXISTS trace_id text;
ALTER TABLE gaw_business.llm_invocation_logs ADD COLUMN IF NOT EXISTS span_id text;
ALTER TABLE gaw_business.override_audit_log ADD COLUMN IF NOT EXISTS trace_id text;
ALTER TABLE gaw_business.override_audit_log ADD COLUMN IF NOT EXISTS span_id text;
ALTER TABLE gaw_business.override_audit_log ADD COLUMN IF NOT EXISTS hash_version integer NOT NULL DEFAULT 1;
CREATE TABLE IF NOT EXISTS gaw_business.review_quote_cache (
    project_id text NOT NULL, lot_id text NOT NULL, report_id text NOT NULL,
    finding_id text NOT NULL, quote_json text NOT NULL DEFAULT '{}',
    updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, report_id, finding_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES gaw_business.lots(project_id, lot_id)
);
ALTER TABLE gaw_business.review_quote_cache ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.review_quote_cache FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS review_quote_cache_scope ON gaw_business.review_quote_cache;
CREATE POLICY review_quote_cache_scope ON gaw_business.review_quote_cache USING
    (project_id = current_setting('gaw.project_id', true)
     AND lot_id = current_setting('gaw.lot_id', true))
WITH CHECK (project_id = current_setting('gaw.project_id', true)
     AND lot_id = current_setting('gaw.lot_id', true));
CREATE TABLE IF NOT EXISTS gaw_business.copilot_sessions (
    project_id text NOT NULL, lot_id text NOT NULL, session_id text NOT NULL, actor_subject text NOT NULL,
    title text NOT NULL DEFAULT '', initial_client_message_id text, active_turn_id text,
    turn_lease_until text, lease_owner text, created_at text NOT NULL, updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, session_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES gaw_business.lots(project_id, lot_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS copilot_sessions_initial_client ON gaw_business.copilot_sessions(project_id, lot_id, actor_subject, initial_client_message_id) WHERE initial_client_message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS copilot_sessions_actor_time ON gaw_business.copilot_sessions(project_id, lot_id, actor_subject, updated_at, session_id);
CREATE TABLE IF NOT EXISTS gaw_business.copilot_messages (
    project_id text NOT NULL, lot_id text NOT NULL, session_id text NOT NULL, message_id text NOT NULL,
    seq integer NOT NULL CHECK (seq > 0), actor_subject text NOT NULL, turn_id text NOT NULL,
    client_message_id text, request_digest text, role text NOT NULL CHECK (role IN ('user','assistant')),
    state text NOT NULL CHECK (state IN ('pending','streaming','complete','completed','interrupted','failed')),
    text text NOT NULL DEFAULT '', citations_json text NOT NULL DEFAULT '[]',
    draft_suggestions_json text NOT NULL DEFAULT '[]', quick_command_id text, created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, session_id, message_id), UNIQUE (project_id, lot_id, session_id, seq),
    UNIQUE (project_id, lot_id, session_id, client_message_id, role),
    FOREIGN KEY (project_id, lot_id, session_id) REFERENCES gaw_business.copilot_sessions(project_id, lot_id, session_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS copilot_messages_actor_seq ON gaw_business.copilot_messages(project_id, lot_id, session_id, actor_subject, seq);
ALTER TABLE gaw_business.copilot_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.copilot_sessions FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.copilot_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.copilot_messages FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS copilot_sessions_scope ON gaw_business.copilot_sessions;
CREATE POLICY copilot_sessions_scope ON gaw_business.copilot_sessions USING (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true) AND actor_subject = current_setting('gaw.subject', true)) WITH CHECK (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true) AND actor_subject = current_setting('gaw.subject', true));
DROP POLICY IF EXISTS copilot_messages_scope ON gaw_business.copilot_messages;
CREATE POLICY copilot_messages_scope ON gaw_business.copilot_messages USING (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true) AND actor_subject = current_setting('gaw.subject', true)) WITH CHECK (project_id = current_setting('gaw.project_id', true) AND lot_id = current_setting('gaw.lot_id', true) AND actor_subject = current_setting('gaw.subject', true));
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (12, 'v12_slice4_review_copilot_graph', '2026-12-04T00:00:00Z')
ON CONFLICT (version) DO NOTHING;

CREATE TABLE IF NOT EXISTS gaw_business.tender_chapter_map (
    project_id text NOT NULL, lot_id text NOT NULL, source_doc_id text NOT NULL,
    source_version integer NOT NULL CHECK (source_version > 0), chapter_id text NOT NULL,
    parent_id text, path text NOT NULL, ordinal_start integer NOT NULL CHECK (ordinal_start >= 0),
    ordinal_end integer NOT NULL CHECK (ordinal_end >= ordinal_start),
    classification text NOT NULL CHECK (classification IN ('technical_core','commercial_core','template_skip')),
    classification_source text NOT NULL DEFAULT 'rule',
    source_ranges_json text NOT NULL DEFAULT '[]', template_anchors_json text NOT NULL DEFAULT '[]',
    revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
    PRIMARY KEY (project_id,lot_id,source_doc_id,source_version,chapter_id),
    FOREIGN KEY (project_id,lot_id) REFERENCES gaw_business.lots(project_id,lot_id)
);
CREATE INDEX IF NOT EXISTS tender_chapter_map_order_pg
    ON gaw_business.tender_chapter_map(project_id,lot_id,source_doc_id,source_version,ordinal_start,chapter_id);
CREATE OR REPLACE VIEW gaw_business.tender_chapters_v11 WITH (security_invoker = true) AS
    SELECT project_id,lot_id,source_doc_id,source_version,chapter_id,parent_id,
           path AS chapter_path,ordinal_start,ordinal_end,classification,
           classification_source,source_ranges_json,template_anchors_json,revision
    FROM gaw_business.tender_chapter_map;
ALTER TABLE gaw_business.v11_requirements ADD COLUMN IF NOT EXISTS chapter_id text;
ALTER TABLE gaw_business.v11_requirements ADD COLUMN IF NOT EXISTS chapter_path text;
ALTER TABLE gaw_business.v11_requirements ADD COLUMN IF NOT EXISTS requirement_domain text NOT NULL DEFAULT 'technical'
    CHECK (requirement_domain IN ('technical','commercial'));
ALTER TABLE gaw_business.v11_requirements ADD COLUMN IF NOT EXISTS product_group text;
ALTER TABLE gaw_business.v11_requirements ADD COLUMN IF NOT EXISTS vendor_scope text;
ALTER TABLE gaw_business.v11_requirements ADD COLUMN IF NOT EXISTS material_kind text;
ALTER TABLE gaw_business.v11_requirements ADD COLUMN IF NOT EXISTS source_order integer;
ALTER TABLE gaw_business.v11_requirements ADD COLUMN IF NOT EXISTS domain_needs_review integer NOT NULL DEFAULT 0;
ALTER TABLE gaw_business.deviation_rows_v11 ADD COLUMN IF NOT EXISTS domain text NOT NULL DEFAULT 'technical'
    CHECK (domain IN ('technical','commercial'));
ALTER TABLE gaw_business.deviation_current ADD COLUMN IF NOT EXISTS domain text NOT NULL DEFAULT 'technical'
    CHECK (domain IN ('technical','commercial'));
ALTER TABLE gaw_business.llm_invocation_logs ADD COLUMN IF NOT EXISTS reasoning_tokens integer;
ALTER TABLE gaw_business.llm_invocation_logs ADD COLUMN IF NOT EXISTS task_id text;
ALTER TABLE gaw_business.llm_invocation_logs ADD COLUMN IF NOT EXISTS task_call_kind text;
CREATE TABLE IF NOT EXISTS gaw_business.domain_backfill_v16 (
    project_id text NOT NULL, lot_id text NOT NULL, backfilled_at text NOT NULL DEFAULT '2026-12-07T00:00:00Z',
    PRIMARY KEY(project_id,lot_id)
);
ALTER TABLE gaw_business.lots NO FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.v11_requirements NO FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.deviation_rows_v11 NO FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.deviation_current NO FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.deviation_imports NO FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.domain_backfill_v16 NO FORCE ROW LEVEL SECURITY;
UPDATE gaw_business.v11_requirements
SET chapter_path = COALESCE(chapter_path, (body_json::jsonb)->>'section_path', clause_label),
    source_order = COALESCE(source_order,
        COALESCE(NULLIF(regexp_replace(req_id, '[^0-9]', '', 'g'), '')::integer, 0)),
    requirement_domain = CASE
        WHEN lower(COALESCE((body_json::jsonb)->>'section_path', clause_label, '')) ~ '(商务|资格|合同|报价|评审)'
        THEN 'commercial' ELSE requirement_domain END,
    domain_needs_review = CASE
        WHEN (body_json::jsonb)->>'section_path' IS NULL AND clause_label IS NULL THEN 1
        ELSE domain_needs_review END
WHERE NOT EXISTS (
    SELECT 1 FROM gaw_business.domain_backfill_v16 b
    WHERE b.project_id=v11_requirements.project_id AND b.lot_id=v11_requirements.lot_id
)
  AND NOT EXISTS (
    SELECT 1 FROM gaw_business.schema_migrations WHERE version >= 14
  );
UPDATE gaw_business.deviation_rows_v11 d
SET domain = COALESCE((
    SELECT r.requirement_domain FROM gaw_business.v11_requirements r
    WHERE r.project_id=d.project_id AND r.lot_id=d.lot_id AND r.req_id=d.req_id
      AND r.revision=d.requirement_revision LIMIT 1), 'technical')
WHERE NOT EXISTS (
    SELECT 1 FROM gaw_business.domain_backfill_v16 b
    WHERE b.project_id=d.project_id AND b.lot_id=d.lot_id
)
  AND NOT EXISTS (
    SELECT 1 FROM gaw_business.schema_migrations WHERE version >= 14
  );
UPDATE gaw_business.deviation_current c
SET domain = COALESCE((
    SELECT d.domain FROM gaw_business.deviation_rows_v11 d
    WHERE d.project_id=c.project_id AND d.lot_id=c.lot_id AND d.row_id=c.row_id
    ORDER BY d.revision DESC LIMIT 1), 'technical')
WHERE NOT EXISTS (
    SELECT 1 FROM gaw_business.domain_backfill_v16 b
    WHERE b.project_id=c.project_id AND b.lot_id=c.lot_id
)
  AND NOT EXISTS (
    SELECT 1 FROM gaw_business.schema_migrations WHERE version >= 14
  );
ALTER TABLE gaw_business.lots FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.v11_requirements FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.deviation_rows_v11 FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.deviation_current FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.deviation_imports FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.domain_backfill_v16 FORCE ROW LEVEL SECURITY;
CREATE INDEX IF NOT EXISTS v11_requirements_domain_order_pg
    ON gaw_business.v11_requirements(project_id,lot_id,is_current,requirement_domain,source_order,req_id);
CREATE INDEX IF NOT EXISTS deviation_current_domain_order_pg
    ON gaw_business.deviation_current(project_id,lot_id,domain,is_deleted,display_order,row_id);
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (14, 'v14_tender_domains', '2026-12-05T00:00:00Z')
ON CONFLICT (version) DO NOTHING;
CREATE TABLE IF NOT EXISTS gaw_business.vendor_product_allocations (
  project_id text NOT NULL, lot_id text NOT NULL, product_group text NOT NULL,
  vendor_id text NOT NULL, include_common_vendor integer NOT NULL DEFAULT 1,
  operation_key text NOT NULL, updated_at text NOT NULL,
  PRIMARY KEY(project_id,lot_id,product_group),
  FOREIGN KEY(project_id,lot_id,vendor_id) REFERENCES gaw_business.vendor_parties(project_id,lot_id,vendor_id)
);
CREATE TABLE IF NOT EXISTS gaw_business.vendor_common_assignment_overrides (
  project_id text NOT NULL, lot_id text NOT NULL, req_id text NOT NULL, vendor_id text NOT NULL,
  mode text NOT NULL CHECK(mode IN ('include','exclude')), material_responsibility text,
  updated_at text NOT NULL, PRIMARY KEY(project_id,lot_id,req_id,vendor_id),
  FOREIGN KEY(project_id,lot_id,vendor_id) REFERENCES gaw_business.vendor_parties(project_id,lot_id,vendor_id)
);
ALTER TABLE gaw_business.vendor_assignments_v11 ADD COLUMN IF NOT EXISTS assignment_origin text NOT NULL DEFAULT 'legacy';
ALTER TABLE gaw_business.vendor_files_v11 ADD COLUMN IF NOT EXISTS needs_manual_visual_review integer NOT NULL DEFAULT 0;
ALTER TABLE gaw_business.vendor_files_v11 ADD COLUMN IF NOT EXISTS verified_facts_json text NOT NULL DEFAULT '[]';
ALTER TABLE gaw_business.vendor_files_v11 ADD COLUMN IF NOT EXISTS visual_json text;
ALTER TABLE gaw_business.deviation_imports ADD COLUMN IF NOT EXISTS domain text NOT NULL DEFAULT 'technical';
CREATE INDEX IF NOT EXISTS deviation_imports_domain_pg ON gaw_business.deviation_imports(project_id,lot_id,domain,import_id);
ALTER TABLE gaw_business.vendor_product_allocations ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.vendor_product_allocations FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.vendor_common_assignment_overrides ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.vendor_common_assignment_overrides FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS vendor_product_allocations_scope ON gaw_business.vendor_product_allocations;
CREATE POLICY vendor_product_allocations_scope ON gaw_business.vendor_product_allocations USING (project_id=current_setting('gaw.project_id',true) AND lot_id=current_setting('gaw.lot_id',true)) WITH CHECK (project_id=current_setting('gaw.project_id',true) AND lot_id=current_setting('gaw.lot_id',true));
DROP POLICY IF EXISTS vendor_common_assignment_overrides_scope ON gaw_business.vendor_common_assignment_overrides;
CREATE POLICY vendor_common_assignment_overrides_scope ON gaw_business.vendor_common_assignment_overrides USING (project_id=current_setting('gaw.project_id',true) AND lot_id=current_setting('gaw.lot_id',true)) WITH CHECK (project_id=current_setting('gaw.project_id',true) AND lot_id=current_setting('gaw.lot_id',true));
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (15, 'v15_vendor_deviation_delivery', '2026-12-06T00:00:00Z')
ON CONFLICT (version) DO NOTHING;
ALTER TABLE gaw_business.document_module_revisions ADD COLUMN IF NOT EXISTS editor_document_revision integer;
ALTER TABLE gaw_business.assembly_version_members ADD COLUMN IF NOT EXISTS editor_document_revision integer;
ALTER TABLE gaw_business.editor_documents ADD COLUMN IF NOT EXISTS risk_json text NOT NULL DEFAULT '[]';
CREATE TABLE IF NOT EXISTS gaw_business.project_word_templates (
  project_id text NOT NULL, revision integer NOT NULL, sha256 text NOT NULL,
  blob_key text NOT NULL, display_name text NOT NULL, operator text NOT NULL,
  operation_key text NOT NULL, request_digest text NOT NULL, created_at text NOT NULL,
  PRIMARY KEY(project_id,revision), UNIQUE(project_id,operator,operation_key),
  FOREIGN KEY(project_id) REFERENCES gaw_business.projects(project_id)
);
CREATE INDEX IF NOT EXISTS project_word_templates_current_pg
  ON gaw_business.project_word_templates(project_id, revision DESC);
ALTER TABLE gaw_business.compliance_runs ADD COLUMN IF NOT EXISTS coverage_json text NOT NULL DEFAULT '{}';
ALTER TABLE gaw_business.compliance_runs ADD COLUMN IF NOT EXISTS group_counts_json text NOT NULL DEFAULT '{}';
ALTER TABLE gaw_business.compliance_runs ADD COLUMN IF NOT EXISTS coverage_state text;
ALTER TABLE gaw_business.compliance_findings ADD COLUMN IF NOT EXISTS report_group text NOT NULL DEFAULT 'format_privacy';
ALTER TABLE gaw_business.compliance_findings ADD COLUMN IF NOT EXISTS probe_code text;
ALTER TABLE gaw_business.compliance_findings ADD COLUMN IF NOT EXISTS evidence_refs_json text NOT NULL DEFAULT '[]';
ALTER TABLE gaw_business.compliance_findings ADD COLUMN IF NOT EXISTS sort_rank integer NOT NULL DEFAULT 0;
ALTER TABLE gaw_business.compliance_findings ADD COLUMN IF NOT EXISTS source_ordinal integer NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS compliance_findings_group_cursor_pg
  ON gaw_business.compliance_findings(project_id,lot_id,report_id,report_revision,report_group,sort_rank,source_ordinal,finding_id,finding_revision);
CREATE TABLE IF NOT EXISTS gaw_business.review_run_slices (
  project_id text NOT NULL, lot_id text NOT NULL, report_id text NOT NULL, slice_key text NOT NULL,
  ordinal integer NOT NULL CHECK (ordinal >= 0), kind text NOT NULL, state text NOT NULL,
  attempt integer NOT NULL DEFAULT 0,
  owner_epoch bigint NOT NULL DEFAULT 0, lease_until text, descriptor_json text NOT NULL DEFAULT '{}',
  result_json text, invocation_ids_json text NOT NULL DEFAULT '[]', error_code text, updated_at text NOT NULL,
  PRIMARY KEY(project_id,lot_id,report_id,slice_key),
  FOREIGN KEY(project_id,lot_id) REFERENCES gaw_business.lots(project_id,lot_id)
);
CREATE INDEX IF NOT EXISTS review_run_slices_state_pg
  ON gaw_business.review_run_slices(project_id,lot_id,report_id,state,ordinal);
CREATE TABLE IF NOT EXISTS gaw_business.review_work_items (
  project_id text NOT NULL, lot_id text NOT NULL, report_id text NOT NULL, input_digest text NOT NULL,
  work_key text NOT NULL, kind text NOT NULL, ordinal integer NOT NULL DEFAULT 0,
  descriptor_json text NOT NULL DEFAULT '{}', state text NOT NULL, attempt integer NOT NULL DEFAULT 0,
  task_id text, claim_epoch bigint NOT NULL DEFAULT 0, result_json text,
  invocation_ids_json text NOT NULL DEFAULT '[]', error_code text, updated_at text NOT NULL,
  PRIMARY KEY(project_id,lot_id,report_id,input_digest,work_key),
  FOREIGN KEY(project_id,lot_id) REFERENCES gaw_business.lots(project_id,lot_id)
);
CREATE INDEX IF NOT EXISTS review_work_items_state_pg
  ON gaw_business.review_work_items(project_id,lot_id,report_id,input_digest,state,ordinal);
ALTER TABLE gaw_business.compliance_findings DROP CONSTRAINT IF EXISTS compliance_findings_source_ordinal_nonnegative;
ALTER TABLE gaw_business.compliance_findings
  ADD CONSTRAINT compliance_findings_source_ordinal_nonnegative CHECK (source_ordinal >= 0);
ALTER TABLE gaw_business.review_run_slices DROP CONSTRAINT IF EXISTS review_run_slices_result_json;
ALTER TABLE gaw_business.review_run_slices
  ADD CONSTRAINT review_run_slices_result_json CHECK (result_json IS NULL OR result_json::jsonb IS NOT NULL);
ALTER TABLE gaw_business.review_run_slices DROP CONSTRAINT IF EXISTS review_run_slices_invocation_ids_array;
ALTER TABLE gaw_business.review_run_slices
  ADD CONSTRAINT review_run_slices_invocation_ids_array CHECK (jsonb_typeof(invocation_ids_json::jsonb) = 'array');
ALTER TABLE gaw_business.review_work_items DROP CONSTRAINT IF EXISTS review_work_items_result_json;
ALTER TABLE gaw_business.review_work_items
  ADD CONSTRAINT review_work_items_result_json CHECK (result_json IS NULL OR result_json::jsonb IS NOT NULL);
ALTER TABLE gaw_business.review_work_items DROP CONSTRAINT IF EXISTS review_work_items_invocation_ids_array;
ALTER TABLE gaw_business.review_work_items
  ADD CONSTRAINT review_work_items_invocation_ids_array CHECK (jsonb_typeof(invocation_ids_json::jsonb) = 'array');
ALTER TABLE gaw_business.review_work_items DROP CONSTRAINT IF EXISTS review_work_items_ordinal_nonnegative;
ALTER TABLE gaw_business.review_work_items
  ADD CONSTRAINT review_work_items_ordinal_nonnegative CHECK (ordinal >= 0);
ALTER TABLE gaw_business.review_run_slices DROP CONSTRAINT IF EXISTS review_run_slices_ordinal_nonnegative;
ALTER TABLE gaw_business.review_run_slices
  ADD CONSTRAINT review_run_slices_ordinal_nonnegative CHECK (ordinal >= 0);
ALTER TABLE gaw_business.override_audit_log DROP CONSTRAINT IF EXISTS override_audit_log_action;
ALTER TABLE gaw_business.override_audit_log
  ADD CONSTRAINT override_audit_log_action CHECK (action IN (
    'replace_ai_text','replace_existing_version','qualify_risky_vendor_material',
    'export_deviation_with_pending'));
ALTER TABLE gaw_business.deviation_audit_events DROP CONSTRAINT IF EXISTS deviation_audit_events_action;
ALTER TABLE gaw_business.deviation_audit_events
  ADD CONSTRAINT deviation_audit_events_action CHECK (event_type IN (
    'row.create','row.readiness','row.unmerge','row.patch','row.delete','row.merge','row.sync_vendor'));
ALTER TABLE gaw_business.project_word_templates DROP CONSTRAINT IF EXISTS project_word_templates_shape;
ALTER TABLE gaw_business.project_word_templates
  ADD CONSTRAINT project_word_templates_shape CHECK (revision > 0 AND length(sha256)=64 AND length(request_digest)=64);
ALTER TABLE gaw_business.review_run_slices DROP CONSTRAINT IF EXISTS review_run_slices_shape;
ALTER TABLE gaw_business.review_run_slices
  ADD CONSTRAINT review_run_slices_shape CHECK (kind IN ('text','probe','semantic','visual','synthesize')
    AND state IN ('planned','claimed','complete','retryable','unverified','split')
    AND attempt >= 0 AND owner_epoch >= 0);
ALTER TABLE gaw_business.review_work_items DROP CONSTRAINT IF EXISTS review_work_items_shape;
ALTER TABLE gaw_business.review_work_items
  ADD CONSTRAINT review_work_items_shape CHECK (kind IN ('probe','semantic','visual')
    AND state IN ('planned','complete','retryable','unverified','split')
    AND attempt >= 0 AND claim_epoch >= 0);
ALTER TABLE gaw_business.editor_documents DROP CONSTRAINT IF EXISTS editor_documents_risk_json;
ALTER TABLE gaw_business.editor_documents
  ADD CONSTRAINT editor_documents_risk_json CHECK (risk_json IS NULL OR risk_json::jsonb IS NOT NULL);
ALTER TABLE gaw_business.v11_requirements DROP CONSTRAINT IF EXISTS v11_requirements_domain_needs_review;
ALTER TABLE gaw_business.v11_requirements
  ADD CONSTRAINT v11_requirements_domain_needs_review CHECK (domain_needs_review IN (0,1));
ALTER TABLE gaw_business.review_run_slices DROP CONSTRAINT IF EXISTS review_run_slices_descriptor_object;
ALTER TABLE gaw_business.review_run_slices
  ADD CONSTRAINT review_run_slices_descriptor_object CHECK (jsonb_typeof(descriptor_json::jsonb)='object');
ALTER TABLE gaw_business.review_work_items DROP CONSTRAINT IF EXISTS review_work_items_descriptor_object;
ALTER TABLE gaw_business.review_work_items
  ADD CONSTRAINT review_work_items_descriptor_object CHECK (jsonb_typeof(descriptor_json::jsonb)='object');
ALTER TABLE gaw_business.tender_chapter_map DROP CONSTRAINT IF EXISTS tender_chapter_map_json_objects;
ALTER TABLE gaw_business.tender_chapter_map
  ADD CONSTRAINT tender_chapter_map_json_objects CHECK (jsonb_typeof(source_ranges_json::jsonb) IN ('array','object')
    AND jsonb_typeof(template_anchors_json::jsonb) IN ('array','object'));
ALTER TABLE gaw_business.deviation_imports DROP CONSTRAINT IF EXISTS deviation_imports_domain;
ALTER TABLE gaw_business.deviation_imports
  ADD CONSTRAINT deviation_imports_domain CHECK (domain IN ('technical','commercial'));
ALTER TABLE gaw_business.lots NO FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.domain_backfill_v16 NO FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.deviation_imports NO FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.deviation_import_diffs NO FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.deviation_rows_v11 NO FORCE ROW LEVEL SECURITY;
UPDATE gaw_business.deviation_imports i SET domain='commercial'
WHERE i.domain='technical'
  AND NOT EXISTS (SELECT 1 FROM gaw_business.schema_migrations WHERE version >= 16)
  AND NOT EXISTS (SELECT 1 FROM gaw_business.domain_backfill_v16 b
                  WHERE b.project_id=i.project_id AND b.lot_id=i.lot_id)
  AND EXISTS (
    SELECT 1 FROM gaw_business.deviation_import_diffs d
    JOIN gaw_business.deviation_rows_v11 r ON r.project_id=d.project_id AND r.lot_id=d.lot_id
      AND r.row_id=d.row_id AND r.revision=(SELECT MAX(rr.revision) FROM gaw_business.deviation_rows_v11 rr
        WHERE rr.project_id=d.project_id AND rr.lot_id=d.lot_id AND rr.row_id=d.row_id)
    WHERE d.project_id=i.project_id AND d.lot_id=i.lot_id AND d.import_id=i.import_id
      AND r.domain='commercial'
  )
  AND NOT EXISTS (
    SELECT 1 FROM gaw_business.deviation_import_diffs d
    LEFT JOIN gaw_business.deviation_rows_v11 r ON r.project_id=d.project_id AND r.lot_id=d.lot_id
      AND r.row_id=d.row_id AND r.revision=(SELECT MAX(rr.revision) FROM gaw_business.deviation_rows_v11 rr
        WHERE rr.project_id=d.project_id AND rr.lot_id=d.lot_id AND rr.row_id=d.row_id)
    WHERE d.project_id=i.project_id AND d.lot_id=i.lot_id AND d.import_id=i.import_id
      AND (d.row_id IS NULL OR r.row_id IS NULL OR r.domain <> 'commercial')
  );
INSERT INTO gaw_business.domain_backfill_v16(project_id,lot_id)
SELECT project_id,lot_id FROM gaw_business.lots ON CONFLICT (project_id,lot_id) DO NOTHING;
ALTER TABLE gaw_business.lots FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.domain_backfill_v16 FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.deviation_imports FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.deviation_import_diffs FORCE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.deviation_rows_v11 FORCE ROW LEVEL SECURITY;
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (16, 'v16_editor_full_review', '2026-12-07T00:00:00Z')
ON CONFLICT (version) DO NOTHING;
"""

PHASE6_V11_BUSINESS_RLS_SQL = r"""
ALTER TABLE gaw_business.schema_migrations ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.schema_migrations FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS schema_migrations_read ON gaw_business.schema_migrations;
CREATE POLICY schema_migrations_read ON gaw_business.schema_migrations FOR SELECT USING (true);
DROP POLICY IF EXISTS schema_migrations_insert ON gaw_business.schema_migrations;
CREATE POLICY schema_migrations_insert ON gaw_business.schema_migrations FOR INSERT WITH CHECK (true);
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'lot_workbench_state','workbench_resumes','workbench_commands','quick_workspaces',
    'workbench_tasks','workbench_task_events','workbench_zone_locks','v11_requirements',
    'document_previews','document_anchors','addendum_changes','workbench_impacts',
    'vendor_parties','vendor_batches_v11','vendor_files_v11','vendor_assignments_v11',
    'deviation_rows_v11','deviation_imports','deviation_import_diffs','document_modules',
    'document_module_revisions','assembly_versions','assembly_version_members',
    'assembly_edit_revisions','editor_documents','rewrite_suggestions','compliance_runs',
    'compliance_findings','override_challenges','override_audit_log',
    'workbench_task_inputs','llm_invocation_logs','llm_invocation_outbox',
    'tender_timelines','tender_source_pairs','tender_preview_text_pages',
    'tender_requirement_locators','tender_addenda_v12','tender_addendum_change_details',
    'deviation_current','deviation_edit_batches','deviation_audit_events',
    'workbench_task_input_parts','tender_chapter_map','vendor_product_allocations','vendor_common_assignment_overrides','review_run_slices','review_work_items','domain_backfill_v16'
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
ALTER TABLE gaw_business.project_word_templates ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_business.project_word_templates FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS project_word_templates_scope ON gaw_business.project_word_templates;
CREATE POLICY project_word_templates_scope ON gaw_business.project_word_templates
  USING (project_id = current_setting('gaw.project_id', true))
  WITH CHECK (project_id = current_setting('gaw.project_id', true));
DROP POLICY IF EXISTS workbench_resumes_scope ON gaw_business.workbench_resumes;
CREATE POLICY workbench_resumes_scope ON gaw_business.workbench_resumes
  USING (project_id = current_setting('gaw.project_id', true)
         AND lot_id = current_setting('gaw.lot_id', true)
         AND actor_subject = current_setting('gaw.subject', true))
  WITH CHECK (project_id = current_setting('gaw.project_id', true)
         AND lot_id = current_setting('gaw.lot_id', true)
         AND actor_subject = current_setting('gaw.subject', true));
DROP POLICY IF EXISTS workbench_commands_scope ON gaw_business.workbench_commands;
DROP POLICY IF EXISTS workbench_commands_actor ON gaw_business.workbench_commands;
CREATE POLICY workbench_commands_actor ON gaw_business.workbench_commands
  USING (project_id = current_setting('gaw.project_id', true)
         AND lot_id = current_setting('gaw.lot_id', true)
         AND actor_subject = current_setting('gaw.subject', true))
  WITH CHECK (project_id = current_setting('gaw.project_id', true)
         AND lot_id = current_setting('gaw.lot_id', true)
         AND actor_subject = current_setting('gaw.subject', true));
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gaw_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA gaw_business TO gaw_app;
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA gaw_business TO gaw_app;
    REVOKE UPDATE, DELETE, TRUNCATE ON gaw_business.override_audit_log FROM gaw_app;
    GRANT SELECT, INSERT ON gaw_business.override_audit_log TO gaw_app;
    REVOKE UPDATE, DELETE, TRUNCATE ON gaw_business.deviation_audit_events FROM gaw_app;
    GRANT SELECT, INSERT ON gaw_business.deviation_audit_events TO gaw_app;
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON gaw_business.schema_migrations FROM gaw_app;
    GRANT SELECT ON gaw_business.schema_migrations TO gaw_app;
  END IF;
END $$;
"""

PHASE6_V11_FINAL_PRIVILEGES_SQL = r"""
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gaw_app') THEN
    REVOKE UPDATE, DELETE, TRUNCATE ON gaw_business.override_audit_log FROM gaw_app;
    GRANT SELECT, INSERT ON gaw_business.override_audit_log TO gaw_app;
    REVOKE UPDATE, DELETE, TRUNCATE ON gaw_business.deviation_audit_events FROM gaw_app;
    GRANT SELECT, INSERT ON gaw_business.deviation_audit_events TO gaw_app;
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON gaw_business.schema_migrations FROM gaw_app;
    GRANT SELECT ON gaw_business.schema_migrations TO gaw_app;
    REVOKE ALL ON gaw_business.schema_migrations FROM PUBLIC;
    REVOKE UPDATE, DELETE, TRUNCATE ON gaw_business.llm_invocation_logs FROM gaw_app;
    GRANT SELECT, INSERT ON gaw_business.llm_invocation_logs TO gaw_app;
    REVOKE UPDATE, DELETE, TRUNCATE ON gaw_business.llm_invocation_outbox FROM gaw_app;
    GRANT SELECT, INSERT ON gaw_business.llm_invocation_outbox TO gaw_app;
    GRANT UPDATE (delivered_at) ON gaw_business.llm_invocation_outbox TO gaw_app;
  END IF;
END $$;
"""


PHASE6_V18_BUSINESS_SQL = r"""
DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = 'gaw_business' AND table_name = 'review_run_slices'
      AND column_name = 'owner_epoch' AND data_type <> 'bigint'
  ) THEN
    ALTER TABLE gaw_business.review_run_slices ALTER COLUMN owner_epoch TYPE bigint;
  END IF;
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = 'gaw_business' AND table_name = 'review_work_items'
      AND column_name = 'claim_epoch' AND data_type <> 'bigint'
  ) THEN
    ALTER TABLE gaw_business.review_work_items ALTER COLUMN claim_epoch TYPE bigint;
  END IF;
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = 'gaw_business' AND table_name = 'workbench_zone_locks'
      AND column_name = 'epoch' AND data_type <> 'bigint'
  ) THEN
    ALTER TABLE gaw_business.workbench_zone_locks ALTER COLUMN epoch TYPE bigint;
  END IF;
END $$;
CREATE TABLE IF NOT EXISTS gaw_business.tender_extraction_warnings (
    project_id text NOT NULL,
    lot_id text NOT NULL,
    warning_id text NOT NULL,
    baseline_revision integer NOT NULL CHECK (baseline_revision >= 0),
    source_doc_id text NOT NULL,
    source_version integer NOT NULL DEFAULT 1,
    source_sha256 text NOT NULL,
    warning_kind text NOT NULL CHECK (warning_kind IN (
        'uncovered_unit', 'star_skipped', 'scanned_page_unocr',
        'corrupt_file_skipped', 'partial_resume_pending'
    )),
    importance_level text NOT NULL DEFAULT 'normal' CHECK (importance_level IN (
        'star_disqualify', 'triangle_key', 'normal'
    )),
    unit_ref text,
    chapter_path text NOT NULL DEFAULT '',
    page_or_section text NOT NULL DEFAULT '',
    cell_coords_json text NOT NULL DEFAULT '{}',
    source_quote text NOT NULL DEFAULT '',
    reason_code text NOT NULL DEFAULT '',
    detail_message text NOT NULL DEFAULT '',
    state text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'included', 'dismissed')),
    created_req_id text,
    resolved_by text,
    resolution_note text NOT NULL DEFAULT '',
    resolved_at text,
    created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, warning_id)
);
CREATE INDEX IF NOT EXISTS tender_extraction_warnings_open_idx
    ON gaw_business.tender_extraction_warnings(project_id, lot_id, baseline_revision, state, importance_level);
CREATE OR REPLACE FUNCTION gaw_business.tender_warning_no_rewrite() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF OLD.state <> 'open' THEN
      RAISE EXCEPTION 'tender warning resolution is append-only';
    END IF;
    RETURN OLD;
  END IF;
  IF OLD.state <> 'open' THEN
    RAISE EXCEPTION 'tender warning resolution is append-only';
  END IF;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS tender_warning_no_rewrite ON gaw_business.tender_extraction_warnings;
CREATE TRIGGER tender_warning_no_rewrite
BEFORE UPDATE ON gaw_business.tender_extraction_warnings
FOR EACH ROW EXECUTE FUNCTION gaw_business.tender_warning_no_rewrite();
DROP TRIGGER IF EXISTS tender_warning_no_delete ON gaw_business.tender_extraction_warnings;
CREATE TRIGGER tender_warning_no_delete
BEFORE DELETE ON gaw_business.tender_extraction_warnings
FOR EACH ROW EXECUTE FUNCTION gaw_business.tender_warning_no_rewrite();
CREATE OR REPLACE FUNCTION gaw_business.audit_logs_append_only() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'audit_logs is append-only';
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS audit_logs_no_update ON gaw_business.audit_logs;
CREATE TRIGGER audit_logs_no_update BEFORE UPDATE ON gaw_business.audit_logs
FOR EACH ROW EXECUTE FUNCTION gaw_business.audit_logs_append_only();
DROP TRIGGER IF EXISTS audit_logs_no_delete ON gaw_business.audit_logs;
CREATE TRIGGER audit_logs_no_delete BEFORE DELETE ON gaw_business.audit_logs
FOR EACH ROW EXECUTE FUNCTION gaw_business.audit_logs_append_only();
CREATE TABLE IF NOT EXISTS gaw_business.tender_ingest_checkpoints (
    project_id text NOT NULL,
    lot_id text NOT NULL,
    checkpoint_id text NOT NULL,
    source_doc_id text NOT NULL,
    source_version integer NOT NULL,
    source_sha256 text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('procurement', 'addendum')),
    state text NOT NULL CHECK (state IN ('running', 'paused_resumable', 'completed', 'superseded')),
    total_batches integer NOT NULL DEFAULT 0,
    completed_batches integer NOT NULL DEFAULT 0,
    completed_batch_keys_json text NOT NULL DEFAULT '[]',
    chapter_map_json text NOT NULL DEFAULT '[]',
    timeline_json text NOT NULL DEFAULT '{}',
    last_error_code text,
    updated_at text NOT NULL,
    created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, checkpoint_id)
);
ALTER TABLE gaw_business.workbench_llm_result_cache
  DROP CONSTRAINT IF EXISTS workbench_llm_result_cache_cache_namespace_check;
ALTER TABLE gaw_business.workbench_llm_result_cache
  ADD CONSTRAINT workbench_llm_result_cache_cache_namespace_check
  CHECK (cache_namespace IN ('tender_batch','review_slice','copilot_quick','visual_image'));
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (18, 'v14_wave1_warnings_checkpoints_visual_bigint', '2026-12-13T00:00:00Z')
ON CONFLICT (version) DO NOTHING;
"""

PHASE6_V18_BUSINESS_RLS_SQL = r"""
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['tender_extraction_warnings','tender_ingest_checkpoints'] LOOP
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
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gaw_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.tender_extraction_warnings TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.tender_ingest_checkpoints TO gaw_app;
  END IF;
END $$;
"""

PHASE6_V19_BUSINESS_SQL = r"""
CREATE TABLE IF NOT EXISTS gaw_business.gap_questions (
    project_id text NOT NULL,
    lot_id text NOT NULL,
    gap_id text NOT NULL,
    dedup_key text NOT NULL,
    category text NOT NULL CHECK (category IN ('vendor_evidence','commercial_commitment','deviation_strategy')),
    severity text NOT NULL DEFAULT 'normal' CHECK (severity IN ('blocker','high','normal')),
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','answered','deferred_placeholder','applied','superseded')),
    title text NOT NULL,
    question text NOT NULL,
    suggested_options_json text NOT NULL DEFAULT '[]',
    req_id text,
    module_id text NOT NULL,
    block_id text NOT NULL,
    target_snippet text NOT NULL DEFAULT '',
    answer_text text,
    structured_answer_json text NOT NULL DEFAULT '{}',
    defer_reason text,
    applied_document_revision integer,
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    created_by text NOT NULL,
    updated_by text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, gap_id),
    UNIQUE (project_id, lot_id, dedup_key)
);
CREATE INDEX IF NOT EXISTS idx_gap_questions_scope_status
    ON gaw_business.gap_questions(project_id, lot_id, status, category);
CREATE INDEX IF NOT EXISTS idx_gap_questions_scope_module
    ON gaw_business.gap_questions(project_id, lot_id, module_id, block_id);
CREATE TABLE IF NOT EXISTS gaw_business.gap_decision_events (
    rowid BIGSERIAL,
    project_id text NOT NULL,
    lot_id text NOT NULL,
    event_id text NOT NULL,
    gap_id text NOT NULL,
    action text NOT NULL CHECK (action IN ('created','synced','answered','deferred','applied','superseded')),
    actor_subject text NOT NULL,
    actor_type text NOT NULL CHECK (actor_type IN ('human','system','worker')),
    operation_key text NOT NULL,
    before_json text NOT NULL DEFAULT '{}',
    after_json text NOT NULL DEFAULT '{}',
    prev_hash text NOT NULL,
    entry_hash text NOT NULL,
    created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, event_id),
    FOREIGN KEY (project_id, lot_id, gap_id)
        REFERENCES gaw_business.gap_questions(project_id, lot_id, gap_id)
);
ALTER TABLE gaw_business.gap_decision_events ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
CREATE INDEX IF NOT EXISTS idx_gap_decision_events_gap
    ON gaw_business.gap_decision_events(project_id, lot_id, gap_id, created_at);
CREATE OR REPLACE FUNCTION gaw_business.gap_decision_events_append_only() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'gap_decision_events is append-only';
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS gap_decision_events_no_update ON gaw_business.gap_decision_events;
CREATE TRIGGER gap_decision_events_no_update BEFORE UPDATE ON gaw_business.gap_decision_events
FOR EACH ROW EXECUTE FUNCTION gaw_business.gap_decision_events_append_only();
DROP TRIGGER IF EXISTS gap_decision_events_no_delete ON gaw_business.gap_decision_events;
CREATE TRIGGER gap_decision_events_no_delete BEFORE DELETE ON gaw_business.gap_decision_events
FOR EACH ROW EXECUTE FUNCTION gaw_business.gap_decision_events_append_only();
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (19, 'v14_wave35_hitl_gaps', '2026-12-20T00:00:00Z')
ON CONFLICT (version) DO NOTHING;
"""

PHASE6_V19_BUSINESS_RLS_SQL = r"""
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['gap_questions','gap_decision_events'] LOOP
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
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gaw_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.gap_questions TO gaw_app;
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA gaw_business TO gaw_app;
    REVOKE UPDATE, DELETE, TRUNCATE ON TABLE gaw_business.gap_decision_events FROM gaw_app;
    GRANT SELECT, INSERT ON TABLE gaw_business.gap_decision_events TO gaw_app;
  END IF;
END $$;
"""


PHASE6_V20_BUSINESS_SQL = r"""
CREATE INDEX IF NOT EXISTS v11_requirements_group_kind
    ON gaw_business.v11_requirements(project_id, lot_id, is_current, product_group, material_kind);
ALTER TABLE gaw_business.deviation_rows_v11 ADD COLUMN IF NOT EXISTS rich_spans_json text NOT NULL DEFAULT '[]';
ALTER TABLE gaw_business.deviation_current ADD COLUMN IF NOT EXISTS rich_spans_json text NOT NULL DEFAULT '[]';
ALTER TABLE gaw_business.deviation_current ADD COLUMN IF NOT EXISTS human_locked integer NOT NULL DEFAULT 0;
ALTER TABLE gaw_business.deviation_current ADD COLUMN IF NOT EXISTS human_locked_at text;
ALTER TABLE gaw_business.deviation_current ADD COLUMN IF NOT EXISTS human_locked_by text;
ALTER TABLE gaw_business.deviation_current ADD COLUMN IF NOT EXISTS draft_batch_id text;
CREATE INDEX IF NOT EXISTS deviation_current_locked
    ON gaw_business.deviation_current(project_id, lot_id, is_deleted, human_locked);
CREATE TABLE IF NOT EXISTS gaw_business.deviation_template_specs (
    rowid BIGSERIAL,
    project_id text NOT NULL,
    lot_id text NOT NULL,
    spec_id text NOT NULL,
    domain text NOT NULL DEFAULT 'technical' CHECK (domain IN ('technical','commercial','all')),
    source_doc_id text,
    source_sha256 text,
    chapter_path text NOT NULL DEFAULT '',
    detection_mode text NOT NULL CHECK (detection_mode IN ('docx_direct','vision_render','hybrid','default_fallback')),
    table_title text NOT NULL DEFAULT '',
    column_count integer NOT NULL CHECK (column_count >= 3 AND column_count <= 16),
    raw_headers_json text NOT NULL DEFAULT '[]',
    columns_json text NOT NULL DEFAULT '[]',
    notes_json text NOT NULL DEFAULT '[]',
    sample_rows_json text NOT NULL DEFAULT '[]',
    audit_log_id text,
    is_active integer NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    created_at text NOT NULL,
    updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, spec_id)
);
ALTER TABLE gaw_business.deviation_template_specs ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
CREATE INDEX IF NOT EXISTS deviation_template_specs_active
    ON gaw_business.deviation_template_specs(project_id, lot_id, domain, is_active, updated_at);
CREATE TABLE IF NOT EXISTS gaw_business.deviation_draft_checkpoints (
    rowid BIGSERIAL,
    project_id text NOT NULL,
    lot_id text NOT NULL,
    checkpoint_id text NOT NULL,
    operation_key text NOT NULL,
    domain text NOT NULL DEFAULT 'technical' CHECK (domain IN ('technical','commercial','all')),
    status text NOT NULL CHECK (status IN ('running','paused_timeout','paused_error','completed','superseded')),
    total_rows integer NOT NULL DEFAULT 0 CHECK (total_rows >= 0),
    completed_rows integer NOT NULL DEFAULT 0 CHECK (completed_rows >= 0),
    last_batch_index integer NOT NULL DEFAULT 0 CHECK (last_batch_index >= 0),
    batch_size integer NOT NULL DEFAULT 15 CHECK (batch_size > 0),
    completed_row_ids_json text NOT NULL DEFAULT '[]',
    failed_batches_json text NOT NULL DEFAULT '[]',
    progress_json text NOT NULL DEFAULT '{}',
    created_at text NOT NULL,
    updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, checkpoint_id)
);
ALTER TABLE gaw_business.deviation_draft_checkpoints ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
CREATE INDEX IF NOT EXISTS deviation_draft_checkpoints_latest
    ON gaw_business.deviation_draft_checkpoints(project_id, lot_id, domain, status, updated_at);
CREATE TABLE IF NOT EXISTS gaw_business.tender_intake_anomalies (
    rowid BIGSERIAL,
    project_id text NOT NULL,
    lot_id text NOT NULL,
    anomaly_id text NOT NULL,
    baseline_revision integer NOT NULL CHECK (baseline_revision >= 0),
    source_doc_id text,
    anomaly_code text NOT NULL,
    severity text NOT NULL CHECK (severity IN ('blocking','warning','info')),
    summary text NOT NULL,
    evidence_json text NOT NULL DEFAULT '{}',
    recommended_action_json text NOT NULL DEFAULT '{}',
    resolved_at text,
    created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, anomaly_id)
);
ALTER TABLE gaw_business.tender_intake_anomalies ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
CREATE INDEX IF NOT EXISTS tender_intake_anomalies_open
    ON gaw_business.tender_intake_anomalies(project_id, lot_id, baseline_revision, severity, resolved_at);
CREATE TABLE IF NOT EXISTS gaw_business.project_bidder_profiles (
    rowid BIGSERIAL,
    project_id text NOT NULL,
    lot_id text NOT NULL,
    bidder_name text NOT NULL DEFAULT '',
    unified_credit_code text NOT NULL DEFAULT '',
    legal_representative text NOT NULL DEFAULT '',
    authorized_contact text NOT NULL DEFAULT '',
    authorized_phone text NOT NULL DEFAULT '',
    bid_deadline_iso text,
    extra_json text NOT NULL DEFAULT '{}',
    updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id)
);
ALTER TABLE gaw_business.project_bidder_profiles ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
CREATE TABLE IF NOT EXISTS gaw_business.project_asset_bindings (
    rowid BIGSERIAL,
    project_id text NOT NULL,
    lot_id text NOT NULL,
    binding_id text NOT NULL,
    asset_id text NOT NULL,
    vendor_id text,
    vendor_name text NOT NULL,
    product_model text NOT NULL,
    asset_type text NOT NULL,
    product_group text NOT NULL DEFAULT '',
    reuse_verdict text NOT NULL CHECK (reuse_verdict IN ('reusable','clean_trace_then_reuse','must_reissue','missing_in_pool')),
    validity_ok integer NOT NULL DEFAULT 0 CHECK (validity_ok IN (0,1)),
    model_match_ok integer NOT NULL DEFAULT 0 CHECK (model_match_ok IN (0,1)),
    trace_audit_json text NOT NULL DEFAULT '{}',
    bound_by text NOT NULL,
    bound_at text NOT NULL,
    notes text NOT NULL DEFAULT '',
    PRIMARY KEY (project_id, lot_id, binding_id)
);
ALTER TABLE gaw_business.project_asset_bindings ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
CREATE UNIQUE INDEX IF NOT EXISTS project_asset_bindings_uniq
    ON gaw_business.project_asset_bindings(project_id, lot_id, asset_id, product_group);
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (20, 'v15_wave1_p0_core', '2026-12-21T00:00:00Z')
ON CONFLICT (version) DO NOTHING;
"""

PHASE6_V20_BUSINESS_RLS_SQL = r"""
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['deviation_template_specs','deviation_draft_checkpoints','tender_intake_anomalies','project_bidder_profiles','project_asset_bindings'] LOOP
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
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gaw_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.deviation_template_specs TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.deviation_draft_checkpoints TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.tender_intake_anomalies TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.project_bidder_profiles TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.project_asset_bindings TO gaw_app;
  END IF;
END $$;
"""

GAW_ASSETS_PG_SQL = r"""
CREATE SCHEMA IF NOT EXISTS gaw_assets;
CREATE TABLE IF NOT EXISTS gaw_assets.vendor_product_assets (
    rowid BIGSERIAL,
    workspace_id text NOT NULL,
    asset_id text NOT NULL,
    vendor_name text NOT NULL,
    vendor_name_norm text NOT NULL,
    product_model text NOT NULL,
    product_model_norm text NOT NULL,
    asset_type text NOT NULL CHECK (asset_type IN ('brochure','datasheet','test_report','qualification_cert','generic_solution','price_sheet','other_public')),
    title text NOT NULL,
    file_path text NOT NULL,
    file_sha256 text NOT NULL CHECK (length(file_sha256) = 64),
    file_size integer NOT NULL CHECK (file_size >= 0),
    valid_from text,
    valid_until text,
    covered_models_json text NOT NULL DEFAULT '[]',
    verified_specs_json text NOT NULL DEFAULT '{}',
    trace_scan_json text NOT NULL DEFAULT '{}',
    third_party_trace_status text NOT NULL DEFAULT 'unscanned' CHECK (third_party_trace_status IN ('clean','trace_found','unscanned')),
    source_project_id text,
    is_active integer NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    created_by text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    PRIMARY KEY (workspace_id, asset_id)
);
ALTER TABLE gaw_assets.vendor_product_assets ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
CREATE UNIQUE INDEX IF NOT EXISTS vendor_product_assets_uniq
    ON gaw_assets.vendor_product_assets(workspace_id, vendor_name_norm, product_model_norm, asset_type, file_sha256);
CREATE INDEX IF NOT EXISTS vendor_product_assets_lookup
    ON gaw_assets.vendor_product_assets(vendor_name_norm, product_model_norm, is_active);
"""

GAW_ASSETS_PG_RLS_SQL = r"""
ALTER TABLE gaw_assets.vendor_product_assets ENABLE ROW LEVEL SECURITY;
ALTER TABLE gaw_assets.vendor_product_assets FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS vendor_product_assets_workspace_scope ON gaw_assets.vendor_product_assets;
CREATE POLICY vendor_product_assets_workspace_scope ON gaw_assets.vendor_product_assets
    USING (workspace_id = current_setting('gaw.workspace_id', true))
    WITH CHECK (workspace_id = current_setting('gaw.workspace_id', true));
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gaw_app') THEN
    GRANT USAGE ON SCHEMA gaw_assets TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_assets.vendor_product_assets TO gaw_app;
  END IF;
END $$;
"""

PHASE6_V21_BUSINESS_SQL = r"""
ALTER TABLE gaw_business.editor_documents ADD COLUMN IF NOT EXISTS inline_placeholders_json text NOT NULL DEFAULT '[]';
ALTER TABLE gaw_business.editor_documents ADD COLUMN IF NOT EXISTS human_locked_blocks_json text NOT NULL DEFAULT '[]';
ALTER TABLE gaw_business.document_modules ADD COLUMN IF NOT EXISTS human_locked integer NOT NULL DEFAULT 0;
ALTER TABLE gaw_business.document_modules ADD COLUMN IF NOT EXISTS human_locked_at text;
ALTER TABLE gaw_business.document_modules ADD COLUMN IF NOT EXISTS human_locked_by text;
ALTER TABLE gaw_business.gap_questions ADD COLUMN IF NOT EXISTS product_group text NOT NULL DEFAULT '';
ALTER TABLE gaw_business.gap_questions ADD COLUMN IF NOT EXISTS decision_topic text NOT NULL DEFAULT '';
ALTER TABLE gaw_business.gap_questions ADD COLUMN IF NOT EXISTS recommended_default text NOT NULL DEFAULT '';
ALTER TABLE gaw_business.gap_questions ADD COLUMN IF NOT EXISTS cluster_member_refs_json text NOT NULL DEFAULT '[]';
ALTER TABLE gaw_business.gap_questions ADD COLUMN IF NOT EXISTS source_deviation_row_ids_json text NOT NULL DEFAULT '[]';
ALTER TABLE gaw_business.gap_questions DROP CONSTRAINT IF EXISTS gap_questions_category_check;
ALTER TABLE gaw_business.gap_questions
  ADD CONSTRAINT gap_questions_category_check CHECK (category IN (
    'product_model_selection','deviation_strategy','commercial_commitment','vendor_evidence'));
CREATE INDEX IF NOT EXISTS gap_questions_cluster
  ON gaw_business.gap_questions(project_id, lot_id, status, category, product_group);
CREATE TABLE IF NOT EXISTS gaw_business.tender_addendum_impacts (
    rowid BIGSERIAL,
    project_id text NOT NULL,
    lot_id text NOT NULL,
    impact_id text NOT NULL,
    addendum_doc_id text NOT NULL,
    baseline_revision integer NOT NULL CHECK (baseline_revision >= 0),
    affected_req_ids_json text NOT NULL DEFAULT '[]',
    affected_deviation_row_ids_json text NOT NULL DEFAULT '[]',
    affected_module_ids_json text NOT NULL DEFAULT '[]',
    locked_conflicts_json text NOT NULL DEFAULT '[]',
    diff_summary_json text NOT NULL DEFAULT '{}',
    applied_at text,
    applied_by text,
    created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, impact_id)
);
ALTER TABLE gaw_business.tender_addendum_impacts ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
CREATE INDEX IF NOT EXISTS tender_addendum_impacts_doc
  ON gaw_business.tender_addendum_impacts(project_id, lot_id, addendum_doc_id, created_at);
CREATE TABLE IF NOT EXISTS gaw_business.artifact_export_versions (
    rowid BIGSERIAL,
    project_id text NOT NULL,
    lot_id text NOT NULL,
    export_kind text NOT NULL,
    scope_key text NOT NULL,
    last_version integer NOT NULL DEFAULT 0 CHECK (last_version >= 0),
    last_path text NOT NULL DEFAULT '',
    updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, export_kind, scope_key)
);
ALTER TABLE gaw_business.artifact_export_versions ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
CREATE TABLE IF NOT EXISTS gaw_business.project_harvest_plans (
    rowid BIGSERIAL,
    project_id text NOT NULL,
    lot_id text NOT NULL,
    plan_id text NOT NULL,
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','confirmed','rejected')),
    final_bid_path text NOT NULL DEFAULT '',
    final_bid_sha256 text,
    final_deviation_path text NOT NULL DEFAULT '',
    final_deviation_sha256 text,
    candidate_assets_json text NOT NULL DEFAULT '[]',
    style_rule_drafts_json text NOT NULL DEFAULT '[]',
    pii_scan_passed integer NOT NULL DEFAULT 0 CHECK (pii_scan_passed IN (0,1)),
    pii_findings_json text NOT NULL DEFAULT '[]',
    commit_receipt_json text NOT NULL DEFAULT '{}',
    created_by text NOT NULL,
    confirmed_by text,
    confirmed_at text,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, plan_id)
);
ALTER TABLE gaw_business.project_harvest_plans ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
CREATE INDEX IF NOT EXISTS project_harvest_plans_status
  ON gaw_business.project_harvest_plans(project_id, lot_id, status, created_at);
ALTER TABLE gaw_business.deviation_audit_events DROP CONSTRAINT IF EXISTS deviation_audit_events_action;
ALTER TABLE gaw_business.deviation_audit_events DROP CONSTRAINT IF EXISTS deviation_audit_events_event_type_check;
ALTER TABLE gaw_business.deviation_audit_events
  ADD CONSTRAINT deviation_audit_events_action CHECK (event_type IN (
    'row.create','row.readiness','row.unmerge','row.patch','row.delete','row.merge',
    'row.sync_vendor','row.import_edited','row.gap_apply'));
ALTER TABLE gaw_business.compliance_findings DROP CONSTRAINT IF EXISTS compliance_findings_kind_check;
ALTER TABLE gaw_business.compliance_findings
  ADD CONSTRAINT compliance_findings_kind_check CHECK (kind IN ('disqualify','score_risk','consistency_gap','verified','visual_unverified_summary'));
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (21, 'v15_wave2_p1_quality_scale', '2026-12-25T00:00:00Z')
ON CONFLICT (version) DO NOTHING;
"""

PHASE6_V21_BUSINESS_RLS_SQL = r"""
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['tender_addendum_impacts','artifact_export_versions','project_harvest_plans'] LOOP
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
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gaw_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.tender_addendum_impacts TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.artifact_export_versions TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.project_harvest_plans TO gaw_app;
  END IF;
END $$;
"""

PHASE6_V22_BUSINESS_SQL = r"""
CREATE TABLE IF NOT EXISTS gaw_business.workspace_events (
    rowid BIGSERIAL,
    org_id text NOT NULL DEFAULT 'default',
    project_id text NOT NULL,
    lot_id text NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    event_id text NOT NULL,
    event_type text NOT NULL CHECK (event_type IN (
        'tender.updated','deviation.updated','draft.updated','vendor.updated',
        'gaps.updated','template.updated','style.updated','review.updated','human_lock.changed'
    )),
    module text NOT NULL CHECK (module IN (
        'tender','deviation','draft','vendors','gaps','template','style','review'
    )),
    target_ids_json text NOT NULL DEFAULT '[]',
    summary_json text NOT NULL DEFAULT '{}',
    actor_type text NOT NULL CHECK (actor_type IN ('human','agent','service','worker')),
    actor_id text NOT NULL,
    delegated_by text,
    created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, revision),
    UNIQUE (project_id, lot_id, event_id)
);
ALTER TABLE gaw_business.workspace_events ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
CREATE INDEX IF NOT EXISTS workspace_events_org_rev
    ON gaw_business.workspace_events(org_id, project_id, lot_id, revision);

CREATE TABLE IF NOT EXISTS gaw_business.rubric_audit_runs (
    rowid BIGSERIAL,
    org_id text NOT NULL DEFAULT 'default',
    project_id text NOT NULL,
    lot_id text NOT NULL,
    audit_id text NOT NULL,
    module_id text NOT NULL,
    document_revision integer NOT NULL CHECK (document_revision >= 0),
    round_no integer NOT NULL CHECK (round_no >= 1 AND round_no <= 2),
    max_rounds integer NOT NULL DEFAULT 2 CHECK (max_rounds >= 1 AND max_rounds <= 2),
    quality_gate text NOT NULL CHECK (quality_gate IN ('pass','warn','fail')),
    checklist_json text NOT NULL DEFAULT '[]',
    invocation_log_id text,
    circuit_breaker_tripped integer NOT NULL DEFAULT 0 CHECK (circuit_breaker_tripped IN (0,1)),
    created_by text NOT NULL,
    created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, audit_id)
);
ALTER TABLE gaw_business.rubric_audit_runs ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
CREATE INDEX IF NOT EXISTS rubric_audit_runs_mod
    ON gaw_business.rubric_audit_runs(org_id, project_id, lot_id, module_id, created_at);

CREATE TABLE IF NOT EXISTS gaw_business.template_packs (
    rowid BIGSERIAL,
    org_id text NOT NULL DEFAULT 'default',
    project_id text NOT NULL,
    lot_id text NOT NULL,
    template_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('tender_statutory','company_layout')),
    name text NOT NULL,
    file_path text NOT NULL,
    file_sha256 text NOT NULL CHECK (length(file_sha256) = 64),
    file_size integer NOT NULL CHECK (file_size >= 0),
    detected_slots_json text NOT NULL DEFAULT '[]',
    page_orientation text NOT NULL DEFAULT 'portrait' CHECK (page_orientation IN ('portrait','landscape','mixed')),
    is_workspace_shared integer NOT NULL DEFAULT 0 CHECK (is_workspace_shared IN (0,1)),
    created_by text NOT NULL,
    created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, template_id)
);
ALTER TABLE gaw_business.template_packs ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;

CREATE TABLE IF NOT EXISTS gaw_business.template_mappings (
    rowid BIGSERIAL,
    org_id text NOT NULL DEFAULT 'default',
    project_id text NOT NULL,
    lot_id text NOT NULL,
    mapping_id text NOT NULL,
    module_id text NOT NULL,
    template_id text NOT NULL,
    template_kind text NOT NULL CHECK (template_kind IN ('tender_statutory','company_layout')),
    slot_bindings_json text NOT NULL DEFAULT '{}',
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','confirmed')),
    human_locked integer NOT NULL DEFAULT 0 CHECK (human_locked IN (0,1)),
    confirmed_by text,
    confirmed_at text,
    updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, mapping_id),
    UNIQUE (project_id, lot_id, module_id)
);
ALTER TABLE gaw_business.template_mappings ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;

CREATE TABLE IF NOT EXISTS gaw_business.chapter_docx_slots (
    rowid BIGSERIAL,
    org_id text NOT NULL DEFAULT 'default',
    project_id text NOT NULL,
    lot_id text NOT NULL,
    module_id text NOT NULL,
    slot_version integer NOT NULL DEFAULT 1 CHECK (slot_version >= 1),
    file_path text NOT NULL,
    file_sha256 text NOT NULL CHECK (length(file_sha256) = 64),
    page_orientation text NOT NULL DEFAULT 'portrait' CHECK (page_orientation IN ('portrait','landscape','mixed')),
    source_kind text NOT NULL CHECK (source_kind IN ('generated','human_uploaded')),
    human_locked integer NOT NULL DEFAULT 0 CHECK (human_locked IN (0,1)),
    locked_by text,
    locked_at text,
    validated_ok integer NOT NULL DEFAULT 0 CHECK (validated_ok IN (0,1)),
    validator_engine text NOT NULL DEFAULT 'builtin_ooxml',
    updated_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, module_id)
);
ALTER TABLE gaw_business.chapter_docx_slots ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;

CREATE TABLE IF NOT EXISTS gaw_business.fresh_review_runs (
    rowid BIGSERIAL,
    org_id text NOT NULL DEFAULT 'default',
    project_id text NOT NULL,
    lot_id text NOT NULL,
    run_id text NOT NULL,
    review_scope text NOT NULL CHECK (review_scope IN ('chapter','full')),
    target_module_id text NOT NULL DEFAULT '__ALL__',
    base_revision integer NOT NULL DEFAULT 0 CHECK (base_revision >= 0),
    round_no integer NOT NULL CHECK (round_no >= 1 AND round_no <= 2),
    max_rounds integer NOT NULL DEFAULT 2 CHECK (max_rounds >= 1 AND max_rounds <= 2),
    context_isolation_verified integer NOT NULL DEFAULT 1 CHECK (context_isolation_verified = 1),
    history_message_count integer NOT NULL DEFAULT 0 CHECK (history_message_count = 0),
    model_slot text NOT NULL,
    invocation_log_id text,
    quality_gate text NOT NULL CHECK (quality_gate IN ('pass','warn','fail')),
    findings_json text NOT NULL DEFAULT '[]',
    escalated_gap_ids_json text NOT NULL DEFAULT '[]',
    circuit_breaker_tripped integer NOT NULL DEFAULT 0 CHECK (circuit_breaker_tripped IN (0,1)),
    created_by text NOT NULL,
    created_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, run_id)
);
ALTER TABLE gaw_business.fresh_review_runs ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
CREATE INDEX IF NOT EXISTS fresh_review_runs_scope
    ON gaw_business.fresh_review_runs(org_id, project_id, lot_id, review_scope, target_module_id, created_at);

CREATE TABLE IF NOT EXISTS gaw_business.lot_style_bindings (
    rowid BIGSERIAL,
    org_id text NOT NULL DEFAULT 'default',
    project_id text NOT NULL,
    lot_id text NOT NULL,
    profile_id text NOT NULL,
    layer text NOT NULL CHECK (layer IN ('personal_base','industry_pack')),
    priority_rank integer NOT NULL CHECK (priority_rank IN (2,3)),
    bound_by text NOT NULL,
    bound_at text NOT NULL,
    PRIMARY KEY (project_id, lot_id, profile_id)
);
ALTER TABLE gaw_business.lot_style_bindings ADD COLUMN IF NOT EXISTS rowid BIGSERIAL;
CREATE OR REPLACE FUNCTION gaw_business.reject_workspace_events_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'workspace_events is append-only';
END $$;
DROP TRIGGER IF EXISTS workspace_events_no_update ON gaw_business.workspace_events;
CREATE TRIGGER workspace_events_no_update BEFORE UPDATE ON gaw_business.workspace_events
FOR EACH ROW EXECUTE FUNCTION gaw_business.reject_workspace_events_mutation();
DROP TRIGGER IF EXISTS workspace_events_no_delete ON gaw_business.workspace_events;
CREATE TRIGGER workspace_events_no_delete BEFORE DELETE ON gaw_business.workspace_events
FOR EACH ROW EXECUTE FUNCTION gaw_business.reject_workspace_events_mutation();
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (22, 'v15_wave3_collab_templates_style', '2026-12-25T00:00:00Z')
ON CONFLICT (version) DO NOTHING;
INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (23, 'v15_final_llm_slot_fresh_review_full', '2026-12-25T00:00:00Z')
ON CONFLICT (version) DO NOTHING;
"""

PHASE6_V22_BUSINESS_RLS_SQL = r"""
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['workspace_events','rubric_audit_runs','template_packs',
                          'template_mappings','chapter_docx_slots','fresh_review_runs',
                          'lot_style_bindings'] LOOP
    EXECUTE format('ALTER TABLE gaw_business.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE gaw_business.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS %I_scope ON gaw_business.%I', t, t);
    EXECUTE format(
      'CREATE POLICY %I_scope ON gaw_business.%I USING '
      '(org_id = COALESCE(NULLIF(current_setting(''gaw.org_id'', true), ''''), ''default'') '
      'AND project_id = current_setting(''gaw.project_id'', true) '
      'AND lot_id = current_setting(''gaw.lot_id'', true)) '
      'WITH CHECK (org_id = COALESCE(NULLIF(current_setting(''gaw.org_id'', true), ''''), ''default'') '
      'AND project_id = current_setting(''gaw.project_id'', true) '
      'AND lot_id = current_setting(''gaw.lot_id'', true))',
      t, t
    );
  END LOOP;
END $$;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gaw_app') THEN
    GRANT SELECT, INSERT ON TABLE gaw_business.workspace_events TO gaw_app;
    REVOKE UPDATE, DELETE ON TABLE gaw_business.workspace_events FROM gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.rubric_audit_runs TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.template_packs TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.template_mappings TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.chapter_docx_slots TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.fresh_review_runs TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.lot_style_bindings TO gaw_app;
  END IF;
END $$;
"""

GAW_STYLE_PG_SQL = r"""
ALTER TABLE gaw_assets.vendor_product_assets ADD COLUMN IF NOT EXISTS org_id text NOT NULL DEFAULT 'default';
CREATE TABLE IF NOT EXISTS gaw_assets.style_profiles (
    profile_id text PRIMARY KEY,
    org_id text NOT NULL DEFAULT 'default',
    workspace_id text NOT NULL DEFAULT 'default',
    layer text NOT NULL CHECK (layer IN ('personal_base','industry_pack')),
    industry_tag text NOT NULL DEFAULT '',
    name text NOT NULL,
    description text NOT NULL DEFAULT '',
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('draft','active','archived')),
    is_default integer NOT NULL DEFAULT 0 CHECK (is_default IN (0,1)),
    created_by text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL
);
CREATE INDEX IF NOT EXISTS style_profiles_org_layer
    ON gaw_assets.style_profiles(org_id, workspace_id, layer, status);
CREATE TABLE IF NOT EXISTS gaw_assets.style_rules (
    rule_id text PRIMARY KEY,
    profile_id text NOT NULL,
    org_id text NOT NULL DEFAULT 'default',
    workspace_id text NOT NULL DEFAULT 'default',
    dimension text NOT NULL CHECK (dimension IN ('de_ai_tone','writing_structure','deviation_phrasings')),
    rule_text text NOT NULL,
    anti_pattern text NOT NULL DEFAULT '',
    sanitized_example text NOT NULL DEFAULT '',
    source_kind text NOT NULL CHECK (source_kind IN ('historical_bids','project_harvest','manual')),
    source_ref_hash text,
    status text NOT NULL DEFAULT 'pending_confirm' CHECK (status IN ('pending_confirm','confirmed','rejected')),
    desensitize_checked integer NOT NULL DEFAULT 0 CHECK (desensitize_checked IN (0,1)),
    confirmed_by text,
    confirmed_at text,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    FOREIGN KEY (profile_id) REFERENCES gaw_assets.style_profiles(profile_id)
);
CREATE INDEX IF NOT EXISTS style_rules_profile_status
    ON gaw_assets.style_rules(org_id, profile_id, status, dimension);
"""

GAW_STYLE_PG_RLS_SQL = r"""
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['vendor_product_assets','style_profiles','style_rules'] LOOP
    EXECUTE format('ALTER TABLE gaw_assets.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE gaw_assets.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS %I_workspace_scope ON gaw_assets.%I', t, t);
    EXECUTE format(
      'CREATE POLICY %I_workspace_scope ON gaw_assets.%I USING '
      '(org_id = COALESCE(NULLIF(current_setting(''gaw.org_id'', true), ''''), ''default'') '
      'AND workspace_id = COALESCE(NULLIF(current_setting(''gaw.workspace_id'', true), ''''), ''default'')) '
      'WITH CHECK (org_id = COALESCE(NULLIF(current_setting(''gaw.org_id'', true), ''''), ''default'') '
      'AND workspace_id = COALESCE(NULLIF(current_setting(''gaw.workspace_id'', true), ''''), ''default''))', t, t);
  END LOOP;
END $$;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gaw_app') THEN
    GRANT USAGE ON SCHEMA gaw_assets TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_assets.vendor_product_assets TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_assets.style_profiles TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_assets.style_rules TO gaw_app;
  END IF;
END $$;
"""


PHASE6_V24_BUSINESS_SQL = r"""
CREATE TABLE IF NOT EXISTS gaw_business.agent_session_turns (
    org_id text NOT NULL DEFAULT 'default',
    project_id text NOT NULL,
    lot_id text NOT NULL,
    session_id text NOT NULL,
    turn_no integer NOT NULL CHECK (turn_no >= 1),
    turn_id text NOT NULL UNIQUE,
    run_id text NOT NULL,
    actor_subject text NOT NULL,
    delegated_by text,
    engine_id text NOT NULL CHECK (engine_id IN ('builtin','acp')),
    status text NOT NULL CHECK (status IN ('completed','cancelled','halted','failed')),
    prompt_text text NOT NULL DEFAULT '',
    assistant_text text NOT NULL DEFAULT '',
    events_json text NOT NULL DEFAULT '[]'
        CHECK (events_json = '[]' OR events_json::jsonb IS NOT NULL),
    model_id text,
    redacted integer NOT NULL DEFAULT 1 CHECK (redacted IN (0,1)),
    created_at text NOT NULL,
    PRIMARY KEY (org_id, project_id, lot_id, session_id, turn_no)
);
CREATE INDEX IF NOT EXISTS agent_session_turns_scope
    ON gaw_business.agent_session_turns(org_id, project_id, lot_id, session_id, turn_no);

CREATE TABLE IF NOT EXISTS gaw_business.document_parse_artifacts (
    org_id text NOT NULL DEFAULT 'default',
    project_id text NOT NULL,
    lot_id text NOT NULL,
    source_doc_id text NOT NULL,
    source_version integer NOT NULL CHECK (source_version >= 1),
    source_sha256 text NOT NULL CHECK (length(source_sha256) = 64),
    parser_policy text NOT NULL DEFAULT '{}',
    evidence_index_path text NOT NULL DEFAULT '',
    page_report_json text NOT NULL DEFAULT '{}',
    page_count integer NOT NULL DEFAULT 0 CHECK (page_count >= 0),
    degraded_page_count integer NOT NULL DEFAULT 0 CHECK (degraded_page_count >= 0),
    created_at text NOT NULL,
    PRIMARY KEY (org_id, project_id, lot_id, source_doc_id, source_version)
);
CREATE INDEX IF NOT EXISTS document_parse_artifacts_scope
    ON gaw_business.document_parse_artifacts(org_id, project_id, lot_id, source_doc_id, created_at);

CREATE TABLE IF NOT EXISTS gaw_business.vendor_file_segments (
    org_id text NOT NULL DEFAULT 'default',
    project_id text NOT NULL,
    lot_id text NOT NULL,
    file_id text NOT NULL,
    file_revision integer NOT NULL CHECK (file_revision >= 1),
    segment_id text NOT NULL,
    vendor_id text NOT NULL,
    start_page integer NOT NULL CHECK (start_page >= 1),
    end_page integer NOT NULL CHECK (end_page >= start_page),
    segment_kind text NOT NULL CHECK (segment_kind IN (
        'cnas_cma_report','bom_config','official_brochure_whitepaper',
        'vendor_service_commitment','stamped_authorization','qualification_cert','other')),
    addressee_entity text NOT NULL DEFAULT '',
    cert_no text NOT NULL DEFAULT '',
    valid_until text,
    eligibility_status text NOT NULL DEFAULT 'eligible'
        CHECK (eligibility_status IN ('eligible','expired_excluded','third_party_conflict','duplicate_page')),
    authority_rank integer NOT NULL DEFAULT 5 CHECK (authority_rank BETWEEN 1 AND 5),
    parser_engine text NOT NULL DEFAULT '',
    raw_text text NOT NULL DEFAULT '',
    table_html_json text NOT NULL DEFAULT '[]',
    issuer_org text NOT NULL DEFAULT '',
    seal_detected integer NOT NULL DEFAULT 0 CHECK (seal_detected IN (0,1)),
    source_sha256 text NOT NULL CHECK (length(source_sha256) = 64),
    created_at text NOT NULL,
    PRIMARY KEY (org_id, project_id, lot_id, file_id, file_revision, segment_id)
);
CREATE INDEX IF NOT EXISTS vendor_file_segments_scope
    ON gaw_business.vendor_file_segments(org_id, project_id, lot_id, file_id, file_revision, eligibility_status);

CREATE TABLE IF NOT EXISTS gaw_business.vendor_structured_metrics (
    org_id text NOT NULL DEFAULT 'default',
    project_id text NOT NULL,
    lot_id text NOT NULL,
    metric_id text NOT NULL,
    vendor_id text NOT NULL,
    file_id text NOT NULL,
    file_revision integer NOT NULL CHECK (file_revision >= 1),
    segment_id text NOT NULL,
    product_model text NOT NULL DEFAULT '',
    metric_key text NOT NULL,
    value_scope text NOT NULL DEFAULT 'actual_configured'
        CHECK (value_scope IN ('actual_configured','max_supported','measured_test')),
    raw_value text NOT NULL DEFAULT '',
    canonical_value double precision,
    canonical_unit text NOT NULL DEFAULT '',
    unit_family text NOT NULL DEFAULT '',
    comparator text NOT NULL DEFAULT '',
    valid_until text,
    authority_rank integer NOT NULL DEFAULT 5 CHECK (authority_rank BETWEEN 1 AND 5),
    source_page integer CHECK (source_page IS NULL OR source_page >= 1),
    bbox_json text NOT NULL DEFAULT 'null',
    element_id text NOT NULL DEFAULT '',
    created_at text NOT NULL,
    PRIMARY KEY (org_id, project_id, lot_id, metric_id)
);
CREATE INDEX IF NOT EXISTS vendor_structured_metrics_scope
    ON gaw_business.vendor_structured_metrics(org_id, project_id, lot_id, metric_key, value_scope);

INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (24, 'v16_b2_agent_sidecar_and_document_hub', '2026-12-25T00:00:00Z')
ON CONFLICT (version) DO NOTHING;
"""

PHASE6_V24_BUSINESS_RLS_SQL = r"""
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['agent_session_turns','document_parse_artifacts',
                          'vendor_file_segments','vendor_structured_metrics'] LOOP
    EXECUTE format('ALTER TABLE gaw_business.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE gaw_business.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS %I_scope ON gaw_business.%I', t, t);
    EXECUTE format(
      'CREATE POLICY %I_scope ON gaw_business.%I USING '
      '(org_id = COALESCE(NULLIF(current_setting(''gaw.org_id'', true), ''''), ''default'') '
      'AND project_id = current_setting(''gaw.project_id'', true) '
      'AND lot_id = current_setting(''gaw.lot_id'', true)) '
      'WITH CHECK (org_id = COALESCE(NULLIF(current_setting(''gaw.org_id'', true), ''''), ''default'') '
      'AND project_id = current_setting(''gaw.project_id'', true) '
      'AND lot_id = current_setting(''gaw.lot_id'', true))',
      t, t
    );
  END LOOP;
END $$;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gaw_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.agent_session_turns TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.document_parse_artifacts TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.vendor_file_segments TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_business.vendor_structured_metrics TO gaw_app;
  END IF;
END $$;
"""

PHASE7_V25_ORG_TENANCY_SQL = r"""
-- Schema V25: organization tenancy + parse cache + audit envelope columns.
DO $$
DECLARE t text;
BEGIN
  FOR t IN SELECT tablename FROM pg_tables
           WHERE schemaname = 'gaw_business' AND tablename <> 'schema_migrations' LOOP
    EXECUTE format('ALTER TABLE gaw_business.%I ADD COLUMN IF NOT EXISTS org_id text NOT NULL DEFAULT ''default''', t);
    EXECUTE format('ALTER TABLE gaw_business.%I ALTER COLUMN org_id SET DEFAULT NULLIF(current_setting(''gaw.org_id'', true), '''')', t);
  END LOOP;
END $$;

DO $$
DECLARE
  t text;
  cname text;
BEGIN
  FOR t IN SELECT tablename FROM pg_tables
           WHERE schemaname = 'gaw_business' AND tablename <> 'schema_migrations' LOOP
    cname := left(t || '_org_id_nonempty', 63);
    IF NOT EXISTS (
      SELECT 1 FROM pg_constraint
       WHERE conrelid = format('gaw_business.%I', t)::regclass AND conname = cname
    ) THEN
      EXECUTE format('ALTER TABLE gaw_business.%I ADD CONSTRAINT %I CHECK (org_id <> '''')', t, cname);
    END IF;
  END LOOP;
END $$;

ALTER TABLE gaw_business.workbench_tasks ADD COLUMN IF NOT EXISTS payload_json text NOT NULL DEFAULT '{}';
ALTER TABLE gaw_business.workbench_tasks ADD COLUMN IF NOT EXISTS owner_worker text;
ALTER TABLE gaw_business.workbench_tasks ADD COLUMN IF NOT EXISTS lease_expires_at timestamptz;
ALTER TABLE gaw_business.document_parse_artifacts ADD COLUMN IF NOT EXISTS owner_epoch bigint NOT NULL DEFAULT 0;

ALTER TABLE gaw_business.audit_logs ADD COLUMN IF NOT EXISTS org_id text NOT NULL DEFAULT 'default';
ALTER TABLE gaw_business.audit_logs ADD COLUMN IF NOT EXISTS actor_id text NOT NULL DEFAULT '';
ALTER TABLE gaw_business.audit_logs ADD COLUMN IF NOT EXISTS actor_type text NOT NULL DEFAULT 'human';
ALTER TABLE gaw_business.audit_logs ADD COLUMN IF NOT EXISTS trace_id text NOT NULL DEFAULT '';
ALTER TABLE gaw_business.audit_logs ADD COLUMN IF NOT EXISTS delegated_by text;
ALTER TABLE gaw_business.override_audit_log ADD COLUMN IF NOT EXISTS org_id text NOT NULL DEFAULT 'default';
ALTER TABLE gaw_business.override_audit_log ADD COLUMN IF NOT EXISTS actor_id text NOT NULL DEFAULT '';
ALTER TABLE gaw_business.override_audit_log ADD COLUMN IF NOT EXISTS actor_type text NOT NULL DEFAULT 'human';
ALTER TABLE gaw_business.override_audit_log ADD COLUMN IF NOT EXISTS delegated_by text;
ALTER TABLE gaw_business.gap_decision_events ADD COLUMN IF NOT EXISTS org_id text NOT NULL DEFAULT 'default';
ALTER TABLE gaw_business.gap_decision_events ADD COLUMN IF NOT EXISTS actor_id text NOT NULL DEFAULT '';
ALTER TABLE gaw_business.gap_decision_events ADD COLUMN IF NOT EXISTS trace_id text NOT NULL DEFAULT '';
ALTER TABLE gaw_business.gap_decision_events ADD COLUMN IF NOT EXISTS delegated_by text;
ALTER TABLE gaw_business.deviation_audit_events ADD COLUMN IF NOT EXISTS org_id text NOT NULL DEFAULT 'default';
ALTER TABLE gaw_business.deviation_audit_events ADD COLUMN IF NOT EXISTS actor_id text NOT NULL DEFAULT '';
ALTER TABLE gaw_business.deviation_audit_events ADD COLUMN IF NOT EXISTS actor_type text NOT NULL DEFAULT 'human';
ALTER TABLE gaw_business.deviation_audit_events ADD COLUMN IF NOT EXISTS trace_id text NOT NULL DEFAULT '';
ALTER TABLE gaw_business.deviation_audit_events ADD COLUMN IF NOT EXISTS delegated_by text;

CREATE TABLE IF NOT EXISTS gaw_assets.parse_result_cache (
    org_id text NOT NULL DEFAULT 'default',
    file_sha256 text NOT NULL CHECK (length(file_sha256) = 64),
    parser_id text NOT NULL,
    parser_version text NOT NULL,
    ocr_profile text NOT NULL,
    evidence_index_blob_key text NOT NULL,
    page_report_json text NOT NULL DEFAULT '{}',
    page_count integer NOT NULL DEFAULT 0 CHECK (page_count >= 0),
    origin_log_id text NOT NULL,
    hit_count integer NOT NULL DEFAULT 0 CHECK (hit_count >= 0),
    created_at text NOT NULL,
    expires_at text NOT NULL,
    PRIMARY KEY (org_id, file_sha256, parser_id, parser_version, ocr_profile)
);
CREATE INDEX IF NOT EXISTS parse_result_cache_org_expiry
    ON gaw_assets.parse_result_cache(org_id, expires_at);
ALTER TABLE gaw_assets.vendor_product_assets ADD COLUMN IF NOT EXISTS org_id text NOT NULL DEFAULT 'default';
ALTER TABLE gaw_assets.style_profiles ADD COLUMN IF NOT EXISTS org_id text NOT NULL DEFAULT 'default';
ALTER TABLE gaw_assets.style_rules ADD COLUMN IF NOT EXISTS org_id text NOT NULL DEFAULT 'default';

ALTER TABLE gaw_business.workspace_events DROP CONSTRAINT IF EXISTS workspace_events_event_type_check;
ALTER TABLE gaw_business.workspace_events ADD CONSTRAINT workspace_events_event_type_check CHECK (
    event_type IN (
        'tender.updated','deviation.updated','draft.updated','vendor.updated',
        'gaps.updated','template.updated','style.updated','review.updated',
        'human_lock.changed','parse.completed','parse.degraded'
    )
);

INSERT INTO gaw_business.schema_migrations(version, migration_name, installed_at)
VALUES (25, 'v20_phase_c_org_tenancy_and_parse_cache', '2026-12-26T00:00:00Z')
ON CONFLICT (version) DO NOTHING;
"""

PHASE7_V25_ORG_RLS_SQL = r"""
DO $$
DECLARE
  t text;
  pol text;
  cols text[];
  cname text;
BEGIN
  FOR t IN SELECT tablename FROM pg_tables
           WHERE schemaname = 'gaw_business' AND tablename <> 'schema_migrations' LOOP
    EXECUTE format('ALTER TABLE gaw_business.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE gaw_business.%I FORCE ROW LEVEL SECURITY', t);
    FOR pol IN SELECT policyname FROM pg_policies
               WHERE schemaname = 'gaw_business' AND tablename = t LOOP
      EXECUTE format('DROP POLICY IF EXISTS %I ON gaw_business.%I', pol, t);
    END LOOP;
    SELECT array_agg(attname) INTO cols
      FROM pg_attribute
     WHERE attrelid = format('gaw_business.%I', t)::regclass
       AND attnum > 0 AND NOT attisdropped;
    IF t = 'workbench_commands' THEN
      EXECUTE format(
        'CREATE POLICY workbench_commands_actor ON gaw_business.%I USING '
        '(org_id = NULLIF(current_setting(''gaw.org_id'', true), '''') '
        'AND project_id = current_setting(''gaw.project_id'', true) '
        'AND lot_id = current_setting(''gaw.lot_id'', true) '
        'AND actor_subject = current_setting(''gaw.subject'', true)) '
        'WITH CHECK (org_id = NULLIF(current_setting(''gaw.org_id'', true), '''') '
        'AND project_id = current_setting(''gaw.project_id'', true) '
        'AND lot_id = current_setting(''gaw.lot_id'', true) '
        'AND actor_subject = current_setting(''gaw.subject'', true))', t);
    ELSIF t = 'worker_scopes' THEN
      EXECUTE format(
        'CREATE POLICY %I_tenant_scope ON gaw_business.%I USING '
        '(org_id = NULLIF(current_setting(''gaw.org_id'', true), '''') '
        'AND project_id = current_setting(''gaw.project_id'', true) '
        'AND lot_id = current_setting(''gaw.lot_id'', true)) '
        'WITH CHECK (org_id = NULLIF(current_setting(''gaw.org_id'', true), '''') '
        'AND project_id = current_setting(''gaw.project_id'', true) '
        'AND lot_id = current_setting(''gaw.lot_id'', true))', t, t);
      EXECUTE format(
        'CREATE POLICY %I_discovery ON gaw_business.%I FOR SELECT USING '
        '(current_setting(''gaw.worker_discovery'', true) = ''1'')', t, t);
    ELSIF t = 'acl_grants' THEN
      EXECUTE format(
        'CREATE POLICY %I_tenant_scope ON gaw_business.%I USING '
        '(org_id = NULLIF(current_setting(''gaw.org_id'', true), '''') '
        'AND subject_id = current_setting(''gaw.subject'', true)) '
        'WITH CHECK (org_id = NULLIF(current_setting(''gaw.org_id'', true), '''') '
        'AND subject_id = current_setting(''gaw.subject'', true))', t, t);
    ELSIF t = 'projects' OR NOT ('project_id' = ANY(cols)) THEN
      EXECUTE format(
        'CREATE POLICY %I_tenant_scope ON gaw_business.%I USING '
        '(org_id = NULLIF(current_setting(''gaw.org_id'', true), '''')) '
        'WITH CHECK (org_id = NULLIF(current_setting(''gaw.org_id'', true), ''''))', t, t);
    ELSIF 'lot_id' = ANY(cols) THEN
      EXECUTE format(
        'CREATE POLICY %I_tenant_scope ON gaw_business.%I USING '
        '(org_id = NULLIF(current_setting(''gaw.org_id'', true), '''') '
        'AND project_id = current_setting(''gaw.project_id'', true) '
        'AND lot_id = current_setting(''gaw.lot_id'', true)) '
        'WITH CHECK (org_id = NULLIF(current_setting(''gaw.org_id'', true), '''') '
        'AND project_id = current_setting(''gaw.project_id'', true) '
        'AND lot_id = current_setting(''gaw.lot_id'', true))', t, t);
    ELSE
      EXECUTE format(
        'CREATE POLICY %I_tenant_scope ON gaw_business.%I USING '
        '(org_id = NULLIF(current_setting(''gaw.org_id'', true), '''') '
        'AND project_id = current_setting(''gaw.project_id'', true)) '
        'WITH CHECK (org_id = NULLIF(current_setting(''gaw.org_id'', true), '''') '
        'AND project_id = current_setting(''gaw.project_id'', true))', t, t);
    END IF;
  END LOOP;

  FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'gaw_assets' LOOP
    EXECUTE format('ALTER TABLE gaw_assets.%I ADD COLUMN IF NOT EXISTS org_id text NOT NULL DEFAULT ''default''', t);
    EXECUTE format('ALTER TABLE gaw_assets.%I ALTER COLUMN org_id SET DEFAULT NULLIF(current_setting(''gaw.org_id'', true), '''')', t);
    cname := left(t || '_org_id_nonempty', 63);
    IF NOT EXISTS (
      SELECT 1 FROM pg_constraint
       WHERE conrelid = format('gaw_assets.%I', t)::regclass AND conname = cname
    ) THEN
      EXECUTE format('ALTER TABLE gaw_assets.%I ADD CONSTRAINT %I CHECK (org_id <> '''')', t, cname);
    END IF;
    EXECUTE format('ALTER TABLE gaw_assets.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE gaw_assets.%I FORCE ROW LEVEL SECURITY', t);
    FOR pol IN SELECT policyname FROM pg_policies
               WHERE schemaname = 'gaw_assets' AND tablename = t LOOP
      EXECUTE format('DROP POLICY IF EXISTS %I ON gaw_assets.%I', pol, t);
    END LOOP;
    EXECUTE format(
      'CREATE POLICY %I_tenant_scope ON gaw_assets.%I USING '
      '(org_id = NULLIF(current_setting(''gaw.org_id'', true), '''')) '
      'WITH CHECK (org_id = NULLIF(current_setting(''gaw.org_id'', true), ''''))', t, t);
  END LOOP;
END $$;

DO $$
DECLARE t text;
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gaw_app') THEN
    FOREACH t IN ARRAY ARRAY[
      'phase2b_lot_state','phase2b_task_payloads','phase2b_ocr_units',
      'phase2b_review_runs','phase2b_review_inputs','phase2b_review_findings',
      'phase2b_finding_dispositions','working_document_state','source_annotations',
      'outline_cards','table_templates','reconciliation_reports'
    ] LOOP
      EXECUTE format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE gaw_business.%I FROM gaw_app', t);
    END LOOP;
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA gaw_business TO gaw_app;
    GRANT SELECT (org_id) ON TABLE gaw_business.worker_scopes TO gaw_app;
    GRANT USAGE ON SCHEMA gaw_assets TO gaw_app;
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA gaw_assets TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_assets.parse_result_cache TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_assets.vendor_product_assets TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_assets.style_profiles TO gaw_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE gaw_assets.style_rules TO gaw_app;
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE gaw_business.audit_logs FROM gaw_app;
    GRANT SELECT, INSERT ON TABLE gaw_business.audit_logs TO gaw_app;
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE gaw_business.override_audit_log FROM gaw_app;
    GRANT SELECT, INSERT ON TABLE gaw_business.override_audit_log TO gaw_app;
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE gaw_business.gap_decision_events FROM gaw_app;
    GRANT SELECT, INSERT ON TABLE gaw_business.gap_decision_events TO gaw_app;
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE gaw_business.deviation_audit_events FROM gaw_app;
    GRANT SELECT, INSERT ON TABLE gaw_business.deviation_audit_events TO gaw_app;
  END IF;
END $$;

CREATE OR REPLACE FUNCTION gaw_business.reject_v25_audit_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'audit table is append-only';
END $$;
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['audit_logs','override_audit_log','gap_decision_events','deviation_audit_events'] LOOP
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON gaw_business.%I', t || '_v25_no_update_delete', t);
    EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON gaw_business.%I FOR EACH ROW EXECUTE FUNCTION gaw_business.reject_v25_audit_mutation()', t || '_v25_no_update_delete', t);
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON gaw_business.%I', t || '_v25_no_truncate', t);
    EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON gaw_business.%I FOR EACH STATEMENT EXECUTE FUNCTION gaw_business.reject_v25_audit_mutation()', t || '_v25_no_truncate', t);
  END LOOP;
END $$;
"""
