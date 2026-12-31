"""Upload intent and parser-backed staging (Phase 2a)."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol

from core.errors import InvalidInputError, InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.contracts.workflow import ParseResult, UploadIntent, UploadView
from core.services.common import find_idempotent, load_repo, request_digest
from core.services.context_assembly import rebuild_scoped_index
from core.services.parser import SourceParser, UploadSizeError
from core.storage.db import parse_utc, transaction, utc_now
from core.storage.text import normalize_for_match
from core.storage.worldirs import write_work_bytes_atomic


class _DocumentLimitSettings(Protocol):
    def document_limits(self) -> dict[str, int]: ...


class UploadService:
    def __init__(
        self,
        projects_root: Path,
        parser: SourceParser | None = None,
        *,
        settings: _DocumentLimitSettings | None = None,
    ) -> None:
        self.projects_root = projects_root.resolve()
        self.parser = parser or SourceParser()
        self._settings = settings

    def create_intent(self, req: UploadIntent, actor: ActorContext) -> UploadView:
        paths, conn, repo = load_repo(self.projects_root, req.scope, actor)
        digest = request_digest(req.model_dump(mode="json"))
        try:
            existing = find_idempotent(
                repo,
                req.scope,
                event_type="upload_intent",
                operation_key=req.operation_key,
                actor=actor,
                digest=digest,
            )
            if existing is not None:
                details = json.loads(existing["details_json"])
                return self.get(req.scope, details["upload_id"], actor)
            upload_id = f"UPL-{uuid.uuid4().hex[:20]}"
            now = utc_now()
            with transaction(conn):
                conn.execute(
                    """INSERT INTO uploads(project_id,lot_id,upload_id,state,original_filename,
                           content_type,size_bytes,sha256,storage_key,source_doc_id,error_code,
                           created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        req.scope.project_id, req.scope.lot_id, upload_id, "intent",
                        req.original_filename, req.content_type, req.expected_size or 0,
                        None, None, None, None, now, now,
                    ),
                )
                repo.append_audit(
                    scope=req.scope, event_type="upload_intent", target_type="upload",
                    target_id=upload_id, operator=actor.operator,
                    operation_key=req.operation_key, request_digest=digest,
                    details={"upload_id": upload_id},
                )
            return self.get(req.scope, upload_id, actor)
        finally:
            conn.close()

    def ingest(
        self,
        scope: Scope,
        upload_id: str,
        data: bytes,
        actor: ActorContext,
        *,
        source_kind: str = "procurement",
        version_label: str = "上传版本",
        auto_index: bool = True,
        max_upload_bytes: int | None = None,
        max_expanded_bytes: int | None = None,
    ) -> tuple[UploadView, ParseResult]:
        """Stage a file using effective byte limits from the caller's request snapshot."""
        paths, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            row = conn.execute(
                "SELECT * FROM uploads WHERE project_id=? AND lot_id=? AND upload_id=?",
                (scope.project_id, scope.lot_id, upload_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"上传意图不存在: {upload_id}", field="upload_id")
            if row["state"] not in {"intent", "staged"}:
                raise InvalidStateError("上传意图状态不允许入库", field="upload_id")
            if source_kind not in {"procurement", "addendum", "response", "reference"}:
                raise InvalidInputError("source_kind 非法", field="source_kind")
            if self._settings is not None and (max_upload_bytes is None or max_expanded_bytes is None):
                limits = self._settings.document_limits()
                if max_upload_bytes is None:
                    max_upload_bytes = limits["upload_bytes"]
                if max_expanded_bytes is None:
                    max_expanded_bytes = limits["expanded_bytes"]
            try:
                parsed = self.parser.parse(
                    row["original_filename"], data, row["content_type"],
                    allow_external_hyperlinks=True,
                    max_bytes=max_upload_bytes,
                    max_expanded_bytes=max_expanded_bytes,
                )
            except UploadSizeError as exc:
                raise InvalidInputError(f"文件超过上限 {exc.limit} bytes", field="file") from None
            except ValueError:
                raise InvalidInputError("文件格式不受支持或内容不符合上传要求", field="file") from None
            suffix = Path(row["original_filename"]).suffix.lower()
            storage_key = f"incoming-{upload_id}{suffix}"
            blocking = next((issue for issue in parsed.issues if issue.blocking), None)
            if blocking is None:
                write_work_bytes_atomic(paths, scope.lot_id, storage_key, data)
            source_doc_id: str | None = None
            if blocking is None and auto_index and parsed.units:
                source_doc_id = f"DOC-UPL-{upload_id.upper().removeprefix('UPL-')}"
                try:
                    repo.get_source(scope, source_doc_id)
                except NotFoundError:
                    index_units = [
                        SimpleNamespace(
                            page_or_section=unit.page_or_section,
                            raw_text=unit.raw_text,
                            search_text=normalize_for_match(unit.raw_text),
                        )
                        for unit in parsed.units
                    ]
                    repo.insert_source(
                        scope=scope,
                        source_doc_id=source_doc_id,
                        source_key=f"upload-{upload_id}",
                        version=1,
                        version_label=version_label,
                        source_kind=source_kind,
                        relative_path=f"02_work/{scope.lot_id}/{storage_key}",
                        origin_label=row["original_filename"],
                        sha256=parsed.sha256,
                        ext_json={
                            "role": source_kind,
                            "upload_id": upload_id,
                            "content_type": parsed.content_type,
                        },
                        supersedes_source_doc_id=None,
                        operator=actor.operator,
                    )
                    repo.insert_units(scope, source_doc_id, index_units)
            with transaction(conn):
                conn.execute(
                    """UPDATE uploads SET state=?, size_bytes=?, sha256=?, storage_key=?,
                           source_doc_id=?, error_code=?, updated_at=?
                       WHERE project_id=? AND lot_id=? AND upload_id=?""",
                    (
                        "staged" if blocking is None else "failed",
                        len(data),
                        parsed.sha256,
                        storage_key,
                        source_doc_id,
                        blocking.code if blocking else None,
                        utc_now(),
                        scope.project_id,
                        scope.lot_id,
                        upload_id,
                    ),
                )
                repo.append_audit(
                    scope=scope, event_type="upload_staged", target_type="upload",
                    target_id=upload_id, operator=actor.operator,
                    details={
                        "upload_id": upload_id,
                        "sha256": parsed.sha256,
                        "size": len(data),
                        "source_doc_id": source_doc_id,
                    },
                )
            if auto_index and blocking is None and source_doc_id is not None:
                rebuild_scoped_index(
                    conn,
                    paths,
                    scope,
                    settings=self._settings,
                    operation_id=upload_id,
                    parser=self.parser,
                )
            return self.get(scope, upload_id, actor), parsed
        finally:
            conn.close()

    def get(self, scope: Scope, upload_id: str, actor: ActorContext) -> UploadView:
        paths, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            row = conn.execute(
                "SELECT * FROM uploads WHERE project_id=? AND lot_id=? AND upload_id=?",
                (scope.project_id, scope.lot_id, upload_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"上传意图不存在: {upload_id}", field="upload_id")
            return UploadView(
                scope=scope,
                upload_id=row["upload_id"],
                state=row["state"],
                original_filename=row["original_filename"],
                content_type=row["content_type"],
                size_bytes=int(row["size_bytes"]),
                sha256=row["sha256"],
                source_doc_id=row["source_doc_id"],
                error_code=row["error_code"],
                updated_at=parse_utc(row["updated_at"]),
            )
        finally:
            conn.close()
