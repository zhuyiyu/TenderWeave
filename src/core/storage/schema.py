"""`project.db` v1 schema.

`core` owns migrations through `PRAGMA user_version`.  The DDL is kept in a
single script so the schema remains auditable in one place.
"""

from __future__ import annotations

from core.storage.rag_schema import BUSINESS_V7_SQL as BUSINESS_V7_SQL

SCHEMA_VERSION = 25

PRAGMAS = (
    "PRAGMA busy_timeout = 5000",
    "PRAGMA journal_mode = WAL",
    "PRAGMA synchronous = NORMAL",
    "PRAGMA foreign_keys = ON",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL,
    operator TEXT NOT NULL,
    pack_id TEXT NOT NULL,
    pack_version TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lots (
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    lot_id TEXT NOT NULL,
    name TEXT NOT NULL,
    ext_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(ext_json) AND json_type(ext_json) = 'object'),
    PRIMARY KEY (project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS sources (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    source_doc_id TEXT NOT NULL,
    source_key TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    version_label TEXT NOT NULL,
    source_kind TEXT NOT NULL CHECK (source_kind IN ('procurement','addendum','response','reference')),
    relative_path TEXT NOT NULL,
    origin_label TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    ingest_state TEXT NOT NULL CHECK (ingest_state IN ('registered','indexed','needs_manual_review')),
    ext_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(ext_json) AND json_type(ext_json) = 'object'),
    supersedes_source_doc_id TEXT,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, source_doc_id),
    UNIQUE (project_id, lot_id, source_key, version),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id),
    FOREIGN KEY (project_id, lot_id, supersedes_source_doc_id)
        REFERENCES sources(project_id, lot_id, source_doc_id)
);
CREATE TABLE IF NOT EXISTS source_units (
    unit_id INTEGER PRIMARY KEY,
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    source_doc_id TEXT NOT NULL,
    page_or_section TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal > 0),
    raw_text TEXT NOT NULL,
    search_text TEXT NOT NULL,
    UNIQUE (project_id, lot_id, source_doc_id, unit_id),
    UNIQUE (project_id, lot_id, source_doc_id, ordinal),
    FOREIGN KEY (project_id, lot_id, source_doc_id)
        REFERENCES sources(project_id, lot_id, source_doc_id)
);
CREATE INDEX IF NOT EXISTS source_units_scope ON source_units(project_id, lot_id);
CREATE VIRTUAL TABLE IF NOT EXISTS source_fts USING fts5(
    search_text, content='source_units', content_rowid='unit_id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS source_fts_insert AFTER INSERT ON source_units BEGIN
    INSERT INTO source_fts(rowid, search_text) VALUES (new.unit_id, new.search_text);
END;
CREATE TRIGGER IF NOT EXISTS source_fts_delete AFTER DELETE ON source_units BEGIN
    INSERT INTO source_fts(source_fts, rowid, search_text) VALUES ('delete', old.unit_id, old.search_text);
END;
CREATE TRIGGER IF NOT EXISTS source_fts_update AFTER UPDATE ON source_units BEGIN
    INSERT INTO source_fts(source_fts, rowid, search_text) VALUES ('delete', old.unit_id, old.search_text);
    INSERT INTO source_fts(rowid, search_text) VALUES (new.unit_id, new.search_text);
END;
CREATE TABLE IF NOT EXISTS evidences (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    evidence_id TEXT NOT NULL,
    source_doc_id TEXT NOT NULL,
    unit_id INTEGER NOT NULL,
    source_quote TEXT NOT NULL,
    locator_json TEXT NOT NULL CHECK (json_valid(locator_json) AND json_type(locator_json) = 'object'),
    supersedes_evidence_id TEXT,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, evidence_id),
    FOREIGN KEY (project_id, lot_id, source_doc_id, unit_id)
        REFERENCES source_units(project_id, lot_id, source_doc_id, unit_id),
    FOREIGN KEY (project_id, lot_id, supersedes_evidence_id)
        REFERENCES evidences(project_id, lot_id, evidence_id)
);
CREATE TABLE IF NOT EXISTS ledger_items (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    item_kind TEXT NOT NULL,
    stage INTEGER NOT NULL CHECK (stage >= 1),
    is_current INTEGER NOT NULL CHECK (is_current IN (0,1)),
    status TEXT NOT NULL CHECK (status IN ('pending','candidate','approved','returned','stale_needs_recheck','retired')),
    source_doc_id TEXT,
    source_unit_id INTEGER,
    evidence_id TEXT,
    operator TEXT NOT NULL,
    approver TEXT,
    approved_at TEXT,
    pack_id TEXT NOT NULL,
    pack_version TEXT NOT NULL,
    body_json TEXT NOT NULL CHECK (json_valid(body_json) AND json_type(body_json) = 'object'),
    ext_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(ext_json) AND json_type(ext_json) = 'object'),
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, item_id, revision),
    CHECK ((source_doc_id IS NULL) = (source_unit_id IS NULL)),
    CHECK ((approver IS NULL) = (approved_at IS NULL)),
    CHECK (status <> 'approved' OR approved_at IS NOT NULL),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id),
    FOREIGN KEY (project_id, lot_id, source_doc_id, source_unit_id)
        REFERENCES source_units(project_id, lot_id, source_doc_id, unit_id),
    FOREIGN KEY (project_id, lot_id, evidence_id) REFERENCES evidences(project_id, lot_id, evidence_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS ledger_current ON ledger_items(project_id, lot_id, item_id) WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS ledger_work ON ledger_items(project_id, lot_id, stage, status) WHERE is_current = 1;
CREATE TABLE IF NOT EXISTS dependency_edges (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    prerequisite_item_id TEXT NOT NULL,
    prerequisite_revision INTEGER NOT NULL,
    dependent_item_id TEXT NOT NULL,
    dependent_revision INTEGER NOT NULL,
    relation TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, prerequisite_item_id, prerequisite_revision,
                 dependent_item_id, dependent_revision, relation),
    CHECK (prerequisite_item_id <> dependent_item_id),
    FOREIGN KEY (project_id, lot_id, prerequisite_item_id, prerequisite_revision)
        REFERENCES ledger_items(project_id, lot_id, item_id, revision),
    FOREIGN KEY (project_id, lot_id, dependent_item_id, dependent_revision)
        REFERENCES ledger_items(project_id, lot_id, item_id, revision)
);
CREATE INDEX IF NOT EXISTS dependency_reverse ON dependency_edges(project_id, lot_id, dependent_item_id, dependent_revision);
CREATE TABLE IF NOT EXISTS rerun_plans (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    cause_source_doc_id TEXT,
    earliest_stage INTEGER NOT NULL CHECK (earliest_stage >= 1),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, plan_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id),
    FOREIGN KEY (project_id, lot_id, cause_source_doc_id) REFERENCES sources(project_id, lot_id, source_doc_id)
);
CREATE TABLE IF NOT EXISTS rerun_plan_items (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    stage INTEGER NOT NULL CHECK (stage >= 1),
    item_id TEXT NOT NULL,
    expected_revision INTEGER,
    action TEXT NOT NULL CHECK (action IN ('refresh','create','retire')),
    PRIMARY KEY (project_id, lot_id, plan_id, stage, item_id),
    CHECK ((action = 'create') = (expected_revision IS NULL)),
    FOREIGN KEY (project_id, lot_id, plan_id) REFERENCES rerun_plans(project_id, lot_id, plan_id),
    FOREIGN KEY (project_id, lot_id, item_id, expected_revision)
        REFERENCES ledger_items(project_id, lot_id, item_id, revision)
);
CREATE TABLE IF NOT EXISTS workflow_runs (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    plan_id TEXT,
    graph_version TEXT NOT NULL,
    pack_id TEXT NOT NULL,
    pack_version TEXT NOT NULL,
    operator TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued','running','waiting_review','returned','completed','superseded','failed')),
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, run_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id),
    FOREIGN KEY (project_id, lot_id, plan_id) REFERENCES rerun_plans(project_id, lot_id, plan_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS live_run ON workflow_runs(project_id, lot_id)
    WHERE status IN ('queued','running','waiting_review');
CREATE TABLE IF NOT EXISTS stage_attempts (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    stage INTEGER NOT NULL CHECK (stage >= 1),
    attempt INTEGER NOT NULL CHECK (attempt > 0),
    input_digest TEXT NOT NULL,
    committed_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, run_id, stage, attempt),
    FOREIGN KEY (project_id, lot_id, run_id) REFERENCES workflow_runs(project_id, lot_id, run_id)
);
CREATE TABLE IF NOT EXISTS checkpoints (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    stage INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    scope_digest TEXT NOT NULL,
    interrupt_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('awaiting_interrupt','pending','decision_recorded','approved',
                                             'returned','stale_needs_recheck','superseded')),
    decision_id TEXT,
    action TEXT CHECK (action IN ('approve','return')),
    reason TEXT,
    return_stage INTEGER CHECK (return_stage >= 1),
    operator TEXT NOT NULL,
    approver TEXT,
    approved_at TEXT,
    decided_at TEXT,
    pack_id TEXT NOT NULL,
    pack_version TEXT NOT NULL,
    ext_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(ext_json) AND json_type(ext_json) = 'object'),
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, checkpoint_id),
    UNIQUE (project_id, lot_id, run_id, stage, attempt),
    UNIQUE (project_id, lot_id, decision_id),
    CHECK ((decision_id IS NULL) = (action IS NULL)),
    CHECK ((action IS NULL) = (approver IS NULL)),
    CHECK (action IS NULL OR action <> 'return' OR (reason IS NOT NULL AND length(trim(reason)) > 0)),
    CHECK (return_stage IS NULL OR (action IS NOT NULL AND action = 'return')),
    CHECK (approved_at IS NULL OR (action = 'approve' AND decided_at IS NOT NULL)),
    CHECK (status <> 'approved' OR approved_at IS NOT NULL),
    FOREIGN KEY (project_id, lot_id, run_id, stage, attempt)
        REFERENCES stage_attempts(project_id, lot_id, run_id, stage, attempt)
);
CREATE TABLE IF NOT EXISTS checkpoint_items (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    item_revision INTEGER NOT NULL,
    PRIMARY KEY (project_id, lot_id, checkpoint_id, item_id, item_revision),
    FOREIGN KEY (project_id, lot_id, checkpoint_id) REFERENCES checkpoints(project_id, lot_id, checkpoint_id),
    FOREIGN KEY (project_id, lot_id, item_id, item_revision)
        REFERENCES ledger_items(project_id, lot_id, item_id, revision)
);
CREATE INDEX IF NOT EXISTS checkpoint_by_item ON checkpoint_items(project_id, lot_id, item_id, item_revision);
CREATE TABLE IF NOT EXISTS checkpoint_sources (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    source_doc_id TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, checkpoint_id, source_doc_id),
    FOREIGN KEY (project_id, lot_id, checkpoint_id) REFERENCES checkpoints(project_id, lot_id, checkpoint_id),
    FOREIGN KEY (project_id, lot_id, source_doc_id) REFERENCES sources(project_id, lot_id, source_doc_id)
);
CREATE INDEX IF NOT EXISTS checkpoint_by_source ON checkpoint_sources(project_id, lot_id, source_doc_id);
CREATE TABLE IF NOT EXISTS audit_logs (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    audit_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    operator TEXT NOT NULL,
    operation_key TEXT,
    request_digest TEXT,
    details_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(details_json) AND json_type(details_json) = 'object'),
    occurred_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, audit_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS audit_operation ON audit_logs(project_id, lot_id, operator, event_type, operation_key)
    WHERE operation_key IS NOT NULL;
