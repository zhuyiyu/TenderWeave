"""SQLite business schema v8: GAW V1.1 workbench, audit and document tables.

The migration is deliberately additive.  Existing V7 tables and their
append-only history remain untouched; V1.1 state is kept in scoped tables
whose primary keys always begin with ``(project_id, lot_id)``.
"""

from __future__ import annotations

BUSINESS_V8_SQL = r"""
CREATE TABLE IF NOT EXISTS lot_workbench_state (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'v11' CHECK (mode IN ('legacy','v11')),
    baseline_revision INTEGER NOT NULL DEFAULT 0 CHECK (baseline_revision >= 0),
    assignment_revision INTEGER NOT NULL DEFAULT 0 CHECK (assignment_revision >= 0),
    intake_revision INTEGER NOT NULL DEFAULT 0 CHECK (intake_revision >= 0),
    deviation_revision INTEGER NOT NULL DEFAULT 0 CHECK (deviation_revision >= 0),
    document_revision INTEGER NOT NULL DEFAULT 0 CHECK (document_revision >= 0),
    current_assembly_id TEXT,
    current_assembly_revision INTEGER NOT NULL DEFAULT 0 CHECK (current_assembly_revision >= 0),
    deadline_at TEXT,
    deadline_revision INTEGER NOT NULL DEFAULT 0 CHECK (deadline_revision >= 0),
    temporary_owner TEXT,
    expires_at TEXT,
    operator TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS workbench_resumes (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    actor_subject TEXT NOT NULL,
    module TEXT NOT NULL CHECK (module IN ('tender','vendors','deviation','editor','check')),
    entity_id TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, actor_subject),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS workbench_commands (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    actor_subject TEXT NOT NULL,
    command TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    request_digest TEXT NOT NULL CHECK (length(request_digest) = 64),
    receipt_json TEXT NOT NULL CHECK (json_valid(receipt_json) AND json_type(receipt_json) = 'object'),
    task_id TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, actor_subject, command, operation_key),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS quick_workspaces (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    actor_subject TEXT NOT NULL,
    purpose TEXT NOT NULL CHECK (purpose IN ('vendor_checklist','bid_review')),
    operation_key TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    promoted INTEGER NOT NULL DEFAULT 0 CHECK (promoted IN (0,1)),
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id),
    UNIQUE (actor_subject, purpose, operation_key),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS workbench_tasks (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    zone_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('queued','running','completed','failed','superseded','cancelled')),
    revision INTEGER NOT NULL CHECK (revision > 0),
    progress_json TEXT CHECK (progress_json IS NULL OR (json_valid(progress_json) AND json_type(progress_json) = 'object')),
    result_json TEXT CHECK (result_json IS NULL OR (json_valid(result_json) AND json_type(result_json) = 'object')),
    error_json TEXT CHECK (error_json IS NULL OR (json_valid(error_json) AND json_type(error_json) = 'object')),
    subject_type TEXT,
    subject_id TEXT,
    actor_subject TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, task_id),
    UNIQUE (project_id, lot_id, actor_subject, operation_key),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS workbench_tasks_list ON workbench_tasks(project_id, lot_id, state, updated_at);

CREATE TABLE IF NOT EXISTS workbench_task_events (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    event_type TEXT NOT NULL CHECK (event_type IN ('state','progress','notice')),
    state TEXT NOT NULL,
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json) AND json_type(payload_json) = 'object'),
    occurred_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, task_id, event_id),
    FOREIGN KEY (project_id, lot_id, task_id)
        REFERENCES workbench_tasks(project_id, lot_id, task_id)
);

CREATE TABLE IF NOT EXISTS workbench_zone_locks (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    zone_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    epoch INTEGER NOT NULL DEFAULT 1 CHECK (epoch > 0),
    lease_until TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, zone_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS v11_requirements (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    req_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    requirement_level TEXT NOT NULL CHECK (requirement_level IN ('star_disqualify','triangle_key','scoring','normal')),
    original_marker TEXT,
    clause_label TEXT,
    title TEXT NOT NULL,
    source_doc_id TEXT NOT NULL,
    source_version INTEGER NOT NULL CHECK (source_version > 0),
    source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64),
    source_quote TEXT NOT NULL,
    score_points TEXT,
    level_needs_review INTEGER NOT NULL DEFAULT 0 CHECK (level_needs_review IN (0,1)),
    change_kind TEXT NOT NULL DEFAULT 'unchanged' CHECK (change_kind IN ('added','modified','withdrawn','unchanged')),
    is_current INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0,1)),
    body_json TEXT NOT NULL CHECK (json_valid(body_json) AND json_type(body_json) = 'object'),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, req_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS v11_requirements_current
    ON v11_requirements(project_id, lot_id, requirement_level, is_current);

CREATE TABLE IF NOT EXISTS document_previews (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    preview_id TEXT NOT NULL,
    source_doc_id TEXT,
    source_version INTEGER,
    original_sha256 TEXT,
    artifact_id TEXT,
    pdf_artifact_id TEXT NOT NULL,
    pdf_sha256 TEXT NOT NULL CHECK (length(pdf_sha256) = 64),
    renderer_version TEXT NOT NULL,
    sanitizer_mode TEXT NOT NULL,
    sanitizer_version TEXT NOT NULL,
    font_profile TEXT NOT NULL,
    preview_format_version TEXT NOT NULL,
    indexer_version TEXT NOT NULL,
    page_count INTEGER NOT NULL CHECK (page_count >= 1),
    notice_json TEXT CHECK (notice_json IS NULL OR json_valid(notice_json)),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, preview_id),
    CHECK ((source_doc_id IS NOT NULL AND artifact_id IS NULL)
        OR (source_doc_id IS NULL AND artifact_id IS NOT NULL)),
    UNIQUE (project_id, lot_id, pdf_artifact_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS document_anchors (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    anchor_id TEXT NOT NULL,
    preview_id TEXT NOT NULL,
    subject_type TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    subject_revision INTEGER NOT NULL CHECK (subject_revision > 0),
    page INTEGER,
    method TEXT NOT NULL CHECK (method IN ('L1_exact','L1_lcs','L2_table','L3_ocr','L4_page','unlocated')),
    rects_json TEXT NOT NULL CHECK (json_valid(rects_json) AND json_type(rects_json) = 'array'),
    quote TEXT,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, anchor_id),
    FOREIGN KEY (project_id, lot_id, preview_id)
        REFERENCES document_previews(project_id, lot_id, preview_id)
);

CREATE TABLE IF NOT EXISTS addendum_changes (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    addendum_id TEXT NOT NULL,
    change_id TEXT NOT NULL,
    source_doc_id TEXT NOT NULL,
    baseline_revision INTEGER NOT NULL CHECK (baseline_revision >= 0),
    req_id TEXT,
    old_revision INTEGER,
    change_kind TEXT NOT NULL CHECK (change_kind IN ('added','modified','withdrawn','clarified')),
    match_state TEXT NOT NULL CHECK (match_state IN ('unique','ambiguous','unmatched')),
    new_quote TEXT,
    state TEXT NOT NULL CHECK (state IN ('candidate','effective','stale')),
    operator TEXT NOT NULL,
    approver TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, addendum_id, change_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS workbench_impacts (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    addendum_id TEXT NOT NULL,
    req_id TEXT NOT NULL,
    module TEXT NOT NULL CHECK (module IN ('vendors','deviation','editor')),
    target_id TEXT NOT NULL,
    target_revision INTEGER NOT NULL CHECK (target_revision > 0),
    old_requirement_revision INTEGER,
    new_requirement_revision INTEGER,
    state TEXT NOT NULL CHECK (state IN ('needs_sync','synced')),
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    PRIMARY KEY (project_id, lot_id, addendum_id, req_id, module, target_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS vendor_parties (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    vendor_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, vendor_id),
    UNIQUE (project_id, lot_id, normalized_name),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS vendor_batches_v11 (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    vendor_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    state TEXT NOT NULL CHECK (state IN ('received','verifying','completed','partial_failed','failed')),
    received_at TEXT NOT NULL,
    operator TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, batch_id),
    FOREIGN KEY (project_id, lot_id, vendor_id)
        REFERENCES vendor_parties(project_id, lot_id, vendor_id)
);

CREATE TABLE IF NOT EXISTS vendor_files_v11 (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    vendor_id TEXT NOT NULL,
    file_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    display_name TEXT NOT NULL,
    source_doc_id TEXT,
    source_sha256 TEXT,
    material_kind TEXT NOT NULL CHECK (material_kind IN (
        'brochure','parameter_table','test_report','qualification_cert','manufacturer_auth',
        'vendor_service_commitment','bom_config','deviation_table','other')),
    requirement_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(requirement_ids_json)),
    state TEXT NOT NULL CHECK (state IN ('received','verifying','risk','qualified','returned','superseded','failed')),
    risks_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(risks_json)),
    risk_summary TEXT,
    return_reason TEXT,
    replaces_file_id TEXT,
    preview_id TEXT,
    error_json TEXT CHECK (error_json IS NULL OR json_valid(error_json)),
    operator TEXT NOT NULL,
    approver TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, file_id, revision),
    FOREIGN KEY (project_id, lot_id, batch_id)
        REFERENCES vendor_batches_v11(project_id, lot_id, batch_id)
);

CREATE TABLE IF NOT EXISTS vendor_assignments_v11 (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    req_id TEXT NOT NULL,
    requirement_revision INTEGER NOT NULL CHECK (requirement_revision > 0),
    owner TEXT NOT NULL CHECK (owner IN ('vendor','bidder','shared','commercial_team')),
    vendor_id TEXT,
    material_kind TEXT,
    state TEXT NOT NULL CHECK (state IN ('proposed','confirmed','needs_sync')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, req_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS deviation_rows_v11 (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    row_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    req_id TEXT,
    requirement_revision INTEGER,
    response_text TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL CHECK (verdict IN ('unfilled','no_deviation','positive','negative','needs_review')),
    evidence_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(evidence_ids_json)),
    vendor_anchors_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(vendor_anchors_json)),
    needs_sync INTEGER NOT NULL DEFAULT 0 CHECK (needs_sync IN (0,1)),
    body_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(body_json)),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, row_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS deviation_imports (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    import_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    base_deviation_revision INTEGER NOT NULL CHECK (base_deviation_revision >= 0),
    source_doc_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('queued','running','ready','failed','applied')),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, import_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS deviation_import_diffs (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    import_id TEXT NOT NULL,
    diff_id TEXT NOT NULL,
    row_id TEXT,
    base_row_revision INTEGER,
    match_state TEXT NOT NULL CHECK (match_state IN ('unique','ambiguous','unmatched')),
    proposal_json TEXT NOT NULL CHECK (json_valid(proposal_json) AND json_type(proposal_json) = 'object'),
    risks_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(risks_json)),
    decided_action TEXT CHECK (decided_action IS NULL OR decided_action IN ('accept','keep')),
    decided_row_id TEXT,
    operator TEXT,
    decided_at TEXT,
    PRIMARY KEY (project_id, lot_id, import_id, diff_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS document_modules (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    module_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('chapter','deviation','vendor_brochure','qualification_attachment')),
    parent_module_id TEXT,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    current_revision INTEGER NOT NULL CHECK (current_revision > 0),
    state TEXT NOT NULL CHECK (state IN ('pending','editing','ready','needs_sync')),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, module_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS document_module_revisions (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    module_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    title TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending','editing','ready','needs_sync')),
    artifact_id TEXT,
    source_refs_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(source_refs_json)),
    blocks_index_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(blocks_index_json)),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, module_id, revision),
    FOREIGN KEY (project_id, lot_id, module_id)
        REFERENCES document_modules(project_id, lot_id, module_id)
);

CREATE TABLE IF NOT EXISTS assembly_versions (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    assembly_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    version_no INTEGER NOT NULL CHECK (version_no >= 0),
    parent_assembly_id TEXT,
    parent_revision INTEGER,
    previous_revision INTEGER,
    baseline_revision INTEGER NOT NULL CHECK (baseline_revision >= 0),
    document_revision INTEGER NOT NULL CHECK (document_revision > 0),
    artifact_id TEXT NOT NULL,
    preview_id TEXT,
    report_id TEXT NOT NULL,
    placeholders_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(placeholders_json)),
    summary_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(summary_json)),
    operator TEXT NOT NULL,
    approver TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, assembly_id, revision),
    UNIQUE (project_id, lot_id, assembly_id, version_no, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS assembly_version_members (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    assembly_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    module_id TEXT NOT NULL,
    module_revision INTEGER NOT NULL CHECK (module_revision > 0),
    selection_mode TEXT NOT NULL CHECK (selection_mode IN ('selected','inherited','placeholder')),
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    PRIMARY KEY (project_id, lot_id, assembly_id, revision, module_id),
    FOREIGN KEY (project_id, lot_id, assembly_id, revision)
        REFERENCES assembly_versions(project_id, lot_id, assembly_id, revision)
);

CREATE TABLE IF NOT EXISTS assembly_edit_revisions (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    assembly_id TEXT NOT NULL,
    document_revision INTEGER NOT NULL CHECK (document_revision > 0),
    base_assembly_revision INTEGER NOT NULL CHECK (base_assembly_revision > 0),
    artifact_id TEXT NOT NULL,
    blocks_index_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(blocks_index_json)),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, assembly_id, document_revision),
    FOREIGN KEY (project_id, lot_id, assembly_id, base_assembly_revision)
        REFERENCES assembly_versions(project_id, lot_id, assembly_id, revision)
);

CREATE TABLE IF NOT EXISTS editor_documents (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    target_kind TEXT NOT NULL CHECK (target_kind IN ('module','assembly')),
    target_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    artifact_id TEXT NOT NULL,
    blocks_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(blocks_json)),
    body_links_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(body_links_json)),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, target_kind, target_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS rewrite_suggestions (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    target_kind TEXT NOT NULL CHECK (target_kind IN ('module','assembly')),
    target_id TEXT NOT NULL,
    suggestion_id TEXT NOT NULL,
    document_revision INTEGER NOT NULL CHECK (document_revision > 0),
    selection_json TEXT NOT NULL CHECK (json_valid(selection_json) AND json_type(selection_json) = 'object'),
    instruction TEXT NOT NULL CHECK (instruction IN ('fit_scoring','concise','expand_details','verify_basis','custom')),
    original_text TEXT NOT NULL,
    proposed_text TEXT NOT NULL,
    diff_json TEXT NOT NULL CHECK (json_valid(diff_json) AND json_type(diff_json) = 'array'),
    risks_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(risks_json)),
    state TEXT NOT NULL CHECK (state IN ('ready','applied','rejected','expired')),
    expires_at TEXT NOT NULL,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, target_kind, target_id, suggestion_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS compliance_runs (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    report_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    mode TEXT NOT NULL CHECK (mode IN ('technical','whole_bid')),
    baseline_revision INTEGER,
    compliance_redlines_locked INTEGER NOT NULL DEFAULT 1 CHECK (compliance_redlines_locked = 1),
    standalone_quick INTEGER NOT NULL DEFAULT 0 CHECK (standalone_quick IN (0,1)),
    input_refs_json TEXT NOT NULL CHECK (json_valid(input_refs_json)),
    cards_json TEXT NOT NULL CHECK (json_valid(cards_json)),
    unchecked_count INTEGER NOT NULL DEFAULT 0 CHECK (unchecked_count >= 0),
    unchecked_scope_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(unchecked_scope_json)),
    state TEXT NOT NULL CHECK (state IN ('queued','running','completed','failed')),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, report_id, revision),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS compliance_findings (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    report_id TEXT NOT NULL,
    report_revision INTEGER NOT NULL CHECK (report_revision > 0),
    finding_id TEXT NOT NULL,
    finding_revision INTEGER NOT NULL CHECK (finding_revision > 0),
    kind TEXT NOT NULL CHECK (kind IN ('disqualify','score_risk','consistency_gap','verified')),
    title TEXT NOT NULL,
    reason TEXT NOT NULL,
    next_step TEXT NOT NULL,
    tender_anchors_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(tender_anchors_json)),
    bid_anchors_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(bid_anchors_json)),
    disposition TEXT NOT NULL DEFAULT 'open' CHECK (disposition IN ('open','acknowledged','addressed','referred')),
    actions_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(actions_json)),
    technical_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(technical_json)),
    PRIMARY KEY (project_id, lot_id, report_id, finding_id, finding_revision),
    FOREIGN KEY (project_id, lot_id, report_id, report_revision)
        REFERENCES compliance_runs(project_id, lot_id, report_id, revision)
);

CREATE TABLE IF NOT EXISTS override_challenges (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    challenge_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('replace_ai_text','replace_existing_version','qualify_risky_vendor_material','export_deviation_with_pending')),
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    target_revision INTEGER NOT NULL CHECK (target_revision > 0),
    risk_summary TEXT NOT NULL,
    risks_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(risks_json)),
    statement_text TEXT NOT NULL,
    statement_version TEXT NOT NULL DEFAULT 'v1.1' CHECK (statement_version = 'v1.1'),
    command_digest TEXT NOT NULL CHECK (length(command_digest) = 64),
    risk_digest TEXT NOT NULL CHECK (length(risk_digest) = 64),
    operation_key TEXT NOT NULL,
    operator TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    bound_task_id TEXT,
    consumed_at TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, challenge_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS override_audit_log (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 1),
    audit_id TEXT NOT NULL,
    challenge_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    operator TEXT NOT NULL,
    approver TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('replace_ai_text','replace_existing_version','qualify_risky_vendor_material')),
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    target_revision INTEGER NOT NULL CHECK (target_revision > 0),
    risk_summary TEXT NOT NULL,
    statement_text TEXT NOT NULL,
    statement_version TEXT NOT NULL CHECK (statement_version = 'v1.1'),
    acknowledged INTEGER NOT NULL CHECK (acknowledged = 1),
    note TEXT NOT NULL DEFAULT '',
    request_digest TEXT NOT NULL CHECK (length(request_digest) = 64),
    prev_hash TEXT NOT NULL CHECK (length(prev_hash) = 64),
    entry_hash TEXT NOT NULL CHECK (length(entry_hash) = 64),
    PRIMARY KEY (project_id, lot_id, sequence),
    UNIQUE (project_id, lot_id, audit_id),
    UNIQUE (project_id, lot_id, challenge_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TRIGGER IF NOT EXISTS override_audit_no_update
BEFORE UPDATE ON override_audit_log
BEGIN
    SELECT RAISE(ABORT, 'override_audit_log is append-only');
END;
CREATE TRIGGER IF NOT EXISTS override_audit_no_delete
BEFORE DELETE ON override_audit_log
BEGIN
    SELECT RAISE(ABORT, 'override_audit_log is append-only');
END;

PRAGMA user_version = 8;
"""


