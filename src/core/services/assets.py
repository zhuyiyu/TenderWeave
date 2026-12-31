"""Project-scoped enterprise asset and qualification library (Phase 2a)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from core.errors import InvalidInputError, InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.contracts.workflow import AssetCreate, AssetView
from core.services.common import find_idempotent, load_repo, request_digest
from core.storage.db import parse_utc, transaction, utc_now


class AssetService:
    def __init__(self, projects_root: Path) -> None:
        self.projects_root = projects_root.resolve()

    def create_asset(self, req: AssetCreate, actor: ActorContext) -> AssetView:
        paths, conn, repo = load_repo(self.projects_root, req.scope, actor)
        digest = request_digest(req.model_dump(mode="json"))
        try:
            existing = find_idempotent(
                repo,
                req.scope,
                event_type="asset_upserted",
                operation_key=req.operation_key,
                actor=actor,
                digest=digest,
            )
            if existing is not None:
                details = json.loads(existing["details_json"])
                return self.get_asset(req.scope, details["asset_id"], actor)
            if req.source_doc_id:
                repo.get_source(req.scope, req.source_doc_id)
            asset_id = req.asset_id or f"AST-{uuid.uuid4().hex[:16]}"
            with transaction(conn):
                row = conn.execute(
                    "SELECT MAX(revision) AS revision FROM assets WHERE project_id=? AND lot_id=? AND asset_id=?",
                    (req.scope.project_id, req.scope.lot_id, asset_id),
                ).fetchone()
                revision = int(row["revision"] or 0) + 1
                now = utc_now()
                conn.execute(
                    """INSERT INTO assets(project_id,lot_id,asset_id,asset_type,name,version,
                           valid_from,valid_until,covered_models_json,source_doc_id,state,
                           ext_json,operator,created_at,updated_at,revision)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        req.scope.project_id,
                        req.scope.lot_id,
                        asset_id,
                        req.asset_type,
                        req.name,
                        req.version,
                        req.valid_from,
                        req.valid_until,
                        json.dumps(req.covered_models, ensure_ascii=False),
                        req.source_doc_id,
                        "candidate",
                        json.dumps(req.ext_json, ensure_ascii=False),
                        actor.operator,
                        now,
                        now,
                        revision,
                    ),
                )
                repo.append_audit(
                    scope=req.scope,
                    event_type="asset_upserted",
                    target_type="asset",
                    target_id=asset_id,
                    operator=actor.operator,
                    operation_key=req.operation_key,
                    request_digest=digest,
                    details={"asset_id": asset_id, "revision": revision},
                )
            return self.get_asset(req.scope, asset_id, actor)
        finally:
            conn.close()

    def get_asset(self, scope: Scope, asset_id: str, actor: ActorContext) -> AssetView:
        paths, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            row = conn.execute(
                """SELECT * FROM assets WHERE project_id=? AND lot_id=? AND asset_id=?
                   ORDER BY revision DESC LIMIT 1""",
                (scope.project_id, scope.lot_id, asset_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"素材不存在: {asset_id}", field="asset_id")
            return self._view(scope, row)
        finally:
            conn.close()

    def list_assets(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        asset_type: str | None = None,
        include_archived: bool = False,
    ) -> list[AssetView]:
        paths, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            sql = """SELECT a.* FROM assets a WHERE a.project_id=? AND a.lot_id=?
                     AND a.revision = (SELECT MAX(a2.revision) FROM assets a2
                         WHERE a2.project_id=a.project_id AND a2.lot_id=a.lot_id AND a2.asset_id=a.asset_id)"""
            params: list[object] = [scope.project_id, scope.lot_id]
            if asset_type:
                sql += " AND a.asset_type=?"
                params.append(asset_type)
            if not include_archived:
                sql += " AND a.state <> 'archived'"
            sql += " ORDER BY a.asset_type, a.name, a.asset_id"
            return [self._view(scope, row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def archive_asset(
        self, scope: Scope, asset_id: str, operation_key: str, actor: ActorContext
    ) -> AssetView:
        current = self.get_asset(scope, asset_id, actor)
        paths, conn, repo = load_repo(self.projects_root, scope, actor)
        digest = request_digest({"asset_id": asset_id, "operation_key": operation_key})
        try:
            existing = find_idempotent(
                repo, scope, event_type="asset_archived", operation_key=operation_key,
                actor=actor, digest=digest,
            )
            if existing is not None:
                return self.get_asset(scope, asset_id, actor)
            with transaction(conn):
                conn.execute(
                    """INSERT INTO assets(project_id,lot_id,asset_id,asset_type,name,version,
                           valid_from,valid_until,covered_models_json,source_doc_id,state,
                           ext_json,operator,created_at,updated_at,revision)
                       SELECT project_id,lot_id,asset_id,asset_type,name,version,valid_from,
                           valid_until,covered_models_json,source_doc_id,'archived',ext_json,
                           ?,?,?,? FROM assets WHERE project_id=? AND lot_id=? AND asset_id=?
                           ORDER BY revision DESC LIMIT 1""",
                    (
                        actor.operator,
                        utc_now(),
                        utc_now(),
                        current.revision + 1,
                        scope.project_id,
                        scope.lot_id,
                        asset_id,
                    ),
                )
                repo.append_audit(
                    scope=scope, event_type="asset_archived", target_type="asset",
                    target_id=asset_id, operator=actor.operator, operation_key=operation_key,
                    request_digest=digest, details={"asset_id": asset_id},
                )
            return self.get_asset(scope, asset_id, actor)
        finally:
            conn.close()

    @staticmethod
    def _view(scope: Scope, row) -> AssetView:
        return AssetView(
            scope=scope,
            asset_id=row["asset_id"],
            asset_type=row["asset_type"],
            name=row["name"],
            version=row["version"],
            valid_from=row["valid_from"],
            valid_until=row["valid_until"],
            covered_models=json.loads(row["covered_models_json"] or "[]"),
            source_doc_id=row["source_doc_id"],
            state=row["state"],
            revision=int(row["revision"]),
            updated_at=parse_utc(row["updated_at"]),
        )