PRAGMA user_version = 1;
"""

PHASE2_SCHEMA_SQL = r"""
CREATE TABLE IF NOT EXISTS tasks (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('start','rerun','export')),
    creator TEXT NOT NULL,
    run_id TEXT,
    plan_id TEXT,
    pack_id TEXT NOT NULL,
    pack_version TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('queued','running','waiting_review','returned','completed','superseded','failed')),
    revision INTEGER NOT NULL CHECK (revision > 0),
    operation_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    next_attempt_at TEXT,
    owner_epoch INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_message TEXT,
    checkpoint_id TEXT,
    checkpoint_revision INTEGER,
    stage_num INTEGER,
    result_id TEXT,
    export_profile_id TEXT,
    source_run_id TEXT,
    source_revision INTEGER,
    can_approve INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, task_id),
    UNIQUE (project_id, lot_id, creator, kind, operation_key),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS tasks_work ON tasks(project_id, lot_id, state, next_attempt_at);
CREATE TABLE IF NOT EXISTS task_work (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    target_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending','running','done','failed','superseded')),
    attempt INTEGER NOT NULL DEFAULT 0 CHECK (attempt >= 0),
    not_before TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, task_id, work_id),
    FOREIGN KEY (project_id, lot_id, task_id) REFERENCES tasks(project_id, lot_id, task_id)
);
CREATE INDEX IF NOT EXISTS task_work_ready ON task_work(project_id, lot_id, state, not_before);
CREATE TABLE IF NOT EXISTS task_events (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    event_type TEXT NOT NULL,
    state TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(details_json) AND json_type(details_json) = 'object'),
    PRIMARY KEY (project_id, lot_id, task_id, event_id),
    UNIQUE (project_id, lot_id, task_id, revision),
    FOREIGN KEY (project_id, lot_id, task_id) REFERENCES tasks(project_id, lot_id, task_id)
);
CREATE INDEX IF NOT EXISTS task_events_order ON task_events(project_id, lot_id, task_id, revision);
CREATE TABLE IF NOT EXISTS session_turns (
    project_id TEXT NOT NULL DEFAULT '',
    lot_id TEXT NOT NULL DEFAULT '',
    subject_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal > 0),
    state TEXT NOT NULL CHECK (state IN ('queued','completed','failed','superseded')),
    parent_revision INTEGER,
    request_digest TEXT NOT NULL,
    content_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(content_json) AND json_type(content_json) = 'object'),
    created_at TEXT NOT NULL,
    PRIMARY KEY (subject_id, session_id, turn_id),
    UNIQUE (subject_id, session_id, ordinal)
);
CREATE INDEX IF NOT EXISTS session_turns_order ON session_turns(subject_id, session_id, ordinal);
CREATE TABLE IF NOT EXISTS uploads (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    upload_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('intent','staged','registered','failed','cancelled')),
    original_filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    sha256 TEXT,
    storage_key TEXT,
    source_doc_id TEXT,
    error_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, upload_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS artifacts (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending','completed','failed')),
    source_run_id TEXT NOT NULL,
    source_revision INTEGER NOT NULL CHECK (source_revision > 0),
    pack_id TEXT NOT NULL,
    pack_version TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    content_type TEXT NOT NULL,
    storage_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, artifact_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS assets (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    asset_type TEXT NOT NULL,
    name TEXT NOT NULL,
    version TEXT NOT NULL,
    valid_from TEXT,
    valid_until TEXT,
    covered_models_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(covered_models_json)),
    source_doc_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('candidate','verified','archived')),
    ext_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(ext_json) AND json_type(ext_json) = 'object'),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    PRIMARY KEY (project_id, lot_id, asset_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS assets_current ON assets(project_id, lot_id, asset_id, revision);
CREATE TABLE IF NOT EXISTS placeholders (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    placeholder_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    field_id TEXT NOT NULL,
    label TEXT NOT NULL,
    value TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending','filled','needs_review')),
    revision INTEGER NOT NULL CHECK (revision > 0),
    operator TEXT,
    source TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, placeholder_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS placeholders_item ON placeholders(project_id, lot_id, item_id, state);
"""


PHASE2_V3_SQL = r"""
ALTER TABLE tasks ADD COLUMN export_profile_id TEXT;
ALTER TABLE tasks ADD COLUMN source_run_id TEXT;
ALTER TABLE tasks ADD COLUMN source_revision INTEGER;
ALTER TABLE tasks ADD COLUMN can_approve INTEGER NOT NULL DEFAULT 0;
"""


PHASE2_V4_SQL = r"""
-- T41 / design §11: annotations, outline cards, template snapshots, deviation
-- rows and four-state ledger projections.  The migration is additive except
-- for the tasks.kind CHECK, which SQLite cannot alter in place; the tasks
-- table is rebuilt with foreign_keys temporarily disabled and is validated by
-- foreign_key_check before the version is committed.
-- Compatibility: existing unqualified `INSERT INTO lots VALUES(?,?,?,?)`
-- callers (legacy imports) must keep working.  The two CAS counters live
-- in a companion table and are exposed through the core service projection.
CREATE TABLE IF NOT EXISTS lot_phase3_state (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    annotation_revision INTEGER NOT NULL DEFAULT 1 CHECK (annotation_revision > 0),
    outline_revision INTEGER NOT NULL DEFAULT 1 CHECK (outline_revision > 0),
    PRIMARY KEY (project_id, lot_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
ALTER TABLE workflow_runs ADD COLUMN pack_profile TEXT;
ALTER TABLE artifacts ADD COLUMN artifact_role TEXT NOT NULL DEFAULT 'document';
ALTER TABLE artifacts ADD COLUMN export_group_id TEXT;
ALTER TABLE rerun_plan_items ADD COLUMN confirmed_addendum_directive TEXT
    CHECK (confirmed_addendum_directive IS NULL OR json_valid(confirmed_addendum_directive));

PRAGMA foreign_keys = OFF;
CREATE TABLE tasks_v4 (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN (
        'start','rerun','export','annotation_recognition','template_extract',
        'deviation_assist','reconcile'
    )),
    creator TEXT NOT NULL,
    run_id TEXT,
    plan_id TEXT,
    pack_id TEXT NOT NULL,
    pack_version TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('queued','running','waiting_review','returned','completed','superseded','failed')),
    revision INTEGER NOT NULL CHECK (revision > 0),
    operation_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    next_attempt_at TEXT,
    owner_epoch INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_message TEXT,
    checkpoint_id TEXT,
    checkpoint_revision INTEGER,
    stage_num INTEGER,
    result_id TEXT,
    export_profile_id TEXT,
    source_run_id TEXT,
    source_revision INTEGER,
    can_approve INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, task_id),
    UNIQUE (project_id, lot_id, creator, kind, operation_key),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
INSERT INTO tasks_v4(
    project_id,lot_id,task_id,kind,creator,run_id,plan_id,pack_id,pack_version,
    state,revision,operation_key,request_digest,next_attempt_at,owner_epoch,
    error_code,error_message,checkpoint_id,checkpoint_revision,stage_num,result_id,
    export_profile_id,source_run_id,source_revision,can_approve,created_at,updated_at
) SELECT
    project_id,lot_id,task_id,kind,creator,run_id,plan_id,pack_id,pack_version,
    state,revision,operation_key,request_digest,next_attempt_at,owner_epoch,
    error_code,error_message,checkpoint_id,checkpoint_revision,stage_num,result_id,
    export_profile_id,source_run_id,source_revision,can_approve,created_at,updated_at
FROM tasks;
DROP TABLE tasks;
ALTER TABLE tasks_v4 RENAME TO tasks;
CREATE INDEX IF NOT EXISTS tasks_work ON tasks(project_id, lot_id, state, next_attempt_at);
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS source_annotations (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    annotation_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    is_current INTEGER NOT NULL CHECK (is_current IN (0,1)),
    annotation_revision INTEGER NOT NULL CHECK (annotation_revision > 0),
    run_id TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    checkpoint_revision INTEGER NOT NULL CHECK (checkpoint_revision > 0),
    state TEXT NOT NULL CHECK (state IN ('active','withdrawn')),
    tag_type TEXT NOT NULL CHECK (tag_type IN ('important_star','format','deviation_format','normal')),
    note TEXT NOT NULL DEFAULT '',
    source_doc_id TEXT NOT NULL,
    source_version TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    unit_id INTEGER NOT NULL,
    page_or_section TEXT NOT NULL,
    locator_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(locator_json) AND json_type(locator_json) = 'object'),
    char_start INTEGER NOT NULL CHECK (char_start >= 0),
    char_end INTEGER NOT NULL CHECK (char_end > char_start),
    quote TEXT NOT NULL CHECK (length(quote) > 0),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    withdrawn_by TEXT,
    withdrawn_at TEXT,
    PRIMARY KEY (project_id, lot_id, annotation_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id),
    FOREIGN KEY (project_id, lot_id, source_doc_id) REFERENCES sources(project_id, lot_id, source_doc_id),
    FOREIGN KEY (project_id, lot_id, source_doc_id, unit_id)
        REFERENCES source_units(project_id, lot_id, source_doc_id, unit_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS source_annotations_current
    ON source_annotations(project_id, lot_id, annotation_id) WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS source_annotations_source
    ON source_annotations(project_id, lot_id, checkpoint_id, source_doc_id);

CREATE TABLE IF NOT EXISTS outline_cards (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    section_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    is_current INTEGER NOT NULL CHECK (is_current IN (0,1)),
    active INTEGER NOT NULL CHECK (active IN (0,1)),
    parent_section_id TEXT,
    sort_order INTEGER NOT NULL CHECK (sort_order > 0),
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    body_text TEXT NOT NULL DEFAULT '',
    body_revision INTEGER NOT NULL CHECK (body_revision > 0),
    writing_register TEXT NOT NULL DEFAULT 'technical',
    ledger_bindings_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(ledger_bindings_json)),
    outline_revision INTEGER NOT NULL CHECK (outline_revision > 0),
    format_spec_id TEXT,
    template_id TEXT,
    template_revision INTEGER,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, section_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS outline_cards_current
    ON outline_cards(project_id, lot_id, section_id) WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS outline_cards_order
    ON outline_cards(project_id, lot_id, parent_section_id, sort_order) WHERE is_current = 1;

CREATE TABLE IF NOT EXISTS outline_revision_members (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    outline_revision INTEGER NOT NULL CHECK (outline_revision > 0),
    section_id TEXT NOT NULL,
    card_revision INTEGER NOT NULL CHECK (card_revision > 0),
    PRIMARY KEY (project_id, lot_id, outline_revision, section_id),
    FOREIGN KEY (project_id, lot_id, section_id, card_revision)
        REFERENCES outline_cards(project_id, lot_id, section_id, revision)
);

CREATE TABLE IF NOT EXISTS section_cross_refs (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    origin_kind TEXT NOT NULL CHECK (origin_kind IN ('outline','deviation')),
    origin_id TEXT NOT NULL,
    origin_revision INTEGER NOT NULL CHECK (origin_revision > 0),
    occurrence_index INTEGER NOT NULL CHECK (occurrence_index >= 0),
    target_section_id TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('full','number','title')),
    char_start INTEGER NOT NULL CHECK (char_start >= 0),
    char_end INTEGER NOT NULL CHECK (char_end > char_start),
    PRIMARY KEY (project_id, lot_id, origin_kind, origin_id, origin_revision, occurrence_index)
);

CREATE TABLE IF NOT EXISTS table_templates (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    template_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    is_current INTEGER NOT NULL CHECK (is_current IN (0,1)),
    state TEXT NOT NULL CHECK (state IN ('candidate','confirmed','superseded')),
    template_kind TEXT NOT NULL CHECK (template_kind IN ('technical_deviation','commercial_deviation','fixed_commitment','fixed_response')),
    source_doc_id TEXT NOT NULL,
    source_version TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    unit_id INTEGER NOT NULL,
    locator_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(locator_json) AND json_type(locator_json) = 'object'),
    extractor_version TEXT NOT NULL,
    structure_json TEXT NOT NULL CHECK (json_valid(structure_json) AND json_type(structure_json) = 'object'),
    snapshot_sha256 TEXT NOT NULL,
    uncertain_cells_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(uncertain_cells_json)),
    review_receipt_json TEXT,
    target_section_id TEXT,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    confirmed_at TEXT,
    PRIMARY KEY (project_id, lot_id, template_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id),
    FOREIGN KEY (project_id, lot_id, source_doc_id) REFERENCES sources(project_id, lot_id, source_doc_id),
    FOREIGN KEY (project_id, lot_id, source_doc_id, unit_id)
        REFERENCES source_units(project_id, lot_id, source_doc_id, unit_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS table_templates_current
    ON table_templates(project_id, lot_id, template_id) WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS table_templates_source
    ON table_templates(project_id, lot_id, source_doc_id, state);

CREATE TABLE IF NOT EXISTS deviation_rows (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    row_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    is_current INTEGER NOT NULL CHECK (is_current IN (0,1)),
    template_id TEXT NOT NULL,
    template_revision INTEGER NOT NULL,
    row_ordinal INTEGER NOT NULL CHECK (row_ordinal > 0),
    req_id TEXT NOT NULL,
    requirement_revision INTEGER NOT NULL,
    section_id TEXT,
    source_json TEXT NOT NULL CHECK (json_valid(source_json) AND json_type(source_json) = 'object'),
    response_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(response_json) AND json_type(response_json) = 'object'),
    grounding_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(grounding_json) AND json_type(grounding_json) = 'object'),
    review_state TEXT NOT NULL DEFAULT 'ai_suggested_pending_review'
        CHECK (review_state IN ('ai_suggested_pending_review','reviewed','returned','disposed')),
    review_receipt_json TEXT,
    disposition_json TEXT,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, row_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id),
    FOREIGN KEY (project_id, lot_id, template_id, template_revision)
        REFERENCES table_templates(project_id, lot_id, template_id, revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS deviation_rows_current
    ON deviation_rows(project_id, lot_id, row_id) WHERE is_current = 1;
CREATE UNIQUE INDEX IF NOT EXISTS deviation_rows_template_order
    ON deviation_rows(project_id, lot_id, template_id, template_revision, row_ordinal)
    WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS deviation_rows_grounding
    ON deviation_rows(project_id, lot_id, review_state);

CREATE TABLE IF NOT EXISTS ledger_milestones (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    item_revision INTEGER NOT NULL,
    milestone TEXT NOT NULL CHECK (milestone IN ('identified','drafted','evidenced','verified')),
    state TEXT NOT NULL CHECK (state IN ('pending','recorded','stale')),
    basis_refs_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(basis_refs_json)),
    receipt_id TEXT,
    recorded_at TEXT,
    actor TEXT,
    PRIMARY KEY (project_id, lot_id, item_id, item_revision, milestone)
);

