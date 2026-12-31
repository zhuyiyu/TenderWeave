"""Source registration and scoped retrieval."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.errors import InvalidInputError, InvalidStateError, SourceChangedError, map_os_error
from core.models import (
    ActorContext,
    RegisterSource,
    SourceHitPage,
    SourceSearch,
    SourceView,
)
from core.storage.db import transaction
from core.storage.lock import lot_lock
from core.storage.originals import OriginalsStore
from core.storage.repository import Repository
from core.storage.search import search_sources
from core.storage.text import split_units
from core.services.common import find_idempotent, load_repo, request_digest
from core.services.context_assembly import rebuild_scoped_index


class SourceService:
    def __init__(self, projects_root: Path, *, settings: Any | None = None) -> None:
        self.projects_root = projects_root.resolve()
        self.settings = settings

    def register_source(self, req: RegisterSource, actor: ActorContext) -> SourceView:
        paths, conn, repo = load_repo(self.projects_root, req.scope, actor)
        digest = request_digest(req.model_dump(mode="json"))
        try:
            existing = find_idempotent(
                repo,
                req.scope,
                event_type="source_registered",
                operation_key=req.operation_key,
                actor=actor,
                digest=digest,
            )
            if existing is not None:
                details = json.loads(existing["details_json"])
                return repo.source_view(req.scope, details["source_doc_id"])
            store = OriginalsStore(paths)
            normalized = store.normalize_relative_path(req.scope.lot_id, req.relative_path)
            try:
                result = store.read_original(req.scope.lot_id, normalized)
            except OSError as exc:
                raise map_os_error(exc, operation="读取登记原件", field="relative_path") from exc
            try:
                text = result.data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise InvalidInputError("Phase 1 仅登记固定 UTF-8 文本或结构化样本") from exc
            units = split_units(text)
            if not units:
                raise InvalidInputError("原件没有可索引文本", field="relative_path")
            current = repo.get_source(req.scope, req.source_doc_id) if self._exists(
                repo, req.scope, req.source_doc_id
            ) else None
            if current is not None:
                raise IdempotentDuplicate(req.source_doc_id)
            latest = repo.latest_source_for_key(req.scope, req.source_key)
            if latest is None and req.version != 1:
                raise InvalidStateError("新来源版本必须从 1 开始", field="version")
            if latest is not None:
                if req.version != latest["version"] + 1:
                    raise InvalidStateError(
                        f"来源新版本必须为 {latest['version'] + 1}", field="version"
                    )
            ext = dict(req.ext_json)
            ext.setdefault("role", req.source_kind)
            with lot_lock(paths, req.scope.lot_id):
                with transaction(conn):
                    repo.insert_source(
                        scope=req.scope,
                        source_doc_id=req.source_doc_id,
                        source_key=req.source_key,
                        version=req.version,
                        version_label=req.version_label,
                        source_kind=req.source_kind,
                        relative_path=normalized,
                        origin_label=req.origin_label,
                        sha256=result.sha256,
                        ext_json=ext,
                        supersedes_source_doc_id=latest["source_doc_id"] if latest else None,
                        operator=actor.operator,
                    )
                    repo.insert_units(req.scope, req.source_doc_id, units)
                    repo.append_audit(
                        scope=req.scope,
                        event_type="source_registered",
                        target_type="source",
                        target_id=req.source_doc_id,
                        operator=actor.operator,
                        operation_key=req.operation_key,
                        request_digest=digest,
                        details={
                            "source_doc_id": req.source_doc_id,
                            "version": req.version,
                            "sha256": result.sha256,
                            "unit_count": len(units),
                        },
                    )
                rebuild_scoped_index(
                    conn,
                    paths,
                    req.scope,
                    settings=self.settings,
                    operation_id=req.operation_key,
                )
            return repo.source_view(req.scope, req.source_doc_id)
        finally:
            conn.close()

    @staticmethod
    def _exists(repo: Repository, scope, source_doc_id: str) -> bool:
        try:
            repo.get_source(scope, source_doc_id)
            return True
        except Exception:
            return False

    def list_sources(
        self, scope: Scope, actor: ActorContext, *, include_history: bool = False
    ) -> list[SourceView]:
        paths, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            return [
                repo.source_view(scope, row["source_doc_id"])
                for row in repo.list_sources(scope, include_history=include_history)
            ]
        finally:
            conn.close()

    def source_units(
        self, scope: Scope, source_doc_id: str, actor: ActorContext
    ) -> list[dict]:
        paths, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            repo.get_source(scope, source_doc_id)
            return [
                {
                    "unit_id": int(row["unit_id"]),
                    "source_doc_id": row["source_doc_id"],
                    "page_or_section": row["page_or_section"],
                    "ordinal": int(row["ordinal"]),
                    "raw_text": row["raw_text"],
                }
                for row in repo.get_units(scope, source_doc_id)
            ]
        finally:
            conn.close()

    def search_sources(self, req: SourceSearch, actor: ActorContext) -> SourceHitPage:
        paths, conn, repo = load_repo(self.projects_root, req.scope, actor)
        try:
            return search_sources(
                conn,
                scope=req.scope,
                query=req.query,
                source_doc_id=req.source_doc_id,
                include_history=req.include_history,
                limit=req.limit,
                cursor=req.cursor,
            )
        finally:
            conn.close()

    def verify_source(self, req, actor: ActorContext) -> bool:
        paths, conn, repo = load_repo(self.projects_root, req.scope, actor)
        try:
            row = repo.get_source(req.scope, req.source_doc_id)
            store = OriginalsStore(paths)
            ok = store.verify_hash(req.scope.lot_id, row["relative_path"], row["sha256"])
            if not ok:
                raise SourceChangedError(f"原件 SHA-256 与登记值不一致: {req.source_doc_id}")
            return True
        finally:
            conn.close()


class IdempotentDuplicate(InvalidStateError):
    def __init__(self, source_doc_id: str) -> None:
        super().__init__(f"来源已存在: {source_doc_id}", field="source_doc_id")