# V1.2 slice 1: durable LLM audit, workbench task input leases and explicit
# owner/lease columns.  This migration is applied through the same exclusive
# transaction path as V8 by ``ensure_project_schema``.
BUSINESS_V9_SQL = r"""
ALTER TABLE workbench_tasks ADD COLUMN owner_epoch INTEGER NOT NULL DEFAULT 0;
ALTER TABLE workbench_tasks ADD COLUMN lease_until TEXT;
ALTER TABLE workbench_tasks ADD COLUMN started_at TEXT;

CREATE INDEX IF NOT EXISTS workbench_tasks_claim
    ON workbench_tasks(state, lease_until, updated_at);

CREATE TABLE IF NOT EXISTS workbench_task_inputs (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    actor_subject TEXT NOT NULL,
    kind TEXT NOT NULL,
    blob_id TEXT NOT NULL,
    blob_path TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    command_json TEXT NOT NULL CHECK (json_valid(command_json) AND json_type(command_json) = 'object'),
    max_bytes INTEGER NOT NULL CHECK (max_bytes > 0),
    max_expanded_bytes INTEGER NOT NULL CHECK (max_expanded_bytes > 0),
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, task_id),
    FOREIGN KEY (project_id, lot_id, task_id)
        REFERENCES workbench_tasks(project_id, lot_id, task_id)
);

CREATE TABLE IF NOT EXISTS llm_invocation_logs (
    log_id TEXT PRIMARY KEY NOT NULL,
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    slot TEXT NOT NULL CHECK (slot IN (
        'main','fast','tender_parse','vendor_verify','deviation',
        'draft_rewrite','bid_review','copilot','ocr.vision'
    )),
    provider_id TEXT,
    model_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('ok','error','cancelled','fallback_explicit')),
    error_code TEXT,
    input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
    output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0),
    latency_ms INTEGER CHECK (latency_ms IS NULL OR latency_ms >= 0),
    created_at TEXT NOT NULL,
    CHECK ((status = 'ok' AND error_code IS NULL)
        OR (status IN ('error','cancelled','fallback_explicit') AND error_code IS NOT NULL)),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE INDEX IF NOT EXISTS llm_invocation_scope_time
    ON llm_invocation_logs(project_id, lot_id, created_at);

CREATE TABLE IF NOT EXISTS llm_invocation_outbox (
    log_id TEXT PRIMARY KEY NOT NULL,
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    delivered_at TEXT,
    FOREIGN KEY (log_id) REFERENCES llm_invocation_logs(log_id)
);

CREATE INDEX IF NOT EXISTS llm_invocation_outbox_pending
    ON llm_invocation_outbox(delivered_at, log_id);

PRAGMA user_version = 9;
"""