CREATE TABLE IF NOT EXISTS reconciliation_reports (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    report_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    is_current INTEGER NOT NULL CHECK (is_current IN (0,1)),
    template_id TEXT NOT NULL,
    template_revision INTEGER NOT NULL,
    baseline_side TEXT NOT NULL CHECK (baseline_side IN ('word','excel')),
    inputs_json TEXT NOT NULL CHECK (json_valid(inputs_json) AND json_type(inputs_json) = 'object'),
    report_json TEXT NOT NULL CHECK (json_valid(report_json) AND json_type(report_json) = 'object'),
    snapshot_sha256 TEXT NOT NULL,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, report_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS reconciliation_reports_current
    ON reconciliation_reports(project_id, lot_id, report_id) WHERE is_current = 1;

CREATE TABLE IF NOT EXISTS annotation_recognition_batches (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    is_current INTEGER NOT NULL CHECK (is_current IN (0,1)),
    run_id TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    checkpoint_revision INTEGER NOT NULL,
    annotation_revision INTEGER NOT NULL,
    input_sha256 TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending','completed','failed')),
    suggestions_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(suggestions_json)),
    conflicts_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(conflicts_json)),
    notices_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(notices_json)),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, batch_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS annotation_batches_current
    ON annotation_recognition_batches(project_id, lot_id, batch_id) WHERE is_current = 1;

