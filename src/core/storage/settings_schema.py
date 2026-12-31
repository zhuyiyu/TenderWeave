"""Workspace settings schema, independent of project and checkpoint migrations."""

from __future__ import annotations

SCHEMA_VERSION = 5
PG_SCHEMA = "gaw_settings"


def settings_tables(*, postgres: bool) -> tuple[str, ...]:
    schema = f"{PG_SCHEMA}." if postgres else ""
    revision = "BIGINT" if postgres else "INTEGER"
    instant = "TIMESTAMPTZ" if postgres else "TEXT"
    json_type = "JSONB" if postgres else "TEXT"
    binary = "BYTEA" if postgres else "BLOB"
    boolean = "BOOLEAN" if postgres else "INTEGER CHECK (enabled IN (0, 1))"
    identity = "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY" if postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
    json_check = (lambda field: "") if postgres else (lambda field: f" CHECK (json_valid({field}))")
    json_kind = "jsonb_typeof" if postgres else "json_type"
    return (
        f"""CREATE TABLE IF NOT EXISTS {schema}settings_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            workspace_id TEXT NOT NULL CHECK (length(workspace_id) = 32),
            schema_version INTEGER NOT NULL CHECK (schema_version > 0),
            config_revision {revision} NOT NULL CHECK (config_revision >= 0),
            last_mutation_at {instant}
        )""",
        f"""CREATE TABLE IF NOT EXISTS {schema}settings_overrides (
            key TEXT PRIMARY KEY NOT NULL,
            value_json {json_type} NOT NULL{json_check('value_json')},
            updated_by TEXT NOT NULL,
            updated_at {instant} NOT NULL,
            updated_revision {revision} NOT NULL CHECK (updated_revision > 0)
        )""",
        f"""CREATE TABLE IF NOT EXISTS {schema}settings_providers (
            provider_id TEXT PRIMARY KEY NOT NULL CHECK (length(provider_id) = 36),
            preset TEXT NOT NULL CHECK (length(preset) > 0),
            created_by TEXT NOT NULL,
            created_at {instant} NOT NULL,
            created_revision {revision} NOT NULL CHECK (created_revision > 0),
            updated_by TEXT NOT NULL,
            updated_at {instant} NOT NULL,
            updated_revision {revision} NOT NULL CHECK (updated_revision >= created_revision)
        )""",
        f"""CREATE TABLE IF NOT EXISTS {schema}settings_models (
            provider_id TEXT NOT NULL,
            model_id TEXT NOT NULL CHECK (length(model_id) BETWEEN 1 AND 128),
            alias TEXT CHECK (length(alias) <= 64),
            enabled {boolean} NOT NULL,
            capabilities_json {json_type} NOT NULL{json_check('capabilities_json')}
                CHECK ({json_kind}(capabilities_json) = 'array'),
            origin TEXT NOT NULL CHECK (origin IN ('manual', 'fetched')),
            context_window INTEGER CHECK (context_window IS NULL OR context_window > 0),
            max_output_tokens INTEGER CHECK (max_output_tokens IS NULL OR max_output_tokens > 0),
            updated_revision {revision} NOT NULL CHECK (updated_revision > 0),
            PRIMARY KEY (provider_id, model_id)
        )""",
        f"""CREATE TABLE IF NOT EXISTS {schema}settings_credentials (
            owner_kind TEXT NOT NULL CHECK (owner_kind IN ('provider', 'docling', 'mineru')),
            owner_id TEXT NOT NULL CHECK (owner_kind NOT IN ('docling', 'mineru') OR owner_id = 'local'),
            credential_name TEXT NOT NULL CHECK (length(credential_name) > 0),
            envelope_version INTEGER NOT NULL CHECK (envelope_version > 0),
            key_id TEXT NOT NULL CHECK (length(key_id) > 0),
            nonce {binary} NOT NULL CHECK (length(nonce) = 12),
            ciphertext {binary} NOT NULL CHECK (length(ciphertext) >= 17),
            target TEXT NOT NULL CHECK (length(target) > 0),
            updated_revision {revision} NOT NULL CHECK (updated_revision > 0),
            PRIMARY KEY (owner_kind, owner_id, credential_name)
        )""",
        f"""CREATE TABLE IF NOT EXISTS {schema}settings_vision_consent (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            provider_id TEXT NOT NULL,
            target TEXT NOT NULL CHECK (length(target) > 0),
            model_id TEXT NOT NULL CHECK (length(model_id) BETWEEN 1 AND 128),
            notice_version TEXT NOT NULL CHECK (length(notice_version) > 0),
            granted_by TEXT NOT NULL,
            granted_at {instant} NOT NULL,
            granted_revision {revision} NOT NULL CHECK (granted_revision > 0)
        )""",
        f"""CREATE TABLE IF NOT EXISTS {schema}settings_review_visual_consent (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            provider_id TEXT NOT NULL,
            target TEXT NOT NULL CHECK (length(target) > 0),
            model_id TEXT NOT NULL CHECK (length(model_id) BETWEEN 1 AND 128),
            notice_version TEXT NOT NULL CHECK (length(notice_version) > 0),
            granted_by TEXT NOT NULL,
            granted_at {instant} NOT NULL,
            granted_revision {revision} NOT NULL CHECK (granted_revision > 0)
        )""",
        f"""CREATE TABLE IF NOT EXISTS {schema}settings_audit (
            audit_id {identity},
            event_type TEXT NOT NULL CHECK (event_type IN (
                'settings_updated', 'settings_provider_created', 'settings_provider_updated',
                'settings_provider_deleted', 'settings_reset', 'settings_ocr_consent_granted',
                'settings_ocr_consent_revoked'
            )),
            actor_id TEXT NOT NULL,
            occurred_at {instant} NOT NULL,
            config_revision {revision} NOT NULL CHECK (config_revision > 0),
            request_id TEXT NOT NULL,
            details_json {json_type} NOT NULL{json_check('details_json')}
                CHECK ({json_kind}(details_json) = 'object')
        )""",
        f"""CREATE TABLE IF NOT EXISTS {schema}llm_invocation_logs (
            log_id TEXT PRIMARY KEY NOT NULL,
            project_id TEXT,
            lot_id TEXT,
            slot TEXT NOT NULL CHECK (slot IN (
                'main','fast','tender_parse','vendor_verify','deviation',
                'draft_rewrite','bid_review','copilot'
            )),
            provider_id TEXT,
            model_id TEXT,
            status TEXT NOT NULL CHECK (status IN ('ok','error','cancelled','fallback_explicit')),
            error_code TEXT,
            input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
            output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0),
            latency_ms INTEGER CHECK (latency_ms IS NULL OR latency_ms >= 0),
            cached_input_tokens INTEGER CHECK (cached_input_tokens IS NULL OR cached_input_tokens >= 0),
            cache_write_tokens INTEGER CHECK (cache_write_tokens IS NULL OR cache_write_tokens >= 0),
            cache_hit {'BOOLEAN DEFAULT FALSE' if postgres else 'INTEGER NOT NULL DEFAULT 0 CHECK (cache_hit IN (0,1))'},
            reasoning_tokens INTEGER CHECK (reasoning_tokens IS NULL OR reasoning_tokens >= 0),
            created_at {instant} NOT NULL,
            CHECK ((status = 'ok' AND error_code IS NULL)
                OR (status IN ('error','cancelled','fallback_explicit') AND error_code IS NOT NULL))
        )""",
        f"""CREATE TABLE IF NOT EXISTS {schema}llm_latest_by_slot (
            slot TEXT PRIMARY KEY NOT NULL,
            log_id TEXT NOT NULL,
            provider_id TEXT,
            model_id TEXT,
            status TEXT NOT NULL,
            error_code TEXT,
            input_tokens INTEGER,
            output_tokens INTEGER,
            latency_ms INTEGER,
            cached_input_tokens INTEGER,
            cache_write_tokens INTEGER,
            cache_hit {'BOOLEAN DEFAULT FALSE' if postgres else 'INTEGER DEFAULT 0'},
            reasoning_tokens INTEGER,
            created_at {instant} NOT NULL
        )""",
    )