BUSINESS_V10_SQL = r"""
CREATE TABLE IF NOT EXISTS tender_timelines (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, baseline_revision INTEGER NOT NULL,
    extracted_clarification_deadline TEXT, extracted_bid_deadline TEXT,
    extracted_submission_mode TEXT, extracted_presentation_required INTEGER,
    extracted_bid_validity_days INTEGER, manual_json TEXT NOT NULL DEFAULT '{}',
    source_quotes_json TEXT NOT NULL DEFAULT '[]', conflicts_json TEXT NOT NULL DEFAULT '[]',
    operator TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (project_id,lot_id,baseline_revision),
    FOREIGN KEY (project_id,lot_id) REFERENCES lots(project_id,lot_id)
);
CREATE TABLE IF NOT EXISTS tender_source_pairs (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, source_doc_id TEXT NOT NULL,
    source_version INTEGER NOT NULL, companion_source_doc_id TEXT NOT NULL,
    companion_version INTEGER NOT NULL, companion_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id,lot_id,source_doc_id,source_version),
    FOREIGN KEY (project_id,lot_id) REFERENCES lots(project_id,lot_id)
);
CREATE TABLE IF NOT EXISTS tender_preview_text_pages (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, preview_id TEXT NOT NULL,
    index_version TEXT NOT NULL, page INTEGER NOT NULL,
    pdf_sha256 TEXT NOT NULL, payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id,lot_id,preview_id,index_version,page),
    FOREIGN KEY (project_id,lot_id) REFERENCES lots(project_id,lot_id)
);
CREATE TABLE IF NOT EXISTS tender_requirement_locators (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, req_id TEXT NOT NULL,
    revision INTEGER NOT NULL, locator_json TEXT NOT NULL,
    PRIMARY KEY (project_id,lot_id,req_id,revision),
    FOREIGN KEY (project_id,lot_id) REFERENCES lots(project_id,lot_id)
);
CREATE TABLE IF NOT EXISTS tender_addenda_v12 (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, addendum_id TEXT NOT NULL,
    revision INTEGER NOT NULL, source_ref_json TEXT NOT NULL, baseline_revision INTEGER NOT NULL,
    changes_json TEXT NOT NULL DEFAULT '[]', timeline_json TEXT,
    state TEXT NOT NULL DEFAULT 'candidate', operator TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (project_id,lot_id,addendum_id,revision),
    FOREIGN KEY (project_id,lot_id) REFERENCES lots(project_id,lot_id)
);
CREATE TABLE IF NOT EXISTS tender_addendum_change_details (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, addendum_id TEXT NOT NULL,
    revision INTEGER NOT NULL, change_id TEXT NOT NULL, change_type TEXT NOT NULL,
    target_section_path TEXT, original_quote TEXT, addendum_quote TEXT,
    impact_summary TEXT, affected_surfaces_json TEXT NOT NULL DEFAULT '[]',
    details_json TEXT NOT NULL DEFAULT '{}', state TEXT NOT NULL DEFAULT 'candidate',
    PRIMARY KEY (project_id,lot_id,addendum_id,revision,change_id),
    FOREIGN KEY (project_id,lot_id) REFERENCES lots(project_id,lot_id)
);
CREATE TABLE IF NOT EXISTS deviation_current (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, row_id TEXT NOT NULL,
    current_revision INTEGER NOT NULL, level_rank INTEGER NOT NULL,
    owner TEXT, readiness TEXT, verdict TEXT, is_deleted INTEGER NOT NULL DEFAULT 0,
    display_order INTEGER NOT NULL, search_text TEXT NOT NULL DEFAULT '',
    deleted_batch_id TEXT, merged_into TEXT,
    PRIMARY KEY (project_id,lot_id,row_id),
    FOREIGN KEY (project_id,lot_id) REFERENCES lots(project_id,lot_id)
);
CREATE INDEX IF NOT EXISTS deviation_current_page
    ON deviation_current(project_id,lot_id,is_deleted,level_rank,display_order,row_id);
CREATE INDEX IF NOT EXISTS deviation_current_readiness
    ON deviation_current(project_id,lot_id,is_deleted,readiness,level_rank,display_order,row_id);
CREATE TABLE IF NOT EXISTS deviation_edit_batches (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, batch_id TEXT NOT NULL,
    kind TEXT NOT NULL, actor TEXT NOT NULL, operation_key TEXT NOT NULL,
    base_revision INTEGER NOT NULL, target_revision INTEGER NOT NULL,
    reason TEXT, members_json TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (project_id,lot_id,batch_id),
    FOREIGN KEY (project_id,lot_id) REFERENCES lots(project_id,lot_id)
);
CREATE TABLE IF NOT EXISTS deviation_audit_events (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, event_id TEXT NOT NULL,
    row_id TEXT, event_type TEXT NOT NULL CHECK (event_type IN
        ('row.create','row.readiness','row.unmerge','row.patch','row.delete','row.merge','row.sync_vendor')),
    payload_json TEXT NOT NULL, operator TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (project_id,lot_id,event_id),
    FOREIGN KEY (project_id,lot_id) REFERENCES lots(project_id,lot_id)
);
CREATE TABLE IF NOT EXISTS workbench_task_input_parts (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, task_id TEXT NOT NULL,
    part_role TEXT NOT NULL, blob_id TEXT NOT NULL, blob_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (project_id,lot_id,task_id,part_role),
    FOREIGN KEY (project_id,lot_id,task_id) REFERENCES workbench_tasks(project_id,lot_id,task_id)
);
ALTER TABLE deviation_imports ADD COLUMN source_version INTEGER;
ALTER TABLE deviation_imports ADD COLUMN source_sha256 TEXT;
ALTER TABLE deviation_imports ADD COLUMN baseline_revision INTEGER;
INSERT INTO deviation_current(
    project_id,lot_id,row_id,current_revision,level_rank,owner,readiness,verdict,
    is_deleted,display_order,search_text,deleted_batch_id,merged_into)
SELECT h.project_id,h.lot_id,h.row_id,h.revision,
       CASE COALESCE(r.requirement_level,'normal')
         WHEN 'star_disqualify' THEN 0 WHEN 'triangle_key' THEN 1
         WHEN 'scoring' THEN 2 ELSE 3 END,
       COALESCE(a.owner,'bidder'),'red_pending',h.verdict,0,
       ROW_NUMBER() OVER (PARTITION BY h.project_id,h.lot_id
                          ORDER BY CASE COALESCE(r.requirement_level,'normal')
                            WHEN 'star_disqualify' THEN 0 WHEN 'triangle_key' THEN 1
                            WHEN 'scoring' THEN 2 ELSE 3 END, h.row_id),
       lower(h.response_text),NULL,NULL
FROM deviation_rows_v11 h
JOIN (SELECT project_id,lot_id,row_id,MAX(revision) AS revision
      FROM deviation_rows_v11 GROUP BY project_id,lot_id,row_id) x
  ON x.project_id=h.project_id AND x.lot_id=h.lot_id AND x.row_id=h.row_id AND x.revision=h.revision
LEFT JOIN v11_requirements r
  ON r.project_id=h.project_id AND r.lot_id=h.lot_id AND r.req_id=h.req_id
 AND r.revision=h.requirement_revision
LEFT JOIN vendor_assignments_v11 a
  ON a.project_id=h.project_id AND a.lot_id=h.lot_id AND a.req_id=h.req_id
WHERE NOT EXISTS (SELECT 1 FROM deviation_current c
                  WHERE c.project_id=h.project_id AND c.lot_id=h.lot_id AND c.row_id=h.row_id);

CREATE TRIGGER IF NOT EXISTS llm_invocation_logs_no_update
BEFORE UPDATE ON llm_invocation_logs
BEGIN SELECT RAISE(ABORT, 'llm_invocation_logs is append-only'); END;
CREATE TRIGGER IF NOT EXISTS llm_invocation_logs_no_delete
BEFORE DELETE ON llm_invocation_logs
BEGIN SELECT RAISE(ABORT, 'llm_invocation_logs is append-only'); END;
CREATE TRIGGER IF NOT EXISTS deviation_audit_events_no_update
BEFORE UPDATE ON deviation_audit_events
BEGIN SELECT RAISE(ABORT, 'deviation_audit_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS deviation_audit_events_no_delete
BEFORE DELETE ON deviation_audit_events
BEGIN SELECT RAISE(ABORT, 'deviation_audit_events is append-only'); END;
PRAGMA user_version = 10;
"""

BUSINESS_V11_SQL = r"""
ALTER TABLE vendor_parties ADD COLUMN revision INTEGER NOT NULL DEFAULT 1;
ALTER TABLE vendor_parties ADD COLUMN deleted_at TEXT;
ALTER TABLE vendor_assignments_v11 ADD COLUMN material_responsibility TEXT;
ALTER TABLE vendor_files_v11 ADD COLUMN verification_json TEXT;
ALTER TABLE document_previews ADD COLUMN image_artifact_id TEXT;
ALTER TABLE lot_workbench_state ADD COLUMN outline_revision INTEGER NOT NULL DEFAULT 0;
ALTER TABLE document_modules ADD COLUMN outline_removed_at TEXT;
ALTER TABLE document_module_revisions ADD COLUMN outline_meta_json TEXT;
ALTER TABLE editor_documents ADD COLUMN composition_json TEXT;
ALTER TABLE editor_documents ADD COLUMN body_links_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE rewrite_suggestions ADD COLUMN rewrite_meta_json TEXT;
CREATE INDEX IF NOT EXISTS vendor_files_scope_state_req
    ON vendor_files_v11(project_id,lot_id,vendor_id,state,file_id);
CREATE INDEX IF NOT EXISTS vendor_assign_scope_vendor
    ON vendor_assignments_v11(project_id,lot_id,vendor_id,state,req_id);
PRAGMA user_version = 11;
"""

BUSINESS_V12_SQL = r"""
ALTER TABLE compliance_runs ADD COLUMN graph_thread_id TEXT;
ALTER TABLE compliance_runs ADD COLUMN graph_state_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE compliance_runs ADD COLUMN unverified_scope_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE compliance_runs ADD COLUMN target_files_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE compliance_runs ADD COLUMN fallback_mode TEXT;
ALTER TABLE llm_invocation_logs ADD COLUMN trace_id TEXT;
ALTER TABLE llm_invocation_logs ADD COLUMN span_id TEXT;
ALTER TABLE override_audit_log ADD COLUMN trace_id TEXT;
ALTER TABLE override_audit_log ADD COLUMN span_id TEXT;
ALTER TABLE override_audit_log ADD COLUMN hash_version INTEGER NOT NULL DEFAULT 1;
CREATE TABLE IF NOT EXISTS copilot_sessions (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    actor_subject TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    initial_client_message_id TEXT,
    active_turn_id TEXT,
    turn_lease_until TEXT,
    lease_owner TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, session_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS copilot_sessions_initial_client
    ON copilot_sessions(project_id, lot_id, actor_subject, initial_client_message_id)
    WHERE initial_client_message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS copilot_sessions_actor_time
    ON copilot_sessions(project_id, lot_id, actor_subject, updated_at, session_id);
CREATE TABLE IF NOT EXISTS copilot_messages (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    seq INTEGER NOT NULL CHECK (seq > 0),
    actor_subject TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    client_message_id TEXT,
    request_digest TEXT,
    role TEXT NOT NULL CHECK (role IN ('user','assistant')),
    state TEXT NOT NULL CHECK (state IN ('pending','streaming','complete','completed','interrupted','failed')),
    text TEXT NOT NULL DEFAULT '',
    citations_json TEXT NOT NULL DEFAULT '[]',
    draft_suggestions_json TEXT NOT NULL DEFAULT '[]',
    quick_command_id TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, session_id, message_id),
    UNIQUE (project_id, lot_id, session_id, seq),
    UNIQUE (project_id, lot_id, session_id, client_message_id, role),
    FOREIGN KEY (project_id, lot_id, session_id)
        REFERENCES copilot_sessions(project_id, lot_id, session_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS copilot_messages_actor_seq
    ON copilot_messages(project_id, lot_id, session_id, actor_subject, seq);
CREATE TRIGGER IF NOT EXISTS compliance_runs_rule_mode_guard
BEFORE INSERT ON compliance_runs
WHEN NEW.fallback_mode IS NOT NULL AND NEW.fallback_mode != 'rule_only'
BEGIN SELECT RAISE(ABORT, 'rule mode must be rule_only'); END;
CREATE TRIGGER IF NOT EXISTS compliance_runs_rule_mode_update_guard
BEFORE UPDATE OF fallback_mode ON compliance_runs
WHEN NEW.fallback_mode IS NOT NULL AND NEW.fallback_mode != 'rule_only'
BEGIN SELECT RAISE(ABORT, 'rule mode must be rule_only'); END;
PRAGMA user_version = 12;
"""

BUSINESS_V13_SQL = r"""
ALTER TABLE llm_invocation_logs ADD COLUMN prompt_override_applied INTEGER NOT NULL DEFAULT 0;
ALTER TABLE llm_invocation_logs ADD COLUMN prompt_override_slot TEXT;
ALTER TABLE llm_invocation_logs ADD COLUMN prompt_override_sha12 TEXT;
ALTER TABLE llm_invocation_logs ADD COLUMN prompt_settings_revision INTEGER;
CREATE TABLE IF NOT EXISTS review_quote_cache (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    report_id TEXT NOT NULL,
    finding_id TEXT NOT NULL,
    quote_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(quote_json)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, report_id, finding_id)
);
PRAGMA user_version = 13;
"""