PRAGMA user_version = 4;
"""


PHASE2_V5_SQL = r"""
-- T50 §12: working document IR, persistent paragraph marks and assist candidates.
CREATE TABLE IF NOT EXISTS working_document_state (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    document_revision INTEGER NOT NULL DEFAULT 1 CHECK (document_revision > 0),
    marks_revision INTEGER NOT NULL DEFAULT 1 CHECK (marks_revision > 0),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS document_block_versions (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    document_kind TEXT NOT NULL CHECK (document_kind IN ('working','source','artifact')),
    document_id TEXT NOT NULL,
    paragraph_id TEXT NOT NULL,
    content_revision INTEGER NOT NULL CHECK (content_revision > 0),
    block_kind TEXT NOT NULL CHECK (block_kind IN ('heading','paragraph','table','table_row','table_cell')),
    target_kind TEXT,
    target_id TEXT,
    target_revision INTEGER,
    body_revision INTEGER,
    field TEXT,
    paragraph_index INTEGER NOT NULL CHECK (paragraph_index >= 0),
    locator_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(locator_json)),
    content_digest TEXT NOT NULL,
    is_current INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0,1)),
    is_tombstone INTEGER NOT NULL DEFAULT 0 CHECK (is_tombstone IN (0,1)),
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, document_kind, document_id, paragraph_id, content_revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS document_block_current
    ON document_block_versions(project_id, lot_id, document_kind, document_id, paragraph_id)
    WHERE is_current = 1;