_TABLES = (
    "settings_state", "settings_overrides", "settings_providers", "settings_models",
    "settings_credentials", "settings_vision_consent", "settings_review_visual_consent",
    "settings_audit", "llm_invocation_logs", "llm_latest_by_slot",
)
_MUTABLE = ("settings_overrides", "settings_providers", "settings_models", "settings_vision_consent",
            "settings_review_visual_consent")
PG_MODE = "gaw.settings_mode"
PG_WORKSPACE = "gaw.settings_workspace_id"
CREDENTIAL_METADATA = (
    "owner_kind, owner_id, credential_name, envelope_version, key_id, target, updated_revision"
)


def postgres_settings_policy(owner_role: str, *, app_exists: bool) -> tuple[str, ...]:
    # owner_role is quoted by PostgreSQL in the migration connection.
    schema = PG_SCHEMA
    mode = f"pg_catalog.current_setting('{PG_MODE}', true)"
    workspace = f"pg_catalog.current_setting('{PG_WORKSPACE}', true)"
    bound = f"{workspace} = (SELECT workspace_id FROM {schema}.settings_state WHERE id = 1)"
    reads = f"{mode} IN ('read', 'runtime', 'probe', 'mutate')"
    credential_reads = f"{mode} IN ('runtime', 'probe', 'mutate')"
    mutation = f"{mode} = 'mutate' AND {bound}"
    statements = [f"REVOKE ALL ON SCHEMA {schema} FROM PUBLIC"]
    for table in _TABLES:
        qual = f"{schema}.{table}"
        statements.extend((
            f"ALTER TABLE {qual} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE {qual} FORCE ROW LEVEL SECURITY",
            f"REVOKE ALL ON {qual} FROM PUBLIC",
        ))

    def policy(table: str, name: str, rule: str) -> None:
        qual = f"{schema}.{table}"
        statements.extend((f"DROP POLICY IF EXISTS {name} ON {qual}", f"CREATE POLICY {name} ON {qual} {rule}"))

    policy("settings_state", "settings_read", f"FOR SELECT USING (id = 1 AND ({reads} OR {mode} = 'initialize'))")
    policy("settings_state", "settings_initialize", f"FOR INSERT TO {owner_role} WITH CHECK ({mode} = 'initialize')")
    policy("settings_state", "settings_update", f"FOR UPDATE USING ({mode} = 'mutate' AND workspace_id = {workspace})")
    for table in _MUTABLE:
        policy(table, "settings_read", f"FOR SELECT USING ({reads} AND {bound})")
        policy(table, "settings_mutate", f"FOR ALL USING ({mutation}) WITH CHECK ({mutation})")
    policy("settings_credentials", "settings_read", f"FOR SELECT USING ({credential_reads} AND {bound})")
    policy("settings_credentials", "settings_mutate", f"FOR ALL USING ({mutation}) WITH CHECK ({mutation})")
    # The owner-executed view sees the metadata under FORCE RLS. The runtime
    # role cannot query base ciphertext columns when the context is read.
    policy("settings_credentials", "settings_project", f"FOR SELECT TO {owner_role} USING ({mode} = 'read' AND {bound})")
    statements.extend((
        f"""CREATE OR REPLACE VIEW {schema}.settings_credential_metadata WITH (security_barrier = true) AS
            SELECT {CREDENTIAL_METADATA} FROM {schema}.settings_credentials
            WHERE {mode} = 'read' AND {bound}""",
        f"REVOKE ALL ON {schema}.settings_credential_metadata FROM PUBLIC",
        f"REVOKE ALL ON SEQUENCE {schema}.settings_audit_audit_id_seq FROM PUBLIC",
    ))
    policy("settings_audit", "settings_read", f"FOR SELECT USING ({mode} = 'read' AND {bound})")
    policy("settings_audit", "settings_insert", f"FOR INSERT WITH CHECK ({mutation})")
    policy("llm_invocation_logs", "llm_logs_read", f"FOR SELECT USING ({reads})")
    policy("llm_invocation_logs", "llm_logs_insert", f"FOR INSERT WITH CHECK ({mode} IN ('probe','mutate'))")
    policy("llm_latest_by_slot", "llm_latest_read", f"FOR SELECT USING ({reads})")
    policy("llm_latest_by_slot", "llm_latest_mutate", f"FOR ALL USING ({mode} = 'mutate') WITH CHECK ({mode} = 'mutate')")
    if app_exists:
        statements.extend((
            f"REVOKE ALL ON SCHEMA {schema} FROM gaw_app",
            f"GRANT USAGE ON SCHEMA {schema} TO gaw_app",
            f"REVOKE ALL ON SEQUENCE {schema}.settings_audit_audit_id_seq FROM gaw_app",
        ))
        for table in (*_TABLES, "settings_credential_metadata"):
            statements.append(f"REVOKE ALL ON {schema}.{table} FROM gaw_app")
        statements.extend((
            f"GRANT SELECT ON {schema}.settings_state, {schema}.settings_credential_metadata TO gaw_app",
            f"GRANT UPDATE (config_revision, last_mutation_at) ON {schema}.settings_state TO gaw_app",
            f"GRANT INSERT ON {schema}.settings_audit TO gaw_app",
            f"GRANT SELECT (audit_id, event_type, actor_id, occurred_at, config_revision, request_id) "
            f"ON {schema}.settings_audit TO gaw_app",
            f"GRANT SELECT, INSERT ON {schema}.llm_invocation_logs TO gaw_app",
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {schema}.llm_latest_by_slot TO gaw_app",
        ))
        for table in (*_MUTABLE, "settings_credentials"):
            statements.append(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {schema}.{table} TO gaw_app")
    return tuple(statements)