BUSINESS_V14_SQL = r"""
CREATE TABLE IF NOT EXISTS tender_chapter_map (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    source_doc_id TEXT NOT NULL,
    source_version INTEGER NOT NULL CHECK (source_version > 0),
    chapter_id TEXT NOT NULL,
    parent_id TEXT,
    path TEXT NOT NULL,
    ordinal_start INTEGER NOT NULL CHECK (ordinal_start >= 0),
    ordinal_end INTEGER NOT NULL CHECK (ordinal_end >= ordinal_start),
    classification TEXT NOT NULL CHECK (classification IN ('technical_core','commercial_core','template_skip')),
    classification_source TEXT NOT NULL DEFAULT 'rule',
    source_ranges_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(source_ranges_json)),
    template_anchors_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(template_anchors_json)),
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    PRIMARY KEY (project_id,lot_id,source_doc_id,source_version,chapter_id),
    FOREIGN KEY (project_id,lot_id) REFERENCES lots(project_id,lot_id)
);
CREATE INDEX IF NOT EXISTS tender_chapter_map_order
    ON tender_chapter_map(project_id,lot_id,source_doc_id,source_version,ordinal_start,chapter_id);
CREATE VIEW IF NOT EXISTS tender_chapters_v11 AS
    SELECT project_id,lot_id,source_doc_id,source_version,chapter_id,parent_id,
           path AS chapter_path,ordinal_start,ordinal_end,classification,
           classification_source,source_ranges_json,template_anchors_json,revision
    FROM tender_chapter_map;

ALTER TABLE v11_requirements ADD COLUMN chapter_id TEXT;
ALTER TABLE v11_requirements ADD COLUMN chapter_path TEXT;
ALTER TABLE v11_requirements ADD COLUMN requirement_domain TEXT NOT NULL DEFAULT 'technical'
    CHECK (requirement_domain IN ('technical','commercial'));
ALTER TABLE v11_requirements ADD COLUMN product_group TEXT;
ALTER TABLE v11_requirements ADD COLUMN vendor_scope TEXT;
ALTER TABLE v11_requirements ADD COLUMN material_kind TEXT;
ALTER TABLE v11_requirements ADD COLUMN source_order INTEGER;
ALTER TABLE v11_requirements ADD COLUMN domain_needs_review INTEGER NOT NULL DEFAULT 0
    CHECK (domain_needs_review IN (0,1));

ALTER TABLE deviation_rows_v11 ADD COLUMN domain TEXT NOT NULL DEFAULT 'technical'
    CHECK (domain IN ('technical','commercial'));
ALTER TABLE deviation_current ADD COLUMN domain TEXT NOT NULL DEFAULT 'technical'
    CHECK (domain IN ('technical','commercial'));
ALTER TABLE llm_invocation_logs ADD COLUMN reasoning_tokens INTEGER
    CHECK (reasoning_tokens IS NULL OR reasoning_tokens >= 0);
ALTER TABLE llm_invocation_logs ADD COLUMN task_id TEXT;
ALTER TABLE llm_invocation_logs ADD COLUMN task_call_kind TEXT;

UPDATE v11_requirements
SET chapter_path = COALESCE(chapter_path, json_extract(body_json, '$.section_path'), clause_label),
    source_order = COALESCE(source_order,
        CAST(COALESCE(NULLIF(SUBSTR(req_id, 5), ''), '0') AS INTEGER)),
    requirement_domain = CASE
        WHEN lower(COALESCE(json_extract(body_json, '$.section_path'), clause_label, '')) LIKE '%商务%'
          OR lower(COALESCE(json_extract(body_json, '$.section_path'), clause_label, '')) LIKE '%资格%'
          OR lower(COALESCE(json_extract(body_json, '$.section_path'), clause_label, '')) LIKE '%合同%'
          OR lower(COALESCE(json_extract(body_json, '$.section_path'), clause_label, '')) LIKE '%报价%'
          OR lower(COALESCE(json_extract(body_json, '$.section_path'), clause_label, '')) LIKE '%评审%'
        THEN 'commercial' ELSE requirement_domain END,
    domain_needs_review = CASE
        WHEN json_extract(body_json, '$.section_path') IS NULL AND clause_label IS NULL THEN 1
        ELSE domain_needs_review END;

UPDATE deviation_rows_v11
SET domain = COALESCE((
    SELECT r.requirement_domain FROM v11_requirements r
    WHERE r.project_id = deviation_rows_v11.project_id
      AND r.lot_id = deviation_rows_v11.lot_id
      AND r.req_id = deviation_rows_v11.req_id
      AND r.revision = deviation_rows_v11.requirement_revision
    LIMIT 1
), 'technical');
UPDATE deviation_current
SET domain = COALESCE((
    SELECT d.domain FROM deviation_rows_v11 d
    WHERE d.project_id = deviation_current.project_id AND d.lot_id = deviation_current.lot_id
      AND d.row_id = deviation_current.row_id
    ORDER BY d.revision DESC LIMIT 1
), 'technical');

CREATE INDEX IF NOT EXISTS v11_requirements_domain_order
    ON v11_requirements(project_id,lot_id,is_current,requirement_domain,source_order,req_id);
CREATE INDEX IF NOT EXISTS deviation_current_domain_order
    ON deviation_current(project_id,lot_id,domain,is_deleted,display_order,row_id);
PRAGMA user_version = 14;
"""


BUSINESS_V15_SQL = r"""
CREATE TABLE IF NOT EXISTS vendor_product_allocations (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, product_group TEXT NOT NULL,
    vendor_id TEXT NOT NULL, include_common_vendor INTEGER NOT NULL DEFAULT 1
        CHECK (include_common_vendor IN (0,1)), operation_key TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id,lot_id,product_group),
    FOREIGN KEY (project_id,lot_id) REFERENCES lots(project_id,lot_id),
    FOREIGN KEY (project_id,lot_id,vendor_id) REFERENCES vendor_parties(project_id,lot_id,vendor_id)
);
CREATE TABLE IF NOT EXISTS vendor_common_assignment_overrides (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, req_id TEXT NOT NULL, vendor_id TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('include','exclude')),
    material_responsibility TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id,lot_id,req_id,vendor_id),
    FOREIGN KEY (project_id,lot_id) REFERENCES lots(project_id,lot_id),
    FOREIGN KEY (project_id,lot_id,vendor_id) REFERENCES vendor_parties(project_id,lot_id,vendor_id)
);
ALTER TABLE vendor_assignments_v11 ADD COLUMN assignment_origin TEXT NOT NULL DEFAULT 'legacy'
    CHECK (assignment_origin IN ('legacy','group','manual'));
ALTER TABLE vendor_files_v11 ADD COLUMN needs_manual_visual_review INTEGER NOT NULL DEFAULT 0
    CHECK (needs_manual_visual_review IN (0,1));
ALTER TABLE vendor_files_v11 ADD COLUMN verified_facts_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(verified_facts_json));
ALTER TABLE vendor_files_v11 ADD COLUMN visual_json TEXT;
ALTER TABLE deviation_imports ADD COLUMN domain TEXT NOT NULL DEFAULT 'technical'
    CHECK (domain IN ('technical','commercial'));
CREATE INDEX IF NOT EXISTS deviation_imports_domain
    ON deviation_imports(project_id,lot_id,domain,import_id);

DROP TRIGGER IF EXISTS override_audit_no_update;
DROP TRIGGER IF EXISTS override_audit_no_delete;
ALTER TABLE override_challenges RENAME TO override_challenges_v14;
CREATE TABLE override_challenges (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, challenge_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('replace_ai_text','replace_existing_version',
        'qualify_risky_vendor_material','export_deviation_with_pending')),
    target_type TEXT NOT NULL, target_id TEXT NOT NULL,
    target_revision INTEGER NOT NULL CHECK (target_revision > 0),
    risk_summary TEXT NOT NULL, risks_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(risks_json)),
    statement_text TEXT NOT NULL, statement_version TEXT NOT NULL DEFAULT 'v1.1' CHECK (statement_version = 'v1.1'),
    command_digest TEXT NOT NULL CHECK (length(command_digest) = 64),
    risk_digest TEXT NOT NULL CHECK (length(risk_digest) = 64),
    operation_key TEXT NOT NULL, operator TEXT NOT NULL, expires_at TEXT NOT NULL,
    bound_task_id TEXT, consumed_at TEXT, created_at TEXT NOT NULL,
    PRIMARY KEY (project_id,lot_id,challenge_id),
    FOREIGN KEY (project_id,lot_id) REFERENCES lots(project_id,lot_id)
);
INSERT INTO override_challenges(project_id,lot_id,challenge_id,action,target_type,target_id,
    target_revision,risk_summary,risks_json,statement_text,statement_version,command_digest,
    risk_digest,operation_key,operator,expires_at,bound_task_id,consumed_at,created_at)
SELECT project_id,lot_id,challenge_id,action,target_type,target_id,
    target_revision,risk_summary,risks_json,statement_text,statement_version,command_digest,
    risk_digest,operation_key,operator,expires_at,bound_task_id,consumed_at,created_at
FROM override_challenges_v14;
DROP TABLE override_challenges_v14;
ALTER TABLE override_audit_log RENAME TO override_audit_log_v14;
CREATE TABLE override_audit_log (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, sequence INTEGER NOT NULL CHECK (sequence >= 1),
    audit_id TEXT NOT NULL, challenge_id TEXT NOT NULL, occurred_at TEXT NOT NULL,
    operator TEXT NOT NULL, approver TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('replace_ai_text','replace_existing_version',
        'qualify_risky_vendor_material','export_deviation_with_pending')),
    target_type TEXT NOT NULL, target_id TEXT NOT NULL,
    target_revision INTEGER NOT NULL CHECK (target_revision > 0),
    risk_summary TEXT NOT NULL, statement_text TEXT NOT NULL,
    statement_version TEXT NOT NULL CHECK (statement_version = 'v1.1'),
    acknowledged INTEGER NOT NULL CHECK (acknowledged = 1), note TEXT NOT NULL DEFAULT '',
    request_digest TEXT NOT NULL CHECK (length(request_digest) = 64),
    prev_hash TEXT NOT NULL CHECK (length(prev_hash) = 64),
    entry_hash TEXT NOT NULL CHECK (length(entry_hash) = 64),
    trace_id TEXT, span_id TEXT, hash_version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (project_id,lot_id,sequence), UNIQUE (project_id,lot_id,audit_id),
    UNIQUE (project_id,lot_id,challenge_id),
    FOREIGN KEY (project_id,lot_id) REFERENCES lots(project_id,lot_id)
);
INSERT INTO override_audit_log(project_id,lot_id,sequence,audit_id,challenge_id,occurred_at,
    operator,approver,action,target_type,target_id,target_revision,risk_summary,statement_text,
    statement_version,acknowledged,note,request_digest,prev_hash,entry_hash,trace_id,span_id,
    hash_version)
SELECT project_id,lot_id,sequence,audit_id,challenge_id,occurred_at,
    operator,approver,action,target_type,target_id,target_revision,risk_summary,statement_text,
    statement_version,acknowledged,note,request_digest,prev_hash,entry_hash,trace_id,span_id,
    hash_version
FROM override_audit_log_v14;
DROP TABLE override_audit_log_v14;
CREATE TRIGGER override_audit_no_update BEFORE UPDATE ON override_audit_log
BEGIN SELECT RAISE(ABORT, 'override_audit_log is append-only'); END;
CREATE TRIGGER override_audit_no_delete BEFORE DELETE ON override_audit_log
BEGIN SELECT RAISE(ABORT, 'override_audit_log is append-only'); END;
PRAGMA user_version = 15;
"""