CREATE TABLE IF NOT EXISTS document_marks (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    mark_id TEXT NOT NULL,
    document_kind TEXT NOT NULL CHECK (document_kind IN ('working','source','artifact')),
    document_id TEXT NOT NULL,
    target_kind TEXT,
    target_id TEXT,
    target_revision INTEGER,
    paragraph_id TEXT NOT NULL,
    paragraph_index INTEGER NOT NULL,
    content_revision INTEGER NOT NULL,
    quote TEXT NOT NULL,
    locator_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(locator_json)),
    mark_type TEXT NOT NULL CHECK (mark_type IN ('important','needs_edit','needs_evidence','note')),
    note TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL CHECK (state IN ('open','resolved','dismissed')),
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    resolved_by TEXT,
    resolved_at TEXT,
    resolution_reason TEXT,
    resolved_content_revision INTEGER,
    dismissed_by TEXT,
    dismissed_at TEXT,
    PRIMARY KEY (project_id, lot_id, mark_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS document_marks_state
    ON document_marks(project_id, lot_id, state, mark_type, mark_id);
CREATE INDEX IF NOT EXISTS document_marks_block
    ON document_marks(project_id, lot_id, document_kind, document_id, paragraph_id);

CREATE TABLE IF NOT EXISTS document_assists (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    assist_id TEXT NOT NULL,
    task_id TEXT,
    mode TEXT NOT NULL CHECK (mode IN ('rewrite','strengthen_evidence')),
    writing_register TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    base_revision INTEGER NOT NULL,
    base_outline_revision INTEGER NOT NULL,
    input_sha256 TEXT NOT NULL,
    pack_id TEXT NOT NULL,
    pack_version TEXT NOT NULL,
    run_id TEXT,
    instruction TEXT NOT NULL DEFAULT '',
    linked_mark_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(linked_mark_ids_json)),
    evidence_bindings_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(evidence_bindings_json)),
    state TEXT NOT NULL CHECK (state IN ('queued','running','pending_review','blocked','failed','stale','applied','discarded','undone')),
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    output_json TEXT,
    findings_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(findings_json)),
    applied_revision TEXT,
    previous_text_snapshot TEXT,
    undone_by_revision TEXT,
    operator TEXT NOT NULL,
    applied_by TEXT,
    applied_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, assist_id),
    UNIQUE (project_id, lot_id, task_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS document_assists_state
    ON document_assists(project_id, lot_id, state, updated_at, assist_id);

CREATE TABLE IF NOT EXISTS document_assist_targets (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    assist_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    paragraph_id TEXT NOT NULL,
    expected_revision INTEGER NOT NULL,
    expected_content_revision INTEGER NOT NULL,
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    target_revision INTEGER NOT NULL,
    PRIMARY KEY (project_id, lot_id, assist_id, ordinal),
    FOREIGN KEY (project_id, lot_id, assist_id) REFERENCES document_assists(project_id, lot_id, assist_id)
);

-- Extend tasks.kind with paragraph_assist without losing the v4 table data.
PRAGMA foreign_keys = OFF;
CREATE TABLE tasks_v5 (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, task_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN (
        'start','rerun','export','annotation_recognition','template_extract',
        'deviation_assist','reconcile','paragraph_assist'
    )),
    creator TEXT NOT NULL, run_id TEXT, plan_id TEXT, pack_id TEXT NOT NULL,
    pack_version TEXT NOT NULL, state TEXT NOT NULL CHECK (state IN ('queued','running','waiting_review','returned','completed','superseded','failed')),
    revision INTEGER NOT NULL CHECK (revision > 0), operation_key TEXT NOT NULL,
    request_digest TEXT NOT NULL, next_attempt_at TEXT, owner_epoch INTEGER NOT NULL DEFAULT 0,
    error_code TEXT, error_message TEXT, checkpoint_id TEXT, checkpoint_revision INTEGER,
    stage_num INTEGER, result_id TEXT, export_profile_id TEXT, source_run_id TEXT,
    source_revision INTEGER, can_approve INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, task_id),
    UNIQUE (project_id, lot_id, creator, kind, operation_key),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
