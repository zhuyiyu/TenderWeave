"""Scoped artifact metadata, authorization and checksum-verified reads."""

from __future__ import annotations

import hashlib

from core.errors import InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.contracts.workflow import ArtifactView
from core.services.common import load_repo
from core.storage.db import ProjectPaths, parse_utc
from core.services.artifacts.gates import _internal_artifact_ids


class ArtifactCatalog:
    def authorize_read(self, scope: Scope, artifact_id: str, actor: ActorContext) -> None:
        self.access.authorize(actor, scope, "artifact.read")
        if self.access.allowed(actor, scope, "lot.mutate"):
            return
        _, conn, _ = load_repo(self.projects_root, scope, actor)
        try:
            restricted = artifact_id in _internal_artifact_ids(conn, scope)
        finally:
            conn.close()
        if restricted:
            self.access.authorize(actor, scope, "lot.mutate")

    def list_artifacts(self, scope: Scope, actor: ActorContext) -> list[ArtifactView]:
        if not self.access.allowed(actor, scope, "artifact.read"):
            return []
        can_read_internal = self.access.allowed(actor, scope, "lot.mutate")
        _, conn, _ = load_repo(self.projects_root, scope, actor)
        try:
            rows = conn.execute(
                """SELECT * FROM artifacts WHERE project_id=? AND lot_id=?
                   ORDER BY created_at DESC, rowid DESC""",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            internal_ids = set() if can_read_internal else _internal_artifact_ids(conn, scope)
            return [self._artifact_view(scope, row) for row in rows if row["artifact_id"] not in internal_ids]
        finally:
            conn.close()

    def get_artifact(self, scope: Scope, artifact_id: str, actor: ActorContext) -> ArtifactView:
        _, conn, _ = load_repo(self.projects_root, scope, actor)
        try:
            return self._get_artifact(conn, scope, artifact_id)
        finally:
            conn.close()

    def _get_artifact(self, conn, scope: Scope, artifact_id: str) -> ArtifactView:
        row = conn.execute(
            "SELECT * FROM artifacts WHERE project_id=? AND lot_id=? AND artifact_id=?",
            (scope.project_id, scope.lot_id, artifact_id),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"产物不存在: {artifact_id}", field="artifact_id")
        return self._artifact_view(scope, row)

    @staticmethod
    def _artifact_view(scope: Scope, row) -> ArtifactView:
        return ArtifactView(
            scope=scope,
            artifact_id=row["artifact_id"],
            state=row["state"],
            source_run_id=row["source_run_id"],
            source_revision=int(row["source_revision"]),
            pack_id=row["pack_id"],
            pack_version=row["pack_version"],
            sha256=row["sha256"],
            size_bytes=int(row["size_bytes"]),
            content_type=row["content_type"],
            storage_key=row["storage_key"],
            artifact_role=row["artifact_role"] if "artifact_role" in row.keys() else "document",
            export_group_id=row["export_group_id"] if "export_group_id" in row.keys() else None,
            created_at=parse_utc(row["created_at"]),
        )

    def read_artifact(self, scope: Scope, artifact_id: str, actor: ActorContext) -> bytes:
        view = self.get_artifact(scope, artifact_id, actor)
        if view.state != "completed":
            raise InvalidStateError("产物尚未完成", field="artifact_id")
        data = self.payloads.read(
            ProjectPaths.for_project(self.projects_root, scope.project_id),
            scope, actor.operator, artifact_id, view.storage_key,
        )
        if hashlib.sha256(data).hexdigest() != view.sha256:
            raise InvalidStateError("产物摘要与记录不一致", field="artifact_id")
        return data