BUSINESS_V16_SQL = r"""
ALTER TABLE document_module_revisions ADD COLUMN editor_document_revision INTEGER
    CHECK (editor_document_revision IS NULL OR editor_document_revision >= 1);
ALTER TABLE assembly_version_members ADD COLUMN editor_document_revision INTEGER
    CHECK (editor_document_revision IS NULL OR editor_document_revision >= 1);
ALTER TABLE editor_documents ADD COLUMN risk_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(risk_json) AND json_type(risk_json) = 'array');
CREATE TABLE IF NOT EXISTS project_word_templates (
    project_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    blob_key TEXT NOT NULL,
    display_name TEXT NOT NULL,
    operator TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    request_digest TEXT NOT NULL CHECK (length(request_digest) = 64),
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, revision),
    UNIQUE (project_id, operator, operation_key),
    FOREIGN KEY (project_id) REFERENCES projects(project_id)
);
CREATE INDEX IF NOT EXISTS project_word_templates_current
    ON project_word_templates(project_id, revision DESC);
ALTER TABLE compliance_runs ADD COLUMN coverage_json TEXT NOT NULL DEFAULT '{}'
    CHECK (json_valid(coverage_json) AND json_type(coverage_json) = 'object');
ALTER TABLE compliance_runs ADD COLUMN group_counts_json TEXT NOT NULL DEFAULT '{}'
    CHECK (json_valid(group_counts_json) AND json_type(group_counts_json) = 'object');
ALTER TABLE compliance_runs ADD COLUMN coverage_state TEXT
    CHECK (coverage_state IS NULL OR coverage_state IN ('full','partial'));
ALTER TABLE compliance_findings ADD COLUMN report_group TEXT NOT NULL DEFAULT 'format_privacy'
    CHECK (report_group IN ('disqualify','score_risk','format_privacy','verified','unverified'));
ALTER TABLE compliance_findings ADD COLUMN probe_code TEXT;
ALTER TABLE compliance_findings ADD COLUMN evidence_refs_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(evidence_refs_json) AND json_type(evidence_refs_json) = 'array');
ALTER TABLE compliance_findings ADD COLUMN sort_rank INTEGER NOT NULL DEFAULT 0;
ALTER TABLE compliance_findings ADD COLUMN source_ordinal INTEGER NOT NULL DEFAULT 0 CHECK (source_ordinal >= 0);
CREATE INDEX IF NOT EXISTS compliance_findings_group_cursor
    ON compliance_findings(project_id,lot_id,report_id,report_revision,report_group,sort_rank,source_ordinal,finding_id,finding_revision);
CREATE TABLE IF NOT EXISTS review_run_slices (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    report_id TEXT NOT NULL,
    slice_key TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    kind TEXT NOT NULL CHECK (kind IN ('text','probe','semantic','visual','synthesize')),
    state TEXT NOT NULL CHECK (state IN ('planned','claimed','complete','retryable','unverified','split')),
    attempt INTEGER NOT NULL DEFAULT 0 CHECK (attempt >= 0),
    owner_epoch INTEGER NOT NULL DEFAULT 0 CHECK (owner_epoch >= 0),
    lease_until TEXT,
    descriptor_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(descriptor_json) AND json_type(descriptor_json) = 'object'),
    result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
    invocation_ids_json TEXT NOT NULL DEFAULT '[]'
        CHECK (json_valid(invocation_ids_json) AND json_type(invocation_ids_json) = 'array'),
    error_code TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, report_id, slice_key),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS review_run_slices_state
    ON review_run_slices(project_id,lot_id,report_id,state,ordinal);
CREATE TABLE IF NOT EXISTS review_work_items (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    report_id TEXT NOT NULL,
    input_digest TEXT NOT NULL,
    work_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('probe','semantic','visual')),
    ordinal INTEGER NOT NULL DEFAULT 0 CHECK (ordinal >= 0),
    descriptor_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(descriptor_json) AND json_type(descriptor_json) = 'object'),
    state TEXT NOT NULL CHECK (state IN ('planned','complete','retryable','unverified','split')),
    attempt INTEGER NOT NULL DEFAULT 0 CHECK (attempt >= 0),
    task_id TEXT,
    claim_epoch INTEGER NOT NULL DEFAULT 0 CHECK (claim_epoch >= 0),
    result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
    invocation_ids_json TEXT NOT NULL DEFAULT '[]'
        CHECK (json_valid(invocation_ids_json) AND json_type(invocation_ids_json) = 'array'),
    error_code TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, report_id, input_digest, work_key),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS review_work_items_state
    ON review_work_items(project_id,lot_id,report_id,input_digest,state,ordinal);
CREATE TABLE IF NOT EXISTS domain_backfill_v16 (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL,
    backfilled_at TEXT NOT NULL DEFAULT '2026-12-07T00:00:00Z',
    PRIMARY KEY(project_id,lot_id)
);
UPDATE deviation_imports SET domain='commercial'
WHERE domain='technical'
  AND NOT EXISTS (
    SELECT 1 FROM domain_backfill_v16 b
    WHERE b.project_id=deviation_imports.project_id AND b.lot_id=deviation_imports.lot_id
  )
  AND EXISTS (
    SELECT 1 FROM deviation_import_diffs d
    JOIN deviation_rows_v11 r ON r.project_id=d.project_id AND r.lot_id=d.lot_id
      AND r.row_id=d.row_id AND r.revision=(SELECT MAX(rr.revision) FROM deviation_rows_v11 rr
        WHERE rr.project_id=d.project_id AND rr.lot_id=d.lot_id AND rr.row_id=d.row_id)
    WHERE d.project_id=deviation_imports.project_id AND d.lot_id=deviation_imports.lot_id
      AND d.import_id=deviation_imports.import_id AND r.domain='commercial'
  )
  AND NOT EXISTS (
    SELECT 1 FROM deviation_import_diffs d
    LEFT JOIN deviation_rows_v11 r ON r.project_id=d.project_id AND r.lot_id=d.lot_id
      AND r.row_id=d.row_id AND r.revision=(SELECT MAX(rr.revision) FROM deviation_rows_v11 rr
        WHERE rr.project_id=d.project_id AND rr.lot_id=d.lot_id AND rr.row_id=d.row_id)
    WHERE d.project_id=deviation_imports.project_id AND d.lot_id=deviation_imports.lot_id
      AND d.import_id=deviation_imports.import_id
      AND (d.row_id IS NULL OR r.row_id IS NULL OR r.domain <> 'commercial')
  );
INSERT OR IGNORE INTO domain_backfill_v16(project_id,lot_id)
SELECT project_id,lot_id FROM lots;
PRAGMA user_version = 16;
"""


BUSINESS_V17_SQL = r"""
ALTER TABLE llm_invocation_logs ADD COLUMN cached_input_tokens INTEGER
    CHECK (cached_input_tokens IS NULL OR cached_input_tokens >= 0);
ALTER TABLE llm_invocation_logs ADD COLUMN cache_write_tokens INTEGER
    CHECK (cache_write_tokens IS NULL OR cache_write_tokens >= 0);
ALTER TABLE llm_invocation_logs ADD COLUMN cache_hit INTEGER NOT NULL DEFAULT 0
    CHECK (cache_hit IN (0, 1));
ALTER TABLE llm_invocation_logs ADD COLUMN origin_log_id TEXT;
CREATE TRIGGER IF NOT EXISTS llm_log_cache_origin_insert
BEFORE INSERT ON llm_invocation_logs
FOR EACH ROW WHEN (NEW.cache_hit = 1 AND NEW.origin_log_id IS NULL)
    OR (NEW.cache_hit = 0 AND NEW.origin_log_id IS NOT NULL)
BEGIN SELECT RAISE(ABORT, 'cache origin log id mismatch'); END;
ALTER TABLE copilot_sessions ADD COLUMN summary_text TEXT;
ALTER TABLE copilot_sessions ADD COLUMN summary_upto_seq INTEGER NOT NULL DEFAULT 0;
ALTER TABLE copilot_sessions ADD COLUMN last_chapter_sha256 TEXT;
ALTER TABLE copilot_sessions ADD COLUMN last_chapter_seq INTEGER NOT NULL DEFAULT 0;
ALTER TABLE copilot_messages ADD COLUMN prompt_text TEXT;
CREATE TABLE IF NOT EXISTS workbench_llm_result_cache (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    cache_namespace TEXT NOT NULL CHECK (cache_namespace IN ('tender_batch','review_slice','copilot_quick')),
    cache_key TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    thinking TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    prompt_override_sha12 TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL CHECK (json_valid(result_json) AND json_type(result_json) = 'object'),
    result_bytes INTEGER NOT NULL DEFAULT 0 CHECK (result_bytes >= 0),
    origin_log_id TEXT NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 0 CHECK (hit_count >= 0),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_hit_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, cache_namespace, cache_key),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS workbench_llm_result_cache_lru
    ON workbench_llm_result_cache(project_id, lot_id, last_hit_at ASC);
CREATE INDEX IF NOT EXISTS workbench_llm_result_cache_expiry
    ON workbench_llm_result_cache(project_id, lot_id, expires_at);
PRAGMA user_version = 17;
"""


REVIEW_QUOTE_CACHE_SQL = r"""CREATE TABLE IF NOT EXISTS review_quote_cache (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    report_id TEXT NOT NULL,
    finding_id TEXT NOT NULL,
    quote_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(quote_json)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, report_id, finding_id)
);
"""


BUSINESS_V18_SQL = r"""
CREATE TABLE IF NOT EXISTS tender_extraction_warnings (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    warning_id TEXT NOT NULL,
    baseline_revision INTEGER NOT NULL CHECK (baseline_revision >= 0),
    source_doc_id TEXT NOT NULL,
    source_version INTEGER NOT NULL DEFAULT 1,
    source_sha256 TEXT NOT NULL,
    warning_kind TEXT NOT NULL CHECK (warning_kind IN (
        'uncovered_unit', 'star_skipped', 'scanned_page_unocr',
        'corrupt_file_skipped', 'partial_resume_pending'
    )),
    importance_level TEXT NOT NULL DEFAULT 'normal' CHECK (importance_level IN (
        'star_disqualify', 'triangle_key', 'normal'
    )),
    unit_ref TEXT,
    chapter_path TEXT NOT NULL DEFAULT '',
    page_or_section TEXT NOT NULL DEFAULT '',
    cell_coords_json TEXT NOT NULL DEFAULT '{}',
    source_quote TEXT NOT NULL DEFAULT '',
    reason_code TEXT NOT NULL DEFAULT '',
    detail_message TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'included', 'dismissed')),
    created_req_id TEXT,
    resolved_by TEXT,
    resolution_note TEXT NOT NULL DEFAULT '',
    resolved_at TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, warning_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS tender_extraction_warnings_open_idx
    ON tender_extraction_warnings(project_id, lot_id, baseline_revision, state, importance_level);
CREATE TRIGGER IF NOT EXISTS tender_warning_no_rewrite
BEFORE UPDATE ON tender_extraction_warnings
FOR EACH ROW WHEN OLD.state <> 'open'
BEGIN
    SELECT RAISE(ABORT, 'tender warning resolution is append-only');
END;
CREATE TRIGGER IF NOT EXISTS tender_warning_no_delete
BEFORE DELETE ON tender_extraction_warnings
FOR EACH ROW WHEN OLD.state <> 'open'
BEGIN
    SELECT RAISE(ABORT, 'tender warning resolution is append-only');
END;
CREATE TRIGGER IF NOT EXISTS audit_logs_no_update
BEFORE UPDATE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'audit_logs is append-only');
END;
CREATE TRIGGER IF NOT EXISTS audit_logs_no_delete
BEFORE DELETE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'audit_logs is append-only');
END;
CREATE TABLE IF NOT EXISTS tender_ingest_checkpoints (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    source_doc_id TEXT NOT NULL,
    source_version INTEGER NOT NULL,
    source_sha256 TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('procurement', 'addendum')),
    state TEXT NOT NULL CHECK (state IN ('running', 'paused_resumable', 'completed', 'superseded')),
    total_batches INTEGER NOT NULL DEFAULT 0,
    completed_batches INTEGER NOT NULL DEFAULT 0,
    completed_batch_keys_json TEXT NOT NULL DEFAULT '[]',
    chapter_map_json TEXT NOT NULL DEFAULT '[]',
    timeline_json TEXT NOT NULL DEFAULT '{}',
    last_error_code TEXT,
    updated_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, checkpoint_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
ALTER TABLE workbench_llm_result_cache RENAME TO workbench_llm_result_cache_v17;
CREATE TABLE workbench_llm_result_cache (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    cache_namespace TEXT NOT NULL CHECK (cache_namespace IN ('tender_batch','review_slice','copilot_quick','visual_image')),
    cache_key TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    thinking TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    prompt_override_sha12 TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL CHECK (json_valid(result_json) AND json_type(result_json) = 'object'),
    result_bytes INTEGER NOT NULL DEFAULT 0 CHECK (result_bytes >= 0),
    origin_log_id TEXT NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 0 CHECK (hit_count >= 0),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_hit_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, cache_namespace, cache_key),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
INSERT INTO workbench_llm_result_cache(
    project_id, lot_id, cache_namespace, cache_key, provider_id, model_id, thinking,
    schema_version, prompt_version, prompt_override_sha12, result_json, result_bytes,
    origin_log_id, hit_count, created_at, expires_at, last_hit_at)
SELECT project_id, lot_id, cache_namespace, cache_key, provider_id, model_id, thinking,
    schema_version, prompt_version, prompt_override_sha12, result_json, result_bytes,
    origin_log_id, hit_count, created_at, expires_at, last_hit_at
FROM workbench_llm_result_cache_v17;
DROP TABLE workbench_llm_result_cache_v17;
CREATE INDEX IF NOT EXISTS workbench_llm_result_cache_lru
    ON workbench_llm_result_cache(project_id, lot_id, last_hit_at ASC);
CREATE INDEX IF NOT EXISTS workbench_llm_result_cache_expiry
    ON workbench_llm_result_cache(project_id, lot_id, expires_at);
PRAGMA user_version = 18;
"""

BUSINESS_V19_SQL = r"""
CREATE TABLE IF NOT EXISTS gap_questions (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    gap_id TEXT NOT NULL,
    dedup_key TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('vendor_evidence','commercial_commitment','deviation_strategy')),
    severity TEXT NOT NULL DEFAULT 'normal' CHECK (severity IN ('blocker','high','normal')),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','answered','deferred_placeholder','applied','superseded')),
    title TEXT NOT NULL,
    question TEXT NOT NULL,
    suggested_options_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(suggested_options_json)),
    req_id TEXT,
    module_id TEXT NOT NULL,
    block_id TEXT NOT NULL,
    target_snippet TEXT NOT NULL DEFAULT '',
    answer_text TEXT,
    structured_answer_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(structured_answer_json)),
    defer_reason TEXT,
    applied_document_revision INTEGER,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    created_by TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, gap_id),
    UNIQUE (project_id, lot_id, dedup_key),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS idx_gap_questions_scope_status
    ON gap_questions(project_id, lot_id, status, category);
CREATE INDEX IF NOT EXISTS idx_gap_questions_scope_module
    ON gap_questions(project_id, lot_id, module_id, block_id);
CREATE TABLE IF NOT EXISTS gap_decision_events (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    gap_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('created','synced','answered','deferred','applied','superseded')),
    actor_subject TEXT NOT NULL,
    actor_type TEXT NOT NULL CHECK (actor_type IN ('human','system','worker')),
    operation_key TEXT NOT NULL,
    before_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(before_json)),
    after_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(after_json)),
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, event_id),
    FOREIGN KEY (project_id, lot_id, gap_id)
        REFERENCES gap_questions(project_id, lot_id, gap_id)
);
CREATE INDEX IF NOT EXISTS idx_gap_decision_events_gap
    ON gap_decision_events(project_id, lot_id, gap_id, created_at);
CREATE TRIGGER IF NOT EXISTS gap_decision_events_no_update
BEFORE UPDATE ON gap_decision_events BEGIN
    SELECT RAISE(ABORT, 'gap_decision_events is append-only');
END;
CREATE TRIGGER IF NOT EXISTS gap_decision_events_no_delete
BEFORE DELETE ON gap_decision_events BEGIN
    SELECT RAISE(ABORT, 'gap_decision_events is append-only');
END;
PRAGMA user_version = 19;
"""