INSERT INTO tasks_v5 SELECT * FROM tasks;
DROP TABLE tasks;
ALTER TABLE tasks_v5 RENAME TO tasks;
CREATE INDEX IF NOT EXISTS tasks_work ON tasks(project_id, lot_id, state, next_attempt_at);
PRAGMA foreign_keys = ON;

PRAGMA user_version = 5;
"""

PHASE2_V6_SQL = r"""
-- Phase 2b business closure tables.  Every row is scope-bound and append-only
-- where it represents an audit or review decision.
CREATE TABLE IF NOT EXISTS phase2b_task_payloads (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, task_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS phase2b_lot_state (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    ledger_revision INTEGER NOT NULL DEFAULT 1,
    intake_revision INTEGER NOT NULL DEFAULT 1,
    policy_revision INTEGER NOT NULL DEFAULT 1,
    require_assembly_review INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS requirement_material_reviews (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    item_revision INTEGER NOT NULL,
    material_owner TEXT,
    deliverable_kind TEXT,
    is_quote_stage_vendor_item INTEGER NOT NULL DEFAULT 0,
    vendor_label TEXT,
    state TEXT NOT NULL CHECK (state IN ('unassigned','proposed','confirmed','stale_needs_recheck')),
    anchor_json TEXT NOT NULL DEFAULT '{}',
    context_digest TEXT NOT NULL,
    reviewed_by TEXT,
    reviewed_at TEXT,
    reason TEXT NOT NULL DEFAULT '',
    audit_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, item_id, item_revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS requirement_material_reviews_state
    ON requirement_material_reviews(project_id, lot_id, state, item_id);

CREATE TABLE IF NOT EXISTS phase2b_ocr_units (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    ocr_unit_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    source_doc_id TEXT NOT NULL,
    physical_page_no INTEGER NOT NULL,
    reading_order INTEGER NOT NULL DEFAULT 0,
    extraction_method TEXT NOT NULL,
    adapter_version TEXT NOT NULL,
    model_id TEXT,
    ocr_unverified INTEGER NOT NULL DEFAULT 1,
    review_state TEXT NOT NULL CHECK (review_state IN ('pending','human_confirmed_ocr','discarded')),
    raw_text TEXT NOT NULL DEFAULT '',
    reviewed_text TEXT,
    reviewed_by TEXT,
    reviewed_at TEXT,
    reason TEXT NOT NULL DEFAULT '',
    audit_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, ocr_unit_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS outline_media_attachments (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    attachment_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    section_id TEXT NOT NULL,
    card_revision INTEGER NOT NULL,
    outline_revision INTEGER NOT NULL,
    source_doc_id TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    physical_pages_json TEXT NOT NULL DEFAULT '[]',
    position INTEGER NOT NULL DEFAULT 0,
    caption TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL CHECK (state IN ('pending','confirmed','rejected','stale_needs_recheck')),
    audit_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, attachment_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS outline_media_revision_members (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    outline_revision INTEGER NOT NULL,
    attachment_id TEXT NOT NULL,
    attachment_revision INTEGER NOT NULL,
    PRIMARY KEY (project_id, lot_id, outline_revision, attachment_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS vendor_intake_batches (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    vendor_label TEXT,
    received_on TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'open',
    operator TEXT NOT NULL,
    audit_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, batch_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS vendor_intake_files (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    file_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    source_doc_id TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    media_type TEXT NOT NULL,
    material_kind TEXT NOT NULL,
    state TEXT NOT NULL,
    replaces_file_ref TEXT,
    operator TEXT NOT NULL,
    audit_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, file_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS vendor_intake_requirement_links (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    file_id TEXT NOT NULL,
    req_id TEXT NOT NULL,
    item_revision INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, file_id, req_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS phase2b_review_runs (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    review_run_id TEXT NOT NULL,
    review_kind TEXT NOT NULL CHECK (review_kind IN ('vendor_reconciliation','external_technical_review','whole_bid_assembly_qa')),
    report_revision INTEGER NOT NULL DEFAULT 1,
    task_id TEXT,
    ledger_revision INTEGER NOT NULL,
    baseline_run_id TEXT,
    pack_id TEXT NOT NULL,
    pack_version TEXT NOT NULL,
    rule_set_version TEXT NOT NULL DEFAULT 'phase2b-det-v1',
    policy_revision INTEGER NOT NULL DEFAULT 1,
    input_digest TEXT NOT NULL,
    input_roles_json TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL CHECK (state IN ('queued','running','completed','failed')),
    report_json TEXT,
    unverified_scopes_json TEXT NOT NULL DEFAULT '[]',
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, review_run_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS phase2b_review_inputs (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    review_run_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    input_role TEXT NOT NULL,
    source_doc_id TEXT,
    source_sha256 TEXT,
    artifact_id TEXT,
    artifact_sha256 TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, review_run_id, ordinal),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS phase2b_review_findings (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    review_run_id TEXT NOT NULL,
    finding_id TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    finding_type TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('blocker','human_decision_required','improvement')),
    req_id TEXT,
    input_side TEXT,
    baseline_location_json TEXT NOT NULL DEFAULT '{}',
    input_location_json TEXT NOT NULL DEFAULT '{}',
    redacted_excerpt TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL,
    suggested_fix TEXT NOT NULL DEFAULT '',
    checked INTEGER NOT NULL DEFAULT 1,
    in_reference_or_case_section INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, review_run_id, finding_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS phase2b_finding_dispositions (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    review_run_id TEXT NOT NULL,
    finding_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    report_revision INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('addressed','ignored_with_reason','referred')),
    reason TEXT NOT NULL DEFAULT '',
    reviewed_by TEXT NOT NULL,
    reviewed_at TEXT NOT NULL,
    audit_id TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, review_run_id, finding_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS phase2b_review_findings_severity
    ON phase2b_review_findings(project_id, lot_id, review_run_id, severity, finding_id);

-- Extend tasks.kind for Phase 2b durable background work.
PRAGMA foreign_keys = OFF;
CREATE TABLE tasks_v6 (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, task_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN (
        'start','rerun','export','annotation_recognition','template_extract',
        'deviation_assist','reconcile','paragraph_assist',
        'phase2b_ingest','media_render','ocr_extract','vendor_reconciliation',
        'external_technical_review','whole_bid_assembly_qa'
    )),
    creator TEXT NOT NULL, run_id TEXT, plan_id TEXT, pack_id TEXT NOT NULL,
    pack_version TEXT NOT NULL, state TEXT NOT NULL CHECK (state IN ('queued','running','waiting_review','returned','completed','superseded','failed')),
    revision INTEGER NOT NULL CHECK (revision > 0), operation_key TEXT NOT NULL,
    request_digest TEXT NOT NULL, next_attempt_at TEXT, owner_epoch INTEGER NOT NULL DEFAULT 0,
    error_code TEXT, error_message TEXT, checkpoint_id TEXT, checkpoint_revision INTEGER,
    stage_num INTEGER, result_id TEXT, export_profile_id TEXT, source_run_id TEXT,
    source_revision INTEGER, can_approve INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, task_id),
    UNIQUE (project_id, lot_id, creator, kind, operation_key),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
INSERT INTO tasks_v6 SELECT * FROM tasks;
DROP TABLE tasks;
ALTER TABLE tasks_v6 RENAME TO tasks;
CREATE INDEX IF NOT EXISTS tasks_work ON tasks(project_id, lot_id, state, next_attempt_at);
PRAGMA foreign_keys = ON;

PRAGMA user_version = 6;
"""

