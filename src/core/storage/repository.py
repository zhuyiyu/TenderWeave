"""SQLite repositories.  All identifiers are parameterized; no SQL is built
from user-provided table/column names.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Iterable

from core.errors import (
    BusyError,
    IdempotencyConflictError,
    InvalidStateError,
    NotFoundError,
    ScopeDeniedError,
)
from core.models import (
    EvidenceView,
    LedgerItemView,
    RerunPlanItem,
    RerunPlanView,
    Scope,
    SourceView,
)
from core.storage.db import (
    ProjectPaths,
    new_audit_id,
    new_checkpoint_id,
    parse_utc,
    utc_now,
)


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def loads(value: str | None, default: Any = None) -> Any:
    if value is None:
        return default
    return json.loads(value)


class Repository:
    def __init__(self, paths: ProjectPaths, conn: sqlite3.Connection) -> None:
        self.paths = paths
        self._conn: sqlite3.Connection | None = conn

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            from core.storage.db import connect_project_db

            self._conn = connect_project_db(self.paths, "project.db", must_exist=True)
        return self._conn

    @conn.setter
    def conn(self, value: sqlite3.Connection) -> None:
        self._conn = value

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def reopen(self) -> None:
        _ = self.conn

    # ------------------------------------------------------------------
    # Project / lot

    def insert_project(
        self, *, project_id: str, name: str, operator: str, pack_id: str, pack_version: str
    ) -> None:
        self.conn.execute(
            "INSERT INTO projects(project_id,name,operator,pack_id,pack_version,created_at) VALUES(?,?,?,?,?,?)",
            (project_id, name, operator, pack_id, pack_version, utc_now()),
        )

    def get_project(self) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM projects LIMIT 1").fetchone()
        if row is None:
            raise NotFoundError("项目记录不存在")
        return row

    def insert_lot(self, project_id: str, lot_id: str, name: str, ext_json: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO lots(project_id,lot_id,name,ext_json) VALUES(?,?,?,?)",
            (project_id, lot_id, name, dumps(ext_json)),
        )

    def get_lot(self, scope: Scope) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM lots WHERE project_id=? AND lot_id=?",
            (scope.project_id, scope.lot_id),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"标包不存在: {scope.project_id}/{scope.lot_id}", field="lot_id")
        return row

    def list_lots(self, project_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM lots WHERE project_id=? ORDER BY lot_id", (project_id,)
        ).fetchall()

    # ------------------------------------------------------------------
    # Sources and units

    def insert_source(
        self,
        *,
        scope: Scope,
        source_doc_id: str,
        source_key: str,
        version: int,
        version_label: str,
        source_kind: str,
        relative_path: str,
        origin_label: str,
        sha256: str,
        ext_json: dict[str, Any],
        supersedes_source_doc_id: str | None,
        operator: str,
    ) -> None:
        self.conn.execute(
            """INSERT INTO sources(project_id,lot_id,source_doc_id,source_key,version,version_label,
                   source_kind,relative_path,origin_label,sha256,ingest_state,ext_json,
                   supersedes_source_doc_id,operator,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                scope.project_id,
                scope.lot_id,
                source_doc_id,
                source_key,
                version,
                version_label,
                source_kind,
                relative_path,
                origin_label,
                sha256,
                "indexed",
                dumps(ext_json),
                supersedes_source_doc_id,
                operator,
                utc_now(),
            ),
        )

    def insert_units(self, scope: Scope, source_doc_id: str, units: Iterable[Any]) -> int:
        count = 0
        for ordinal, unit in enumerate(units, start=1):
            self.conn.execute(
                """INSERT INTO source_units(project_id,lot_id,source_doc_id,page_or_section,
                       ordinal,raw_text,search_text) VALUES(?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    source_doc_id,
                    unit.page_or_section,
                    ordinal,
                    unit.raw_text,
                    unit.search_text,
                ),
            )
            count += 1
        return count

    def unit_count(self, source_doc_id: str, scope: Scope) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM source_units WHERE project_id=? AND lot_id=? AND source_doc_id=?",
            (scope.project_id, scope.lot_id, source_doc_id),
        ).fetchone()[0]

    def get_source(self, scope: Scope, source_doc_id: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=?",
            (scope.project_id, scope.lot_id, source_doc_id),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"资料不存在: {source_doc_id}", field="source_doc_id")
        return row

    def latest_source_for_key(self, scope: Scope, source_key: str) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_key=?
               ORDER BY version DESC LIMIT 1""",
            (scope.project_id, scope.lot_id, source_key),
        ).fetchone()

    def source_view(self, scope: Scope, source_doc_id: str) -> SourceView:
        row = self.get_source(scope, source_doc_id)
        return SourceView(
            project_id=row["project_id"],
            lot_id=row["lot_id"],
            source_doc_id=row["source_doc_id"],
            source_key=row["source_key"],
            version=row["version"],
            version_label=row["version_label"],
            source_kind=row["source_kind"],
            source_role=(
                "tender" if row["source_kind"] in {"procurement", "addendum"}
                else "bid" if row["source_kind"] == "response"
                else "reference"
            ),
            relative_path=row["relative_path"],
            origin_label=row["origin_label"],
            sha256=row["sha256"],
            ingest_state=row["ingest_state"],
            supersedes_source_doc_id=row["supersedes_source_doc_id"],
            unit_count=self.unit_count(source_doc_id, scope),
            ext_json=loads(row["ext_json"], {}),
            created_at=parse_utc(row["created_at"]),
        )

    def list_sources(self, scope: Scope, include_history: bool = False) -> list[sqlite3.Row]:
        sql = "SELECT * FROM sources WHERE project_id=? AND lot_id=?"
        if not include_history:
            sql += (
                " AND NOT EXISTS (SELECT 1 FROM sources s2 WHERE s2.project_id=sources.project_id"
                " AND s2.lot_id=sources.lot_id AND s2.supersedes_source_doc_id=sources.source_doc_id)"
            )
        sql += " ORDER BY source_key, version"
        return self.conn.execute(sql, (scope.project_id, scope.lot_id)).fetchall()

    def get_units(self, scope: Scope, source_doc_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT * FROM source_units WHERE project_id=? AND lot_id=? AND source_doc_id=?
               ORDER BY ordinal""",
            (scope.project_id, scope.lot_id, source_doc_id),
        ).fetchall()

    def get_unit_by_page(self, scope: Scope, source_doc_id: str, page: str) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT * FROM source_units WHERE project_id=? AND lot_id=? AND source_doc_id=?
               AND page_or_section=? ORDER BY ordinal LIMIT 1""",
            (scope.project_id, scope.lot_id, source_doc_id, page),
        ).fetchone()

    # ------------------------------------------------------------------
    # Evidence

    def insert_evidence(
        self,
        *,
        scope: Scope,
        evidence_id: str,
        source_doc_id: str,
        unit_id: int,
        source_quote: str,
        locator_json: dict[str, Any],
        operator: str,
    ) -> None:
        self.conn.execute(
            """INSERT INTO evidences(project_id,lot_id,evidence_id,source_doc_id,unit_id,source_quote,
                   locator_json,supersedes_evidence_id,operator,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                scope.project_id,
                scope.lot_id,
                evidence_id,
                source_doc_id,
                unit_id,
                source_quote,
                dumps(locator_json),
                None,
                operator,
                utc_now(),
            ),
        )

    def upsert_evidence(
        self,
        *,
        scope: Scope,
        evidence_id: str,
        source_doc_id: str,
        unit_id: int,
        source_quote: str,
        locator_json: dict[str, Any],
        operator: str,
    ) -> None:
        self.conn.execute(
            """INSERT INTO evidences(project_id,lot_id,evidence_id,source_doc_id,unit_id,source_quote,
                   locator_json,supersedes_evidence_id,operator,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(project_id,lot_id,evidence_id) DO UPDATE SET
                   source_doc_id=excluded.source_doc_id,
                   unit_id=excluded.unit_id,
                   source_quote=excluded.source_quote,
                   locator_json=excluded.locator_json,
                   operator=excluded.operator,
                   created_at=excluded.created_at""",
            (
                scope.project_id,
                scope.lot_id,
                evidence_id,
                source_doc_id,
                unit_id,
                source_quote,
                dumps(locator_json),
                None,
                operator,
                utc_now(),
            ),
        )

    def get_evidence(self, scope: Scope, evidence_id: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM evidences WHERE project_id=? AND lot_id=? AND evidence_id=?",
            (scope.project_id, scope.lot_id, evidence_id),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"证据不存在: {evidence_id}", field="evidence_id")
        return row

    def find_evidence(self, scope: Scope, evidence_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM evidences WHERE project_id=? AND lot_id=? AND evidence_id=?",
            (scope.project_id, scope.lot_id, evidence_id),
        ).fetchone()

    def evidence_view(self, scope: Scope, evidence_id: str) -> EvidenceView:
        row = self.get_evidence(scope, evidence_id)
        unit = self.conn.execute(
            "SELECT page_or_section FROM source_units WHERE unit_id=?", (row["unit_id"],)
        ).fetchone()
        source = self.get_source(scope, row["source_doc_id"])
        try:
            from core.storage.originals import OriginalsStore

            verified = OriginalsStore(self.paths).verify_hash(
                scope.lot_id, source["relative_path"], source["sha256"]
            )
        except Exception:
            verified = False
        return EvidenceView(
            project_id=row["project_id"],
            lot_id=row["lot_id"],
            evidence_id=row["evidence_id"],
            source_doc_id=row["source_doc_id"],
            unit_id=row["unit_id"],
            page_or_section=unit["page_or_section"] if unit else "",
            source_quote=row["source_quote"],
            sha256_verified=verified,
            locator_json=loads(row["locator_json"], {}),
            created_at=parse_utc(row["created_at"]),
        )

    def evidence_snapshot_at(
        self, scope: Scope, evidence_id: str, revision: int
    ) -> dict[str, Any] | None:
        """Historical evidence snapshot from the immutable ledger revision.

        The current `evidences` row is never used as a historical snapshot.
        """
        row = self.conn.execute(
            """SELECT * FROM ledger_items WHERE project_id=? AND lot_id=?
               AND item_id=? AND revision=? AND item_kind='evidence'""",
            (scope.project_id, scope.lot_id, evidence_id, revision),
        ).fetchone()
        if row is None:
            return None
        ext = loads(row["ext_json"], {})
        snapshot = ext.get("evidence_snapshot")
        return snapshot if isinstance(snapshot, dict) else None

    def evidence_binding_consistent(
        self,
        scope: Scope,
        evidence_id: str,
        revision: int,
        digest: str,
    ) -> bool:
        snapshot = self.evidence_snapshot_at(scope, evidence_id, revision)
        if snapshot is None:
            return False
        return canonical_digest(snapshot) == digest

    def list_evidences(self, scope: Scope) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM evidences WHERE project_id=? AND lot_id=? ORDER BY evidence_id",
            (scope.project_id, scope.lot_id),
        ).fetchall()

    # ------------------------------------------------------------------
    # Ledger

    def current_item(self, scope: Scope, item_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT * FROM ledger_items WHERE project_id=? AND lot_id=? AND item_id=?
               AND is_current=1""",
            (scope.project_id, scope.lot_id, item_id),
        ).fetchone()

    def current_items(self, scope: Scope, **filters: Any) -> list[sqlite3.Row]:
        sql = "SELECT * FROM ledger_items WHERE project_id=? AND lot_id=? AND is_current=1"
        params: list[Any] = [scope.project_id, scope.lot_id]
        for column in ("item_kind", "status", "stage"):
            value = filters.get(column)
            if value is not None:
                sql += f" AND {column}=?"
                params.append(value)
        if filters.get("item_ids"):
            ids = list(filters["item_ids"])
            sql += " AND item_id IN (" + ",".join("?" for _ in ids) + ")"
            params.extend(ids)
        sql += " ORDER BY stage, item_id"
        return self.conn.execute(sql, params).fetchall()

    def item_views(self, scope: Scope, rows: Iterable[sqlite3.Row]) -> list[LedgerItemView]:
        views = []
        for row in rows:
            ext = loads(row["ext_json"], {})
            views.append(
                LedgerItemView(
                    project_id=row["project_id"],
                    lot_id=row["lot_id"],
                    item_id=row["item_id"],
                    revision=row["revision"],
                    item_kind=row["item_kind"],
                    stage=row["stage"],
                    is_current=bool(row["is_current"]),
                    status=row["status"],
                    verification_status=ext.get("verification_status"),
                    source_doc_id=row["source_doc_id"],
                    source_unit_id=row["source_unit_id"],
                    evidence_id=row["evidence_id"],
                    operator=row["operator"],
                    approver=row["approver"],
                    approved_at=parse_utc(row["approved_at"]),
                    pack_id=row["pack_id"],
                    pack_version=row["pack_version"],
                    body=loads(row["body_json"], {}),
                    ext=ext,
                    created_at=parse_utc(row["created_at"]),
                )
            )
        return views

    def add_item(
        self,
        *,
        scope: Scope,
        item_id: str,
        item_kind: str,
        stage: int,
        body: dict[str, Any],
        operator: str,
        pack_id: str,
        pack_version: str,
        status: str = "candidate",
        ext_json: dict[str, Any] | None = None,
        source_doc_id: str | None = None,
        source_unit_id: int | None = None,
        evidence_id: str | None = None,
    ) -> int:
        ext = dict(ext_json or {})
        ext.setdefault("verification_status", "ai_suggested")
        existing = self.conn.execute(
            """SELECT revision FROM ledger_items WHERE project_id=? AND lot_id=? AND item_id=?
               ORDER BY revision DESC LIMIT 1""",
            (scope.project_id, scope.lot_id, item_id),
        ).fetchone()
        revision = (existing["revision"] + 1) if existing else 1
        if existing:
            self.conn.execute(
                "UPDATE ledger_items SET is_current=0 WHERE project_id=? AND lot_id=? AND item_id=? AND is_current=1",
                (scope.project_id, scope.lot_id, item_id),
            )
        self.conn.execute(
            """INSERT INTO ledger_items(project_id,lot_id,item_id,revision,item_kind,stage,is_current,
                   status,source_doc_id,source_unit_id,evidence_id,operator,approver,approved_at,
                   pack_id,pack_version,body_json,ext_json,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                scope.project_id,
                scope.lot_id,
                item_id,
                revision,
                item_kind,
                stage,
                1,
                status,
                source_doc_id,
                source_unit_id,
                evidence_id,
                operator,
                None,
                None,
                pack_id,
                pack_version,
                dumps(body),
                dumps(ext),
                utc_now(),
            ),
        )
        return revision

    def update_current_item(
        self,
        *,
        scope: Scope,
        item_id: str,
        status: str | None = None,
        ext_patch: dict[str, Any] | None = None,
        source_doc_id: str | None = None,
        source_unit_id: int | None = None,
    ) -> sqlite3.Row:
        row = self.current_item(scope, item_id)
        if row is None:
            raise NotFoundError(f"台账条目不存在: {item_id}", field="item_id")
        fields: list[str] = []
        params: list[Any] = []
        if status is not None:
            fields.append("status=?")
            params.append(status)
        if source_doc_id is not None:
            fields.append("source_doc_id=?")
            params.append(source_doc_id)
        if source_unit_id is not None:
            fields.append("source_unit_id=?")
            params.append(source_unit_id)
        if ext_patch is not None:
            ext = loads(row["ext_json"], {})
            ext.update(ext_patch)
            fields.append("ext_json=?")
            params.append(dumps(ext))
        if fields:
            params.extend([scope.project_id, scope.lot_id, item_id, row["revision"]])
            self.conn.execute(
                "UPDATE ledger_items SET " + ",".join(fields)
                + " WHERE project_id=? AND lot_id=? AND item_id=? AND revision=?",
                params,
            )
        return self.current_item(scope, item_id)  # type: ignore[return-value]

    def approve_items(
        self,
        scope: Scope,
        checkpoint_id: str,
        approver: str,
        approved_at: str,
        verification_status: str = "verified_by_human",
    ) -> list[str]:
        rows = self.conn.execute(
            """SELECT ci.item_id, li.revision, li.ext_json FROM checkpoint_items ci
               JOIN ledger_items li ON li.project_id=ci.project_id AND li.lot_id=ci.lot_id
                    AND li.item_id=ci.item_id AND li.revision=ci.item_revision
               WHERE ci.project_id=? AND ci.lot_id=? AND ci.checkpoint_id=?""",
            (scope.project_id, scope.lot_id, checkpoint_id),
        ).fetchall()
        approved: list[str] = []
        for row in rows:
            ext = loads(row["ext_json"], {})
            ext["verification_status"] = verification_status
            self.conn.execute(
                """UPDATE ledger_items SET status='approved', approver=?, approved_at=?, ext_json=?
                   WHERE project_id=? AND lot_id=? AND item_id=? AND revision=?""",
                (
                    approver,
                    approved_at,
                    dumps(ext),
                    scope.project_id,
                    scope.lot_id,
                    row["item_id"],
                    row["revision"],
                ),
            )
            approved.append(row["item_id"])
        return approved

    def return_items(self, scope: Scope, checkpoint_id: str) -> list[str]:
        rows = self.conn.execute(
            """SELECT item_id, item_revision FROM checkpoint_items
               WHERE project_id=? AND lot_id=? AND checkpoint_id=?""",
            (scope.project_id, scope.lot_id, checkpoint_id),
        ).fetchall()
        for row in rows:
            self.conn.execute(
                """UPDATE ledger_items SET status='returned', approver=NULL, approved_at=NULL
                   WHERE project_id=? AND lot_id=? AND item_id=? AND revision=?""",
                (scope.project_id, scope.lot_id, row["item_id"], row["item_revision"]),
            )
        return [row["item_id"] for row in rows]

    def retire_item(self, scope: Scope, item_id: str) -> None:
        self.conn.execute(
            "UPDATE ledger_items SET status='retired' WHERE project_id=? AND lot_id=? AND item_id=? AND is_current=1",
            (scope.project_id, scope.lot_id, item_id),
        )

    def mark_stale(
        self, scope: Scope, item_id: str, *, reason: str, addendum_doc_id: str
    ) -> sqlite3.Row | None:
        row = self.current_item(scope, item_id)
        if row is None:
            return None
        ext = loads(row["ext_json"], {})
        ext["verification_status"] = "stale_needs_recheck"
        ext["stale_reason"] = reason
        ext["addendum_doc_id"] = addendum_doc_id
        ext.setdefault("previous_body", loads(row["body_json"], {}))
        self.conn.execute(
            """UPDATE ledger_items SET status='stale_needs_recheck', ext_json=?
               WHERE project_id=? AND lot_id=? AND item_id=? AND revision=?""",
            (dumps(ext), scope.project_id, scope.lot_id, item_id, row["revision"]),
        )
        # §11.2 four-state projection: invalidation follows the exact revision
        # and never erases the historical milestone rows.
        self.conn.execute(
            """UPDATE ledger_milestones SET state='stale'
               WHERE project_id=? AND lot_id=? AND item_id=? AND item_revision=?""",
            (scope.project_id, scope.lot_id, item_id, row["revision"]),
        )
        return self.current_item(scope, item_id)

    def add_edge(
        self,
        *,
        scope: Scope,
        prerequisite_item_id: str,
        prerequisite_revision: int,
        dependent_item_id: str,
        dependent_revision: int,
        relation: str,
    ) -> None:
        self.conn.execute(
            """INSERT OR IGNORE INTO dependency_edges(project_id,lot_id,prerequisite_item_id,
                   prerequisite_revision,dependent_item_id,dependent_revision,relation)
               VALUES(?,?,?,?,?,?,?)""",
            (
                scope.project_id,
                scope.lot_id,
                prerequisite_item_id,
                prerequisite_revision,
                dependent_item_id,
                dependent_revision,
                relation,
            ),
        )

    def dependent_current_ids(self, scope: Scope, prerequisite_item_id: str) -> list[str]:
        rows = self.conn.execute(
            """SELECT DISTINCT e.dependent_item_id FROM dependency_edges e
               JOIN ledger_items li ON li.project_id=e.project_id AND li.lot_id=e.lot_id
                    AND li.item_id=e.dependent_item_id AND li.revision=e.dependent_revision
               WHERE e.project_id=? AND e.lot_id=? AND e.prerequisite_item_id=?
                 AND li.is_current=1""",
            (scope.project_id, scope.lot_id, prerequisite_item_id),
        ).fetchall()
        return [row["dependent_item_id"] for row in rows]

    # ------------------------------------------------------------------
    # Workflow

    def insert_run(
        self,
        *,
        scope: Scope,
        run_id: str,
        plan_id: str | None,
        graph_version: str,
        pack_id: str,
        pack_version: str,
        operator: str,
        status: str = "queued",
        allow_supersede: bool = True,
    ) -> None:
        # A lot can only have one live run.  Ordinary start must not silently
        # supersede an active run; rerun/history callers opt in explicitly.
        superseded = self.conn.execute(
            """SELECT run_id FROM workflow_runs WHERE project_id=? AND lot_id=?
               AND status IN ('queued','running','waiting_review')""",
            (scope.project_id, scope.lot_id),
        ).fetchall()
        if superseded and not allow_supersede:
            raise InvalidStateError(
                "该标包已有运行中的工作流，请勿重复启动", field="run_id"
            )
        self.conn.execute(
            """UPDATE workflow_runs SET status='superseded'
               WHERE project_id=? AND lot_id=? AND status IN ('queued','running','waiting_review')""",
            (scope.project_id, scope.lot_id),
        )
        try:
            self.conn.execute(
                """INSERT INTO workflow_runs(project_id,lot_id,run_id,plan_id,graph_version,pack_id,
                       pack_version,operator,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    run_id,
                    plan_id,
                    graph_version,
                    pack_id,
                    pack_version,
                    operator,
                    status,
                    utc_now(),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise BusyError(
                "该标包已有并发活动运行，请稍后重试", field="run_id"
            ) from exc
        for old in superseded:
            self.append_audit(
                scope=scope,
                event_type="workflow_superseded",
                target_type="workflow_run",
                target_id=old["run_id"],
                operator=operator,
                details={"superseded_by": run_id},
            )

    def get_run(self, scope: Scope, run_id: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM workflow_runs WHERE project_id=? AND lot_id=? AND run_id=?",
            (scope.project_id, scope.lot_id, run_id),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"工作流运行不存在: {run_id}", field="run_id")
        return row

    def latest_run(self, scope: Scope) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM workflow_runs WHERE project_id=? AND lot_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (scope.project_id, scope.lot_id),
        ).fetchone()

    def live_run(self, scope: Scope) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT * FROM workflow_runs WHERE project_id=? AND lot_id=?
               AND status IN ('queued','running','waiting_review') ORDER BY rowid DESC LIMIT 1""",
            (scope.project_id, scope.lot_id),
        ).fetchone()

    def update_run(self, scope: Scope, run_id: str, status: str) -> None:
        self.conn.execute(
            "UPDATE workflow_runs SET status=? WHERE project_id=? AND lot_id=? AND run_id=?",
            (status, scope.project_id, scope.lot_id, run_id),
        )

    def insert_attempt(
        self, *, scope: Scope, run_id: str, stage: int, attempt: int, input_digest: str
    ) -> None:
        self.conn.execute(
            """INSERT INTO stage_attempts(project_id,lot_id,run_id,stage,attempt,input_digest,committed_at)
               VALUES(?,?,?,?,?,?,?)""",
            (scope.project_id, scope.lot_id, run_id, stage, attempt, input_digest, utc_now()),
        )

    def get_attempt(self, scope: Scope, run_id: str, stage: int, attempt: int = 1) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT * FROM stage_attempts WHERE project_id=? AND lot_id=? AND run_id=?
               AND stage=? AND attempt=?""",
            (scope.project_id, scope.lot_id, run_id, stage, attempt),
        ).fetchone()

    def insert_checkpoint(
        self,
        *,
        scope: Scope,
        run_id: str,
        stage: int,
        attempt: int,
        scope_digest: str,
        operator: str,
        pack_id: str,
        pack_version: str,
        item_revisions: list[tuple[str, int]],
        source_doc_ids: list[str],
        summary: str = "",
        ext_json: dict[str, Any] | None = None,
    ) -> str:
        checkpoint_id = new_checkpoint_id(stage, run_id)
        self.conn.execute(
            """INSERT INTO checkpoints(project_id,lot_id,checkpoint_id,run_id,stage,attempt,revision,
                   scope_digest,interrupt_id,status,decision_id,action,reason,return_stage,operator,
                   approver,approved_at,decided_at,pack_id,pack_version,ext_json,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                scope.project_id,
                scope.lot_id,
                checkpoint_id,
                run_id,
                stage,
                attempt,
                1,
                scope_digest,
                None,
                "awaiting_interrupt",
                None,
                None,
                None,
                None,
                operator,
                None,
                None,
                None,
                pack_id,
                pack_version,
                dumps({"summary": summary, **(ext_json or {})}),
                utc_now(),
            ),
        )
        for item_id, revision in item_revisions:
            self.conn.execute(
                """INSERT INTO checkpoint_items(project_id,lot_id,checkpoint_id,item_id,item_revision)
                   VALUES(?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, checkpoint_id, item_id, revision),
            )
        for source_doc_id in sorted(set(source_doc_ids)):
            self.conn.execute(
                """INSERT OR IGNORE INTO checkpoint_sources(project_id,lot_id,checkpoint_id,source_doc_id)
                   VALUES(?,?,?,?)""",
                (scope.project_id, scope.lot_id, checkpoint_id, source_doc_id),
            )
        return checkpoint_id

    def get_checkpoint(self, scope: Scope, checkpoint_id: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM checkpoints WHERE project_id=? AND lot_id=? AND checkpoint_id=?",
            (scope.project_id, scope.lot_id, checkpoint_id),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"检查点不存在: {checkpoint_id}", field="checkpoint_id")
        return row

    def pending_checkpoint_for_run(self, scope: Scope, run_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT * FROM checkpoints WHERE project_id=? AND lot_id=? AND run_id=?
               AND status IN ('awaiting_interrupt','pending','decision_recorded')
               ORDER BY stage DESC LIMIT 1""",
            (scope.project_id, scope.lot_id, run_id),
        ).fetchone()

    def checkpoint_for_stage(self, scope: Scope, run_id: str, stage: int) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT * FROM checkpoints WHERE project_id=? AND lot_id=? AND run_id=? AND stage=?
               ORDER BY attempt DESC LIMIT 1""",
            (scope.project_id, scope.lot_id, run_id, stage),
        ).fetchone()

    def checkpoint_items(self, scope: Scope, checkpoint_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT li.* FROM checkpoint_items ci JOIN ledger_items li
               ON li.project_id=ci.project_id AND li.lot_id=ci.lot_id
               AND li.item_id=ci.item_id AND li.revision=ci.item_revision
               WHERE ci.project_id=? AND ci.lot_id=? AND ci.checkpoint_id=? ORDER BY li.item_id""",
            (scope.project_id, scope.lot_id, checkpoint_id),
        ).fetchall()

    def mark_checkpoint_pending(
        self, scope: Scope, checkpoint_id: str, interrupt_id: str
    ) -> None:
        row = self.get_checkpoint(scope, checkpoint_id)
        if row["status"] == "awaiting_interrupt":
            self.conn.execute(
                "UPDATE checkpoints SET status='pending', interrupt_id=? WHERE project_id=? AND lot_id=? AND checkpoint_id=?",
                (interrupt_id, scope.project_id, scope.lot_id, checkpoint_id),
            )
        elif row["status"] == "pending" and not row["interrupt_id"]:
            self.conn.execute(
                "UPDATE checkpoints SET interrupt_id=? WHERE project_id=? AND lot_id=? AND checkpoint_id=?",
                (interrupt_id, scope.project_id, scope.lot_id, checkpoint_id),
            )

    def record_decision(
        self,
        *,
        scope: Scope,
        checkpoint_id: str,
        expected_revision: int,
        action: str,
        decision_id: str,
        approver: str,
        reason: str = "",
        return_stage: int | None = None,
        ext_patch: dict[str, Any] | None = None,
    ) -> sqlite3.Row:
        row = self.get_checkpoint(scope, checkpoint_id)
        if row["status"] not in {"pending"}:
            raise InvalidStateError(
                f"检查点当前状态为 {row['status']}，不可提交决定", field="checkpoint_id"
            )
        if row["revision"] != expected_revision:
            raise InvalidStateError("检查点 revision 不匹配，请刷新后重试", field="expected_revision")
        if action == "return" and len(reason.strip()) < 2:
            raise InvalidStateError("退回必须填写明确原因", field="reason")
        now = utc_now()
        ext = loads(row["ext_json"], {})
        if ext_patch:
            ext.update(ext_patch)
        self.conn.execute(
            """UPDATE checkpoints SET status='decision_recorded', decision_id=?, action=?, reason=?,
                   return_stage=?, approver=?, decided_at=?, revision=revision+1, ext_json=?
               WHERE project_id=? AND lot_id=? AND checkpoint_id=? AND revision=?""",
            (
                decision_id,
                action,
                reason or None,
                return_stage,
                approver,
                now,
                dumps(ext),
                scope.project_id,
                scope.lot_id,
                checkpoint_id,
                expected_revision,
            ),
        )
        return self.get_checkpoint(scope, checkpoint_id)

    def apply_checkpoint_decision(
        self, *, scope: Scope, checkpoint_id: str, approver: str
    ) -> sqlite3.Row:
        row = self.get_checkpoint(scope, checkpoint_id)
        if row["status"] == "approved" or row["status"] == "returned":
            return row
        if row["status"] != "decision_recorded":
            raise InvalidStateError("检查点尚无已记录决定", field="checkpoint_id")
        if row["action"] == "approve":
            now = utc_now()
            self.conn.execute(
                "UPDATE checkpoints SET status='approved', approved_at=? WHERE project_id=? AND lot_id=? AND checkpoint_id=?",
                (now, scope.project_id, scope.lot_id, checkpoint_id),
            )
            self.approve_items(scope, checkpoint_id, approver, now)
        else:
            self.conn.execute(
                "UPDATE checkpoints SET status='returned' WHERE project_id=? AND lot_id=? AND checkpoint_id=?",
                (scope.project_id, scope.lot_id, checkpoint_id),
            )
            self.return_items(scope, checkpoint_id)
        return self.get_checkpoint(scope, checkpoint_id)

    # ------------------------------------------------------------------
    # Rerun plans

    def insert_plan(
        self,
        *,
        scope: Scope,
        plan_id: str,
        cause_source_doc_id: str | None,
        earliest_stage: int,
        operator: str,
        items: list[RerunPlanItem],
    ) -> None:
        self.conn.execute(
            """INSERT INTO rerun_plans(project_id,lot_id,plan_id,cause_source_doc_id,earliest_stage,
                   operator,created_at) VALUES(?,?,?,?,?,?,?)""",
            (
                scope.project_id,
                scope.lot_id,
                plan_id,
                cause_source_doc_id,
                earliest_stage,
                operator,
                utc_now(),
            ),
        )
        for item in items:
            self.conn.execute(
                """INSERT INTO rerun_plan_items(project_id,lot_id,plan_id,stage,item_id,
                       expected_revision,action) VALUES(?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    plan_id,
                    item.stage,
                    item.item_id,
                    item.expected_revision,
                    item.action,
                ),
            )

    def get_plan(self, scope: Scope, plan_id: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM rerun_plans WHERE project_id=? AND lot_id=? AND plan_id=?",
            (scope.project_id, scope.lot_id, plan_id),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"重跑计划不存在: {plan_id}", field="plan_id")
        return row

    def plan_items(self, scope: Scope, plan_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT * FROM rerun_plan_items WHERE project_id=? AND lot_id=? AND plan_id=?
               ORDER BY stage, item_id""",
            (scope.project_id, scope.lot_id, plan_id),
        ).fetchall()

    def plan_view(self, scope: Scope, plan_id: str) -> RerunPlanView:
        plan = self.get_plan(scope, plan_id)
        items = [
            RerunPlanItem(
                stage=row["stage"],
                item_id=row["item_id"],
                expected_revision=row["expected_revision"],
                action=row["action"],
            )
            for row in self.plan_items(scope, plan_id)
        ]
        return RerunPlanView(
            scope=scope,
            plan_id=plan_id,
            cause_source_doc_id=plan["cause_source_doc_id"] or "",
            earliest_stage=plan["earliest_stage"],
            affected=items,
            created_at=parse_utc(plan["created_at"]),
        )

    # ------------------------------------------------------------------
    # Audit / idempotency

    def append_audit(
        self,
        *,
        scope: Scope,
        event_type: str,
        target_type: str,
        target_id: str,
        operator: str,
        operation_key: str | None = None,
        request_digest: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        from core.models import ActorContext
        from core.security.audit_envelope import build_audit_envelope

        audit_env = build_audit_envelope(
            ActorContext(operator=operator, org_id=scope.org_id), scope=scope,
            request_id=operation_key,
        )
        self.conn.execute(
            """INSERT INTO audit_logs(project_id,lot_id,audit_id,event_type,target_type,target_id,
                   operator,operation_key,request_digest,details_json,occurred_at,
                   org_id,actor_id,actor_type,trace_id,delegated_by)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                scope.project_id,
                scope.lot_id,
                new_audit_id(),
                event_type,
                target_type,
                target_id,
                operator,
                operation_key,
                request_digest,
                dumps(details or {}),
                utc_now(),
                audit_env["org_id"], audit_env["actor_id"], audit_env["actor_type"],
                audit_env["trace_id"], audit_env["delegated_by"],
            ),
        )

    def find_operation(
        self, scope: Scope, *, event_type: str, operation_key: str, operator: str
    ) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT * FROM audit_logs WHERE project_id=? AND lot_id=? AND event_type=?
               AND operation_key=? AND operator=?""",
            (scope.project_id, scope.lot_id, event_type, operation_key, operator),
        ).fetchone()

    def approved_item_ids(self, scope: Scope) -> set[str]:
        """Current items whose exact revision is bound to a human checkpoint.

        The checkpoint itself may later become `stale_needs_recheck` because a
        different item in the same gate was affected; item-level approvals for
        untouched revisions remain valid (design §3.3 / D007).
        """
        rows = self.conn.execute(
            """SELECT DISTINCT li.item_id FROM ledger_items li
               JOIN checkpoint_items ci ON ci.project_id=li.project_id AND ci.lot_id=li.lot_id
                    AND ci.item_id=li.item_id AND ci.item_revision=li.revision
               WHERE li.project_id=? AND li.lot_id=? AND li.is_current=1
                 AND li.status='approved' AND li.approved_at IS NOT NULL""",
            (scope.project_id, scope.lot_id),
        ).fetchall()
        return {row["item_id"] for row in rows}

    def mark_checkpoints_stale_for_items(self, scope: Scope, item_ids: list[str]) -> int:
        if not item_ids:
            return 0
        placeholders = ",".join("?" for _ in item_ids)
        rows = self.conn.execute(
            f"""SELECT DISTINCT ci.checkpoint_id FROM checkpoint_items ci
                JOIN checkpoints c ON c.project_id=ci.project_id AND c.lot_id=ci.lot_id
                     AND c.checkpoint_id=ci.checkpoint_id
                WHERE ci.project_id=? AND ci.lot_id=? AND ci.item_id IN ({placeholders})
                  AND c.status IN ('awaiting_interrupt','pending','decision_recorded','approved')""",
            [scope.project_id, scope.lot_id, *item_ids],
        ).fetchall()
        for row in rows:
            self.conn.execute(
                "UPDATE checkpoints SET status='stale_needs_recheck' WHERE project_id=? AND lot_id=? AND checkpoint_id=?",
                (scope.project_id, scope.lot_id, row["checkpoint_id"]),
            )
        return len(rows)

    def checkpoint_source_ids(self, scope: Scope, checkpoint_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT source_doc_id FROM checkpoint_sources WHERE project_id=? AND lot_id=? AND checkpoint_id=?",
            (scope.project_id, scope.lot_id, checkpoint_id),
        ).fetchall()
        return [row["source_doc_id"] for row in rows]

    def audit_rows(self, scope: Scope) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM audit_logs WHERE project_id=? AND lot_id=? ORDER BY occurred_at, rowid",
            (scope.project_id, scope.lot_id),
        ).fetchall()


def canonical_digest(payload: Any) -> str:
    return hashlib.sha256(dumps(payload).encode("utf-8")).hexdigest()