BUSINESS_V20_SQL = r"""
-- (A) v11_requirements: index only; columns exist since V14.
CREATE INDEX IF NOT EXISTS v11_requirements_group_kind
    ON v11_requirements(project_id, lot_id, is_current, product_group, material_kind);

-- (B) deviation rich spans / human lock / draft batch markers.
ALTER TABLE deviation_rows_v11 ADD COLUMN rich_spans_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(rich_spans_json) AND json_type(rich_spans_json) = 'array');
ALTER TABLE deviation_current ADD COLUMN rich_spans_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(rich_spans_json) AND json_type(rich_spans_json) = 'array');
ALTER TABLE deviation_current ADD COLUMN human_locked INTEGER NOT NULL DEFAULT 0
    CHECK (human_locked IN (0, 1));
ALTER TABLE deviation_current ADD COLUMN human_locked_at TEXT;
ALTER TABLE deviation_current ADD COLUMN human_locked_by TEXT;
ALTER TABLE deviation_current ADD COLUMN draft_batch_id TEXT;
CREATE INDEX IF NOT EXISTS deviation_current_locked
    ON deviation_current(project_id, lot_id, is_deleted, human_locked);

-- (C) deviation template specs (REQ-02).
CREATE TABLE IF NOT EXISTS deviation_template_specs (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    spec_id TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT 'technical' CHECK (domain IN ('technical', 'commercial', 'all')),
    source_doc_id TEXT,
    source_sha256 TEXT,
    chapter_path TEXT NOT NULL DEFAULT '',
    detection_mode TEXT NOT NULL CHECK (detection_mode IN ('docx_direct', 'vision_render', 'hybrid', 'default_fallback')),
    table_title TEXT NOT NULL DEFAULT '',
    column_count INTEGER NOT NULL CHECK (column_count >= 3 AND column_count <= 16),
    raw_headers_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(raw_headers_json)),
    columns_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(columns_json)),
    notes_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(notes_json)),
    sample_rows_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(sample_rows_json)),
    audit_log_id TEXT,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, spec_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS deviation_template_specs_active
    ON deviation_template_specs(project_id, lot_id, domain, is_active, updated_at);

-- (D) deviation draft checkpoints (REQ-02 --resume).
CREATE TABLE IF NOT EXISTS deviation_draft_checkpoints (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT 'technical' CHECK (domain IN ('technical', 'commercial', 'all')),
    status TEXT NOT NULL CHECK (status IN ('running', 'paused_timeout', 'paused_error', 'completed', 'superseded')),
    total_rows INTEGER NOT NULL DEFAULT 0 CHECK (total_rows >= 0),
    completed_rows INTEGER NOT NULL DEFAULT 0 CHECK (completed_rows >= 0),
    last_batch_index INTEGER NOT NULL DEFAULT 0 CHECK (last_batch_index >= 0),
    batch_size INTEGER NOT NULL DEFAULT 15 CHECK (batch_size > 0),
    completed_row_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(completed_row_ids_json)),
    failed_batches_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(failed_batches_json)),
    progress_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(progress_json)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, checkpoint_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS deviation_draft_checkpoints_latest
    ON deviation_draft_checkpoints(project_id, lot_id, domain, status, updated_at);

-- (E) tender intake anomalies (REQ-01 separated attachments / Envelope v2).
CREATE TABLE IF NOT EXISTS tender_intake_anomalies (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    anomaly_id TEXT NOT NULL,
    baseline_revision INTEGER NOT NULL CHECK (baseline_revision >= 0),
    source_doc_id TEXT,
    anomaly_code TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('blocking', 'warning', 'info')),
    summary TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(evidence_json)),
    recommended_action_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(recommended_action_json)),
    resolved_at TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, anomaly_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS tender_intake_anomalies_open
    ON tender_intake_anomalies(project_id, lot_id, baseline_revision, severity, resolved_at);

-- (F) project × bidder profile and layer-2 asset bindings (REQ-03).
CREATE TABLE IF NOT EXISTS project_bidder_profiles (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    bidder_name TEXT NOT NULL DEFAULT '',
    unified_credit_code TEXT NOT NULL DEFAULT '',
    legal_representative TEXT NOT NULL DEFAULT '',
    authorized_contact TEXT NOT NULL DEFAULT '',
    authorized_phone TEXT NOT NULL DEFAULT '',
    bid_deadline_iso TEXT,
    extra_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(extra_json)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE TABLE IF NOT EXISTS project_asset_bindings (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    binding_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    vendor_id TEXT,
    vendor_name TEXT NOT NULL,
    product_model TEXT NOT NULL,
    asset_type TEXT NOT NULL,
    product_group TEXT NOT NULL DEFAULT '',
    reuse_verdict TEXT NOT NULL CHECK (reuse_verdict IN (
        'reusable', 'clean_trace_then_reuse', 'must_reissue', 'missing_in_pool'
    )),
    validity_ok INTEGER NOT NULL DEFAULT 0 CHECK (validity_ok IN (0, 1)),
    model_match_ok INTEGER NOT NULL DEFAULT 0 CHECK (model_match_ok IN (0, 1)),
    trace_audit_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(trace_audit_json)),
    bound_by TEXT NOT NULL,
    bound_at TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (project_id, lot_id, binding_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS project_asset_bindings_uniq
    ON project_asset_bindings(project_id, lot_id, asset_id, product_group);
PRAGMA user_version = 20;
"""

BUSINESS_V21_SQL = r"""
PRAGMA foreign_keys = OFF;
-- (A) REQ-04 / REQ-07 editor and module inline placeholder + human lock fields.
ALTER TABLE editor_documents ADD COLUMN inline_placeholders_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(inline_placeholders_json) AND json_type(inline_placeholders_json) = 'array');
ALTER TABLE editor_documents ADD COLUMN human_locked_blocks_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(human_locked_blocks_json) AND json_type(human_locked_blocks_json) = 'array');
ALTER TABLE document_modules ADD COLUMN human_locked INTEGER NOT NULL DEFAULT 0
    CHECK (human_locked IN (0, 1));
ALTER TABLE document_modules ADD COLUMN human_locked_at TEXT;
ALTER TABLE document_modules ADD COLUMN human_locked_by TEXT;

-- (B) REQ-05 gap_questions v21: 4 categories + clustering metadata.
CREATE TABLE gap_questions_v21 (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    gap_id TEXT NOT NULL,
    dedup_key TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN (
        'product_model_selection', 'deviation_strategy', 'commercial_commitment', 'vendor_evidence'
    )),
    severity TEXT NOT NULL DEFAULT 'normal' CHECK (severity IN ('blocker', 'high', 'normal')),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
        'open', 'answered', 'deferred_placeholder', 'applied', 'superseded'
    )),
    product_group TEXT NOT NULL DEFAULT '',
    decision_topic TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    question TEXT NOT NULL,
    suggested_options_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(suggested_options_json)),
    recommended_default TEXT NOT NULL DEFAULT '',
    req_id TEXT,
    module_id TEXT NOT NULL,
    block_id TEXT NOT NULL,
    target_snippet TEXT NOT NULL DEFAULT '',
    cluster_member_refs_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(cluster_member_refs_json)),
    source_deviation_row_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(source_deviation_row_ids_json)),
    answer_text TEXT,
    structured_answer_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(structured_answer_json)),
    defer_reason TEXT,
    applied_document_revision INTEGER,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    created_by TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, gap_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
INSERT INTO gap_questions_v21 (
    project_id, lot_id, gap_id, dedup_key, category, severity, status,
    title, question, suggested_options_json, req_id, module_id, block_id,
    target_snippet, answer_text, structured_answer_json, defer_reason,
    applied_document_revision, version, created_by, updated_by, created_at, updated_at
)
SELECT
    project_id, lot_id, gap_id, dedup_key, category, severity, status,
    title, question, suggested_options_json, req_id, module_id, block_id,
    target_snippet, answer_text, structured_answer_json, defer_reason,
    applied_document_revision, version, created_by, updated_by, created_at, updated_at
FROM gap_questions;
DROP TABLE gap_questions;
ALTER TABLE gap_questions_v21 RENAME TO gap_questions;
CREATE UNIQUE INDEX IF NOT EXISTS gap_questions_dedup
    ON gap_questions(project_id, lot_id, dedup_key);
CREATE INDEX IF NOT EXISTS gap_questions_cluster
    ON gap_questions(project_id, lot_id, status, category, product_group);

-- (C) REQ-07 addendum impact cache.
CREATE TABLE IF NOT EXISTS tender_addendum_impacts (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    impact_id TEXT NOT NULL,
    addendum_doc_id TEXT NOT NULL,
    baseline_revision INTEGER NOT NULL CHECK (baseline_revision >= 0),
    affected_req_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(affected_req_ids_json)),
    affected_deviation_row_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(affected_deviation_row_ids_json)),
    affected_module_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(affected_module_ids_json)),
    locked_conflicts_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(locked_conflicts_json)),
    diff_summary_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(diff_summary_json)),
    applied_at TEXT,
    applied_by TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, impact_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS tender_addendum_impacts_doc
    ON tender_addendum_impacts(project_id, lot_id, addendum_doc_id, created_at);

-- (D) REQ-07 export version ledger.
CREATE TABLE IF NOT EXISTS artifact_export_versions (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    export_kind TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    last_version INTEGER NOT NULL DEFAULT 0 CHECK (last_version >= 0),
    last_path TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, export_kind, scope_key),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

-- (E) REQ-07 harvest two-phase plan.
CREATE TABLE IF NOT EXISTS project_harvest_plans (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'confirmed', 'rejected')),
    final_bid_path TEXT NOT NULL DEFAULT '',
    final_bid_sha256 TEXT,
    final_deviation_path TEXT NOT NULL DEFAULT '',
    final_deviation_sha256 TEXT,
    candidate_assets_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(candidate_assets_json)),
    style_rule_drafts_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(style_rule_drafts_json)),
    pii_scan_passed INTEGER NOT NULL DEFAULT 0 CHECK (pii_scan_passed IN (0, 1)),
    pii_findings_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(pii_findings_json)),
    commit_receipt_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(commit_receipt_json)),
    created_by TEXT NOT NULL,
    confirmed_by TEXT,
    confirmed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, plan_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS project_harvest_plans_status
    ON project_harvest_plans(project_id, lot_id, status, created_at);

-- (F) deviation_audit_events append-only table rebuild with new event types.
CREATE TABLE deviation_audit_events_v21 (
    project_id TEXT NOT NULL, lot_id TEXT NOT NULL, event_id TEXT NOT NULL,
    row_id TEXT, event_type TEXT NOT NULL CHECK (event_type IN (
        'row.create','row.readiness','row.unmerge','row.patch','row.delete','row.merge',
        'row.sync_vendor','row.import_edited','row.gap_apply')),
    payload_json TEXT NOT NULL, operator TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, event_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
INSERT INTO deviation_audit_events_v21(
    project_id, lot_id, event_id, row_id, event_type, payload_json, operator, created_at)
SELECT project_id, lot_id, event_id, row_id, event_type, payload_json, operator, created_at
FROM deviation_audit_events;
DROP TABLE deviation_audit_events;
ALTER TABLE deviation_audit_events_v21 RENAME TO deviation_audit_events;
CREATE TRIGGER IF NOT EXISTS deviation_audit_events_no_update
BEFORE UPDATE ON deviation_audit_events BEGIN
    SELECT RAISE(ABORT, 'deviation_audit_events is append-only');
END;
CREATE TRIGGER IF NOT EXISTS deviation_audit_events_no_delete
BEFORE DELETE ON deviation_audit_events BEGIN
    SELECT RAISE(ABORT, 'deviation_audit_events is append-only');
END;

-- (G) compliance_findings: allow visual_unverified_summary report kind.
CREATE TABLE compliance_findings_v21 (
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    report_id TEXT NOT NULL,
    report_revision INTEGER NOT NULL CHECK (report_revision > 0),
    finding_id TEXT NOT NULL,
    finding_revision INTEGER NOT NULL CHECK (finding_revision > 0),
    kind TEXT NOT NULL CHECK (kind IN ('disqualify','score_risk','consistency_gap','verified','visual_unverified_summary')),
    title TEXT NOT NULL,
    reason TEXT NOT NULL,
    next_step TEXT NOT NULL,
    tender_anchors_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(tender_anchors_json)),
    bid_anchors_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(bid_anchors_json)),
    disposition TEXT NOT NULL DEFAULT 'open' CHECK (disposition IN ('open','acknowledged','addressed','referred')),
    actions_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(actions_json)),
    technical_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(technical_json)),
    report_group TEXT NOT NULL DEFAULT 'format_privacy',
    probe_code TEXT,
    evidence_refs_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(evidence_refs_json)),
    sort_rank INTEGER NOT NULL DEFAULT 0,
    source_ordinal INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project_id, lot_id, report_id, finding_id, finding_revision),
    FOREIGN KEY (project_id, lot_id, report_id, report_revision)
        REFERENCES compliance_runs(project_id, lot_id, report_id, revision)
);
INSERT INTO compliance_findings_v21(
    project_id, lot_id, report_id, report_revision, finding_id, finding_revision,
    kind, title, reason, next_step, tender_anchors_json, bid_anchors_json,
    disposition, actions_json, technical_json, report_group, probe_code,
    evidence_refs_json, sort_rank, source_ordinal)
SELECT
    project_id, lot_id, report_id, report_revision, finding_id, finding_revision,
    kind, title, reason, next_step, tender_anchors_json, bid_anchors_json,
    disposition, actions_json, technical_json,
    COALESCE(report_group, 'format_privacy'), probe_code,
    COALESCE(evidence_refs_json, '[]'), COALESCE(sort_rank, 0), COALESCE(source_ordinal, 0)
FROM compliance_findings;
DROP TABLE compliance_findings;
ALTER TABLE compliance_findings_v21 RENAME TO compliance_findings;
CREATE INDEX IF NOT EXISTS compliance_findings_group_cursor
    ON compliance_findings(project_id, lot_id, report_id, report_revision, report_group, sort_rank, source_ordinal, finding_id, finding_revision);
PRAGMA user_version = 21;
"""


BUSINESS_V22_SQL = r"""
CREATE TABLE IF NOT EXISTS workspace_events (
    org_id TEXT NOT NULL DEFAULT 'default',
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    event_id TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN (
        'tender.updated','deviation.updated','draft.updated','vendor.updated',
        'gaps.updated','template.updated','style.updated','review.updated','human_lock.changed'
    )),
    module TEXT NOT NULL CHECK (module IN (
        'tender','deviation','draft','vendors','gaps','template','style','review'
    )),
    target_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(target_ids_json)),
    summary_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(summary_json)),
    actor_type TEXT NOT NULL CHECK (actor_type IN ('human','agent','service','worker')),
    actor_id TEXT NOT NULL,
    delegated_by TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, revision),
    UNIQUE (project_id, lot_id, event_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS workspace_events_org_rev
    ON workspace_events(org_id, project_id, lot_id, revision);
CREATE TRIGGER IF NOT EXISTS workspace_events_no_update
BEFORE UPDATE ON workspace_events BEGIN
    SELECT RAISE(ABORT, 'workspace_events is append-only');
END;
CREATE TRIGGER IF NOT EXISTS workspace_events_no_delete
BEFORE DELETE ON workspace_events BEGIN
    SELECT RAISE(ABORT, 'workspace_events is append-only');
END;

CREATE TABLE IF NOT EXISTS rubric_audit_runs (
    org_id TEXT NOT NULL DEFAULT 'default',
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    audit_id TEXT NOT NULL,
    module_id TEXT NOT NULL,
    document_revision INTEGER NOT NULL CHECK (document_revision >= 0),
    round_no INTEGER NOT NULL CHECK (round_no >= 1 AND round_no <= 2),
    max_rounds INTEGER NOT NULL DEFAULT 2 CHECK (max_rounds >= 1 AND max_rounds <= 2),
    quality_gate TEXT NOT NULL CHECK (quality_gate IN ('pass','warn','fail')),
    checklist_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(checklist_json)),
    invocation_log_id TEXT,
    circuit_breaker_tripped INTEGER NOT NULL DEFAULT 0 CHECK (circuit_breaker_tripped IN (0,1)),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, audit_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS rubric_audit_runs_mod
    ON rubric_audit_runs(org_id, project_id, lot_id, module_id, created_at);

CREATE TABLE IF NOT EXISTS template_packs (
    org_id TEXT NOT NULL DEFAULT 'default',
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    template_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('tender_statutory','company_layout')),
    name TEXT NOT NULL,
    file_path TEXT NOT NULL,
    file_sha256 TEXT NOT NULL CHECK (length(file_sha256) = 64),
    file_size INTEGER NOT NULL CHECK (file_size >= 0),
    detected_slots_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(detected_slots_json)),
    page_orientation TEXT NOT NULL DEFAULT 'portrait' CHECK (page_orientation IN ('portrait','landscape','mixed')),
    is_workspace_shared INTEGER NOT NULL DEFAULT 0 CHECK (is_workspace_shared IN (0,1)),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, template_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS template_mappings (
    org_id TEXT NOT NULL DEFAULT 'default',
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    mapping_id TEXT NOT NULL,
    module_id TEXT NOT NULL,
    template_id TEXT NOT NULL,
    template_kind TEXT NOT NULL CHECK (template_kind IN ('tender_statutory','company_layout')),
    slot_bindings_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(slot_bindings_json)),
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','confirmed')),
    human_locked INTEGER NOT NULL DEFAULT 0 CHECK (human_locked IN (0,1)),
    confirmed_by TEXT,
    confirmed_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, mapping_id),
    UNIQUE (project_id, lot_id, module_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id),
    FOREIGN KEY (project_id, lot_id, template_id) REFERENCES template_packs(project_id, lot_id, template_id)
);

CREATE TABLE IF NOT EXISTS chapter_docx_slots (
    org_id TEXT NOT NULL DEFAULT 'default',
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    module_id TEXT NOT NULL,
    slot_version INTEGER NOT NULL DEFAULT 1 CHECK (slot_version >= 1),
    file_path TEXT NOT NULL,
    file_sha256 TEXT NOT NULL CHECK (length(file_sha256) = 64),
    page_orientation TEXT NOT NULL DEFAULT 'portrait' CHECK (page_orientation IN ('portrait','landscape','mixed')),
    source_kind TEXT NOT NULL CHECK (source_kind IN ('generated','human_uploaded')),
    human_locked INTEGER NOT NULL DEFAULT 0 CHECK (human_locked IN (0,1)),
    locked_by TEXT,
    locked_at TEXT,
    validated_ok INTEGER NOT NULL DEFAULT 0 CHECK (validated_ok IN (0,1)),
    validator_engine TEXT NOT NULL DEFAULT 'builtin_ooxml',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, module_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);

CREATE TABLE IF NOT EXISTS fresh_review_runs (
    org_id TEXT NOT NULL DEFAULT 'default',
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    review_scope TEXT NOT NULL CHECK (review_scope IN ('chapter','full')),
    target_module_id TEXT NOT NULL DEFAULT '__ALL__',
    base_revision INTEGER NOT NULL DEFAULT 0 CHECK (base_revision >= 0),
    round_no INTEGER NOT NULL CHECK (round_no >= 1 AND round_no <= 2),
    max_rounds INTEGER NOT NULL DEFAULT 2 CHECK (max_rounds >= 1 AND max_rounds <= 2),
    context_isolation_verified INTEGER NOT NULL DEFAULT 1 CHECK (context_isolation_verified = 1),
    history_message_count INTEGER NOT NULL DEFAULT 0 CHECK (history_message_count = 0),
    model_slot TEXT NOT NULL,
    invocation_log_id TEXT,
    quality_gate TEXT NOT NULL CHECK (quality_gate IN ('pass','warn','fail')),
    findings_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(findings_json)),
    escalated_gap_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(escalated_gap_ids_json)),
    circuit_breaker_tripped INTEGER NOT NULL DEFAULT 0 CHECK (circuit_breaker_tripped IN (0,1)),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, run_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS fresh_review_runs_scope
    ON fresh_review_runs(org_id, project_id, lot_id, review_scope, target_module_id, created_at);

CREATE TABLE IF NOT EXISTS lot_style_bindings (
    org_id TEXT NOT NULL DEFAULT 'default',
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    layer TEXT NOT NULL CHECK (layer IN ('personal_base','industry_pack')),
    priority_rank INTEGER NOT NULL CHECK (priority_rank IN (2,3)),
    bound_by TEXT NOT NULL,
    bound_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lot_id, profile_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
PRAGMA user_version = 22;
"""


BUSINESS_V23_SQL = r"""
PRAGMA foreign_keys = OFF;
DROP TRIGGER IF EXISTS llm_invocation_logs_no_update;
DROP TRIGGER IF EXISTS llm_invocation_logs_no_delete;
DROP TRIGGER IF EXISTS llm_log_cache_origin_insert;
CREATE TABLE llm_invocation_logs_v23 (
    log_id TEXT PRIMARY KEY NOT NULL,
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    slot TEXT NOT NULL CHECK (slot IN (
        'main','fast','tender_parse','vendor_verify','deviation',
        'draft_rewrite','bid_review','fresh_review_full','copilot','ocr.vision'
    )),
    provider_id TEXT,
    model_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('ok','error','cancelled','fallback_explicit')),
    error_code TEXT,
    input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
    output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0),
    latency_ms INTEGER CHECK (latency_ms IS NULL OR latency_ms >= 0),
    created_at TEXT NOT NULL,
    trace_id TEXT,
    span_id TEXT,
    prompt_override_applied INTEGER NOT NULL DEFAULT 0,
    prompt_override_slot TEXT,
    prompt_override_sha12 TEXT,
    prompt_settings_revision INTEGER,
    reasoning_tokens INTEGER CHECK (reasoning_tokens IS NULL OR reasoning_tokens >= 0),
    task_id TEXT,
    task_call_kind TEXT,
    cached_input_tokens INTEGER CHECK (cached_input_tokens IS NULL OR cached_input_tokens >= 0),
    cache_write_tokens INTEGER CHECK (cache_write_tokens IS NULL OR cache_write_tokens >= 0),
    cache_hit INTEGER NOT NULL DEFAULT 0 CHECK (cache_hit IN (0, 1)),
    origin_log_id TEXT,
    CHECK ((status = 'ok' AND error_code IS NULL)
        OR (status IN ('error','cancelled','fallback_explicit') AND error_code IS NOT NULL)),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
INSERT INTO llm_invocation_logs_v23(log_id, project_id, lot_id, slot, provider_id, model_id, status, error_code, input_tokens, output_tokens, latency_ms, created_at, trace_id, span_id, prompt_override_applied, prompt_override_slot, prompt_override_sha12, prompt_settings_revision, reasoning_tokens, task_id, task_call_kind, cached_input_tokens, cache_write_tokens, cache_hit, origin_log_id)
SELECT log_id, project_id, lot_id, slot, provider_id, model_id, status, error_code, input_tokens, output_tokens, latency_ms, created_at, trace_id, span_id, prompt_override_applied, prompt_override_slot, prompt_override_sha12, prompt_settings_revision, reasoning_tokens, task_id, task_call_kind, cached_input_tokens, cache_write_tokens, cache_hit, origin_log_id FROM llm_invocation_logs;
DROP TABLE llm_invocation_logs;
ALTER TABLE llm_invocation_logs_v23 RENAME TO llm_invocation_logs;
CREATE INDEX IF NOT EXISTS llm_invocation_scope_time
    ON llm_invocation_logs(project_id, lot_id, created_at);
CREATE TRIGGER IF NOT EXISTS llm_invocation_logs_no_update
BEFORE UPDATE ON llm_invocation_logs
BEGIN SELECT RAISE(ABORT, 'llm_invocation_logs is append-only'); END;
CREATE TRIGGER IF NOT EXISTS llm_invocation_logs_no_delete
BEFORE DELETE ON llm_invocation_logs
BEGIN SELECT RAISE(ABORT, 'llm_invocation_logs is append-only'); END;
CREATE TRIGGER IF NOT EXISTS llm_log_cache_origin_insert
BEFORE INSERT ON llm_invocation_logs
FOR EACH ROW WHEN (NEW.cache_hit = 1 AND NEW.origin_log_id IS NULL)
    OR (NEW.cache_hit = 0 AND NEW.origin_log_id IS NOT NULL)
BEGIN SELECT RAISE(ABORT, 'cache origin log id mismatch'); END;
PRAGMA user_version = 23;
"""


BUSINESS_V24_SQL = r"""
CREATE TABLE IF NOT EXISTS agent_session_turns (
    org_id TEXT NOT NULL DEFAULT 'default',
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_no INTEGER NOT NULL CHECK (turn_no >= 1),
    turn_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    actor_subject TEXT NOT NULL,
    delegated_by TEXT,
    engine_id TEXT NOT NULL CHECK (engine_id IN ('builtin','acp')),
    status TEXT NOT NULL CHECK (status IN ('completed','cancelled','halted','failed')),
    prompt_text TEXT NOT NULL DEFAULT '',
    assistant_text TEXT NOT NULL DEFAULT '',
    events_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(events_json)),
    model_id TEXT,
    redacted INTEGER NOT NULL DEFAULT 1 CHECK (redacted IN (0,1)),
    created_at TEXT NOT NULL,
    PRIMARY KEY (org_id, project_id, lot_id, session_id, turn_no),
    UNIQUE (turn_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS agent_session_turns_scope
    ON agent_session_turns(org_id, project_id, lot_id, session_id, turn_no);

CREATE TABLE IF NOT EXISTS document_parse_artifacts (
    org_id TEXT NOT NULL DEFAULT 'default',
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    source_doc_id TEXT NOT NULL,
    source_version INTEGER NOT NULL CHECK (source_version >= 1),
    source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64),
    parser_policy TEXT NOT NULL DEFAULT '{}',
    evidence_index_path TEXT NOT NULL DEFAULT '',
    page_report_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(page_report_json)),
    page_count INTEGER NOT NULL DEFAULT 0 CHECK (page_count >= 0),
    degraded_page_count INTEGER NOT NULL DEFAULT 0 CHECK (degraded_page_count >= 0),
    created_at TEXT NOT NULL,
    PRIMARY KEY (org_id, project_id, lot_id, source_doc_id, source_version),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS document_parse_artifacts_scope
    ON document_parse_artifacts(org_id, project_id, lot_id, source_doc_id, created_at);

CREATE TABLE IF NOT EXISTS vendor_file_segments (
    org_id TEXT NOT NULL DEFAULT 'default',
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    file_id TEXT NOT NULL,
    file_revision INTEGER NOT NULL CHECK (file_revision >= 1),
    segment_id TEXT NOT NULL,
    vendor_id TEXT NOT NULL,
    start_page INTEGER NOT NULL CHECK (start_page >= 1),
    end_page INTEGER NOT NULL CHECK (end_page >= start_page),
    segment_kind TEXT NOT NULL CHECK (segment_kind IN (
        'cnas_cma_report','bom_config','official_brochure_whitepaper',
        'vendor_service_commitment','stamped_authorization','qualification_cert','other')),
    addressee_entity TEXT NOT NULL DEFAULT '',
    cert_no TEXT NOT NULL DEFAULT '',
    valid_until TEXT,
    eligibility_status TEXT NOT NULL DEFAULT 'eligible' CHECK (eligibility_status IN (
        'eligible','expired_excluded','third_party_conflict','duplicate_page')),
    authority_rank INTEGER NOT NULL DEFAULT 5 CHECK (authority_rank BETWEEN 1 AND 5),
    parser_engine TEXT NOT NULL DEFAULT '',
    raw_text TEXT NOT NULL DEFAULT '',
    table_html_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(table_html_json)),
    issuer_org TEXT NOT NULL DEFAULT '',
    seal_detected INTEGER NOT NULL DEFAULT 0 CHECK (seal_detected IN (0,1)),
    source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64),
    created_at TEXT NOT NULL,
    PRIMARY KEY (org_id, project_id, lot_id, file_id, file_revision, segment_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS vendor_file_segments_scope
    ON vendor_file_segments(org_id, project_id, lot_id, file_id, file_revision, eligibility_status);

CREATE TABLE IF NOT EXISTS vendor_structured_metrics (
    org_id TEXT NOT NULL DEFAULT 'default',
    project_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    metric_id TEXT NOT NULL,
    vendor_id TEXT NOT NULL,
    file_id TEXT NOT NULL,
    file_revision INTEGER NOT NULL CHECK (file_revision >= 1),
    segment_id TEXT NOT NULL,
    product_model TEXT NOT NULL DEFAULT '',
    metric_key TEXT NOT NULL,
    value_scope TEXT NOT NULL DEFAULT 'actual_configured' CHECK (value_scope IN (
        'actual_configured','max_supported','measured_test')),
    raw_value TEXT NOT NULL DEFAULT '',
    canonical_value REAL,
    canonical_unit TEXT NOT NULL DEFAULT '',
    unit_family TEXT NOT NULL DEFAULT '',
    comparator TEXT NOT NULL DEFAULT '',
    valid_until TEXT,
    authority_rank INTEGER NOT NULL DEFAULT 5 CHECK (authority_rank BETWEEN 1 AND 5),
    source_page INTEGER CHECK (source_page IS NULL OR source_page >= 1),
    bbox_json TEXT NOT NULL DEFAULT 'null' CHECK (json_valid(bbox_json)),
    element_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (org_id, project_id, lot_id, metric_id),
    FOREIGN KEY (project_id, lot_id) REFERENCES lots(project_id, lot_id)
);
CREATE INDEX IF NOT EXISTS vendor_structured_metrics_scope
    ON vendor_structured_metrics(org_id, project_id, lot_id, metric_key, value_scope);

PRAGMA user_version = 24;
"""


BUSINESS_V25_SQL = r"""
-- Schema V25: org_id tenancy on all SQLite business tables, audit envelope columns/triggers, queue fields.
ALTER TABLE addendum_changes ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE annotation_recognition_batches ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE artifact_export_versions ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE artifacts ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE assembly_edit_revisions ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE assembly_version_members ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE assembly_versions ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE assets ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE audit_logs ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE checkpoint_items ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE checkpoint_sources ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE checkpoints ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE chunk_embeddings ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE chunk_lex_terms ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE compliance_findings ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE compliance_runs ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE copilot_messages ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE copilot_sessions ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE dependency_edges ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE deviation_audit_events ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE deviation_current ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE deviation_draft_checkpoints ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE deviation_edit_batches ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE deviation_import_diffs ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE deviation_imports ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE deviation_rows ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE deviation_rows_v11 ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE deviation_template_specs ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE document_anchors ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE document_assist_targets ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE document_assists ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE document_block_versions ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE document_marks ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE document_module_revisions ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE document_modules ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE document_previews ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE domain_backfill_v16 ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE editor_documents ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE evidences ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE gap_decision_events ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE gap_questions ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE ledger_items ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE ledger_milestones ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE llm_invocation_logs ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE llm_invocation_outbox ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE lot_phase3_state ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE lot_workbench_state ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE lots ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE outline_cards ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE outline_media_attachments ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE outline_media_revision_members ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE outline_revision_members ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE override_audit_log ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE override_challenges ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE phase2b_finding_dispositions ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE phase2b_lot_state ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE phase2b_ocr_units ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE phase2b_review_findings ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE phase2b_review_inputs ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE phase2b_review_runs ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE phase2b_task_payloads ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE placeholders ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE project_asset_bindings ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE project_bidder_profiles ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE project_harvest_plans ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE project_word_templates ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE projects ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE quick_workspaces ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE reconciliation_reports ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE requirement_material_reviews ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE rerun_plan_items ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE rerun_plans ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE retrieval_index_generations ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE review_quote_cache ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE review_run_slices ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE review_work_items ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE rewrite_suggestions ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE section_cross_refs ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE session_turns ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE source_annotations ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE source_chunks ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE source_units ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE sources ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE stage_attempts ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE table_templates ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE task_events ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE task_work ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE tasks ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE tender_addenda_v12 ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE tender_addendum_change_details ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE tender_addendum_impacts ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE tender_chapter_map ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE tender_extraction_warnings ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE tender_ingest_checkpoints ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE tender_intake_anomalies ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE tender_preview_text_pages ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE tender_requirement_locators ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE tender_source_pairs ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE tender_timelines ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE uploads ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE v11_requirements ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE vendor_assignments_v11 ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE vendor_batches_v11 ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE vendor_common_assignment_overrides ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE vendor_files_v11 ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE vendor_intake_batches ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE vendor_intake_files ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE vendor_intake_requirement_links ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE vendor_parties ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE vendor_product_allocations ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE workbench_commands ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE workbench_impacts ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE workbench_llm_result_cache ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE workbench_resumes ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE workbench_task_events ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE workbench_task_input_parts ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE workbench_task_inputs ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE workbench_tasks ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE workbench_zone_locks ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE workflow_runs ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE working_document_state ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE audit_logs ADD COLUMN actor_id TEXT NOT NULL DEFAULT '';
ALTER TABLE audit_logs ADD COLUMN actor_type TEXT NOT NULL DEFAULT 'human';
ALTER TABLE audit_logs ADD COLUMN trace_id TEXT NOT NULL DEFAULT '';
ALTER TABLE audit_logs ADD COLUMN delegated_by TEXT;
ALTER TABLE override_audit_log ADD COLUMN actor_id TEXT NOT NULL DEFAULT '';
ALTER TABLE override_audit_log ADD COLUMN actor_type TEXT NOT NULL DEFAULT 'human';
ALTER TABLE override_audit_log ADD COLUMN delegated_by TEXT;
ALTER TABLE gap_decision_events ADD COLUMN actor_id TEXT NOT NULL DEFAULT '';
ALTER TABLE gap_decision_events ADD COLUMN trace_id TEXT NOT NULL DEFAULT '';
ALTER TABLE gap_decision_events ADD COLUMN delegated_by TEXT;
ALTER TABLE deviation_audit_events ADD COLUMN actor_id TEXT NOT NULL DEFAULT '';
ALTER TABLE deviation_audit_events ADD COLUMN actor_type TEXT NOT NULL DEFAULT 'human';
ALTER TABLE deviation_audit_events ADD COLUMN trace_id TEXT NOT NULL DEFAULT '';
ALTER TABLE deviation_audit_events ADD COLUMN delegated_by TEXT;
ALTER TABLE workbench_tasks ADD COLUMN payload_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(payload_json));
ALTER TABLE workbench_tasks ADD COLUMN owner_worker TEXT;
ALTER TABLE workbench_tasks ADD COLUMN lease_expires_at TEXT;
ALTER TABLE document_parse_artifacts ADD COLUMN owner_epoch INTEGER NOT NULL DEFAULT 0;
CREATE TRIGGER IF NOT EXISTS audit_logs_no_update BEFORE UPDATE ON audit_logs BEGIN SELECT RAISE(ABORT, 'audit_logs is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_logs_no_delete BEFORE DELETE ON audit_logs BEGIN SELECT RAISE(ABORT, 'audit_logs is append-only'); END;
CREATE TRIGGER IF NOT EXISTS override_audit_no_update BEFORE UPDATE ON override_audit_log BEGIN SELECT RAISE(ABORT, 'override_audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS override_audit_no_delete BEFORE DELETE ON override_audit_log BEGIN SELECT RAISE(ABORT, 'override_audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS gap_decision_events_no_update BEFORE UPDATE ON gap_decision_events BEGIN SELECT RAISE(ABORT, 'gap_decision_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS gap_decision_events_no_delete BEFORE DELETE ON gap_decision_events BEGIN SELECT RAISE(ABORT, 'gap_decision_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS deviation_audit_events_no_update BEFORE UPDATE ON deviation_audit_events BEGIN SELECT RAISE(ABORT, 'deviation_audit_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS deviation_audit_events_no_delete BEFORE DELETE ON deviation_audit_events BEGIN SELECT RAISE(ABORT, 'deviation_audit_events is append-only'); END;
PRAGMA user_version = 25;
"""
