"""Body-check upload and preview persistence (R-09 input)."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

from core.errors import InvalidInputError, NotFoundError
from core.models import ActorContext, Scope
from core.services.workbench.repository import (
    iso, json_dump, json_load, new_id, next_source_version, source_key,
)


_LOGGER = logging.getLogger(__name__)

# V1.4 REQ-02: the check-upload boundary accepts the legacy Office families
# that the parser can now digest through the offline LibreOffice sandbox.
CHECK_UPLOAD_SUFFIXES = frozenset({
    ".docx", ".docm", ".doc", ".wps", ".rtf",
    ".xlsx", ".xls", ".pdf", ".png", ".jpg", ".jpeg",
})


def review_upload_mime(filename: str) -> str:
    return {
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docm": "application/vnd.ms-word.document.macroEnabled.12",
        ".doc": "application/msword",
        ".wps": "application/vnd.ms-works",
        ".rtf": "application/rtf",
        ".pdf": "application/pdf",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xls": "application/vnd.ms-excel",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
    }.get(Path(filename).suffix.lower(), "")


def check_upload_suffix_supported(filename: str) -> bool:
    return Path(str(filename or "")).suffix.lower() in CHECK_UPLOAD_SUFFIXES


def _source_units_meta_column(conn: Any) -> bool:
    """``source_units.meta_json`` arrives with the V1.4 storage migration.

    SQLite uses ``PRAGMA``; PostgreSQL must use ``information_schema`` because a
    failed statement would abort the surrounding business transaction.
    """
    backend = type(conn).__module__.split(".", 1)[0]
    try:
        if backend in {"psycopg", "psycopg2"}:
            row = conn.execute(
                "SELECT 1 FROM information_schema.columns WHERE table_schema='gaw_business' "
                "AND table_name='source_units' AND column_name='meta_json'"
            ).fetchone()
            return row is not None
        rows = conn.execute("PRAGMA table_info(source_units)").fetchall()
    except Exception:
        return False
    return any(len(row) > 1 and str(row[1]) == "meta_json" for row in rows)



# The eight roles accepted by POST /workbench/check/uploads.  ``tender`` is
# stored as a procurement source; every other role is a reference source.
CHECK_UPLOAD_ROLES = frozenset({
    "tender", "technical", "business", "assembled",
    "commercial", "combined", "commitment_letter", "scan_evidence",
})


def proven_staged_check_upload(conn, scope: Scope, ref: Any, *, role: str,
                               media_type: str | None = None) -> bool:
    """Prove a check-upload source came from a completed ``review_ingest`` task.

    This is deliberately separate from ``ReviewService._proven_check_upload``
    (which guards Word sanitization and excludes procurement sources).  It
    still binds the exact project/lot, source_doc_id, version and SHA-256 to a
    completed receipt, and additionally requires ``ext_json.origin ==
    "review_check_upload"`` plus the role/source_kind mapping written by
    ``upload_check``.
    """
    if role not in CHECK_UPLOAD_ROLES:
        return False
    expected_kind = "procurement" if role == "tender" else "reference"
    source = conn.execute(
        "SELECT source_kind,ext_json,sha256,origin_label FROM sources "
        "WHERE project_id=? AND lot_id=? AND source_doc_id=? AND version=?",
        (scope.project_id, scope.lot_id, ref.source_doc_id, ref.version),
    ).fetchone()
    if (source is None or source["source_kind"] != expected_kind
            or source["sha256"] != ref.sha256):
        return False
    source_mime = review_upload_mime(str(source["origin_label"] or ""))
    if media_type is not None and (not source_mime or media_type != source_mime):
        return False
    ext = json_load(source["ext_json"], {}) or {}
    if (not isinstance(ext, dict)
            or ext.get("origin") != "review_check_upload"
            or ext.get("role") != role):
        return False
    receipts = conn.execute(
        "SELECT subject_id,result_json FROM workbench_tasks "
        "WHERE project_id=? AND lot_id=? AND kind='review_ingest' AND state='completed'",
        (scope.project_id, scope.lot_id),
    )
    for receipt in receipts:
        result = json_load(receipt["result_json"], {}) or {}
        if not isinstance(result, dict):
            continue
        recorded = result.get("source_ref")
        if (isinstance(recorded, dict)
                and recorded.get("source_doc_id") == ref.source_doc_id
                and type(recorded.get("version")) is int
                and recorded["version"] == ref.version
                and recorded.get("sha256") == ref.sha256
                and result.get("source_doc_id", ref.source_doc_id) == ref.source_doc_id
                and result.get("role", role) == role
                and (media_type is None
                     or result.get("media_type", source_mime) == media_type)
                and receipt["subject_id"] in {None, ref.source_doc_id}):
            return True
    return False


class CheckUploadMixin:
    core: Any
    artifacts: Any
    repo: Any
    review: Any

    def _preview(self, scope: Scope, actor: ActorContext, paths, conn, *, filename: str,
                 data: bytes, source_doc_id: str, source_sha256: str,
                 source_version: int, notice: dict[str, Any] | None) -> dict[str, Any] | None:
        try:
            import io
            from pathlib import Path
            from core.services.parsing.pdf_utils import PdfReader
            from core.services.lo_worker import render_docx_to_pdf

            suffix = Path(filename).suffix.lower()
            if suffix == ".pdf":
                pdf = data
            elif suffix in {".docx", ".docm"}:
                sanitized, _ = self.core.parser.sanitize_word_ooxml(data)
                pdf = render_docx_to_pdf(sanitized)
            elif suffix in {".doc", ".wps", ".rtf"}:
                from core.services.lo_worker import convert_legacy_office

                derived, derived_suffix = convert_legacy_office(data, suffix, timeout=90.0)
                if derived_suffix != ".docx":
                    return None
                sanitized, _ = self.core.parser.sanitize_word_ooxml(derived)
                pdf = render_docx_to_pdf(sanitized)
            else:
                return None
            artifact = self.artifacts.persist_bytes(
                scope, actor, paths, conn, pdf, name=f"{filename}.pdf",
                extension="pdf", media_type="application/pdf",
            )
            preview_id = new_id("PREVIEW")
            page_count = max(1, len(PdfReader(io.BytesIO(pdf)).pages))
            conn.execute(
                """INSERT INTO document_previews(
                       project_id,lot_id,preview_id,source_doc_id,source_version,original_sha256,
                       artifact_id,pdf_artifact_id,pdf_sha256,renderer_version,sanitizer_mode,
                       sanitizer_version,font_profile,preview_format_version,indexer_version,
                       page_count,notice_json,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, preview_id, source_doc_id, source_version, source_sha256,
                 None, artifact["artifact_id"], __import__("hashlib").sha256(pdf).hexdigest(),
                 "libreoffice-24.2", "strip_active", "v1.1", "default", "1.1", "v1.1",
                 page_count, json_dump(notice), actor.operator, iso()),
            )
            return {
                "preview_id": preview_id,
                "source_ref": {"source_doc_id": source_doc_id, "version": source_version, "sha256": source_sha256},
                "artifact_id": None,
                "content_url": f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/workbench/previews/{preview_id}/content",
                "page_count": page_count,
            }
        except Exception:
            return None

    def upload_check(self, scope: Scope, actor: ActorContext, *, filename: str, data: bytes,
                     role: str, operation_key: str,
                     limits: dict[str, int] | None = None) -> dict[str, Any]:
        request = {"filename": filename, "role": role,
                   "sha256": hashlib.sha256(data).hexdigest()}
        if not check_upload_suffix_supported(filename):
            raise InvalidInputError(
                "仅支持 Word、PDF、Excel、RTF/WPS 与图片格式", field="file")
        with self.repo.heavy(), self.repo.transaction(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "check.upload", operation_key, request)
            if previous:
                return previous
            effective_limits: dict[str, int] = (
                limits if limits is not None else self.core.settings.hard_limits()
            )
            large_limit = int(effective_limits["large_upload_bytes"])
            if len(data) > large_limit:
                raise InvalidInputError(
                    f"文件超过 {large_limit // (1024 * 1024)} MiB 上传上限，请拆分后再上传",
                    field="file")
            try:
                parsed = self.core.parser.parse(
                    filename, data, isolate=True, sanitize_active_content=True,
                    max_bytes=large_limit,
                    max_expanded_bytes=effective_limits["expanded_bytes"],
                )
            except ValueError as exc:
                raise InvalidInputError(f"文件无法安全读取：{exc}", field="file") from exc
            if any(issue.blocking for issue in parsed.issues):
                raise InvalidInputError("文件无法安全读取", field="file")
            source_doc_id = new_id("DOC")
            sha256 = hashlib.sha256(data).hexdigest()
            from core.storage.worldirs import write_work_bytes_atomic
            source_blob = f"check-{source_doc_id}.bin"
            write_work_bytes_atomic(paths, scope.lot_id, source_blob, data)
            source_key_value = source_key(filename)
            source_version, supersedes = next_source_version(conn, scope, source_key_value)
            conn.execute(
                """INSERT INTO sources(project_id,lot_id,source_doc_id,source_key,version,version_label,
                       source_kind,relative_path,origin_label,sha256,ingest_state,ext_json,
                       supersedes_source_doc_id,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, source_doc_id, source_key_value, source_version, "V1.1-check",
                 "procurement" if role == "tender" else "reference",
                 f"02_work/{source_blob}", filename, sha256,
                 "indexed", json_dump({"origin": "review_check_upload", "role": role,
                                       "sanitization_notice": parsed.sanitization_notice}),
                 supersedes, actor.operator, iso()),
            )
            meta_column = _source_units_meta_column(conn)
            for unit in parsed.units:
                search_text = unit.raw_text or f"{unit.page_or_section} 扫描页 {unit.meta.get('block_type', '')}"
                if meta_column:
                    conn.execute(
                        """INSERT INTO source_units(project_id,lot_id,source_doc_id,page_or_section,
                               ordinal,raw_text,search_text,meta_json)
                           VALUES(?,?,?,?,?,?,?,?)""",
                        (scope.project_id, scope.lot_id, source_doc_id, unit.page_or_section,
                         unit.ordinal, unit.raw_text, search_text, json_dump(unit.meta)),
                    )
                else:
                    conn.execute(
                        """INSERT INTO source_units(project_id,lot_id,source_doc_id,page_or_section,
                               ordinal,raw_text,search_text)
                           VALUES(?,?,?,?,?,?,?)""",
                        (scope.project_id, scope.lot_id, source_doc_id, unit.page_or_section,
                         unit.ordinal, unit.raw_text, search_text),
                    )
            notice = parsed.sanitization_notice
            preview = self._preview(
                scope, actor, paths, conn, filename=filename, data=data,
                source_doc_id=source_doc_id, source_sha256=sha256,
                source_version=source_version, notice=notice,
            )
            receipt = self.repo.create_task(
                conn, scope, actor, kind="review_ingest", zone_id=f"check:uploads:{role}",
                operation_key=operation_key, subject=("source", source_doc_id),
                result={"source_doc_id": source_doc_id,
                        "role": role, "media_type": review_upload_mime(filename),
                        "source_ref": {"source_doc_id": source_doc_id, "version": source_version, "sha256": sha256},
                        "preview_id": preview["preview_id"] if preview else None,
                        "preview": preview, "sanitization_notice": notice},
            )
            self.repo.remember(conn, scope, actor, "check.upload", operation_key, request, receipt, receipt["task_id"])
        try:
            from core.services.workbench.rag_sync import sync_workbench_rag_index
            sync_workbench_rag_index(
                self.repo, scope, actor, settings=self.core.settings,
                operation_id=f"check-upload:{operation_key}:rag", units_only=True,
            )
        except Exception as exc:
            _LOGGER.warning("check_upload_rag_hook_failed %s", type(exc).__name__)
        return receipt

    def upload_check_path(self, scope: Scope, actor: ActorContext, *, filename: str,
                          file_path: Any, size_bytes: int, sha256: str, role: str,
                          operation_key: str, limits: dict[str, int] | None = None) -> dict[str, Any]:
        """Path-streamed review_ingest upload: zero full-file bytes in memory for .docx."""
        from core.contracts.workflow import ParsedUnit
        from core.services.parser import parse_review_document_path
        from core.storage.worldirs import copy_work_file_atomic, write_work_bytes_atomic

        if not check_upload_suffix_supported(filename):
            raise InvalidInputError("仅支持 Word、PDF、Excel、RTF/WPS 与图片格式", field="file")
        suffix = Path(filename).suffix.lower()
        source_path = Path(file_path)
        if not source_path.is_file() or source_path.is_symlink():
            raise InvalidInputError("上传文件路径不安全或不存在", field="file")
        try:
            actual_size = source_path.stat().st_size
        except OSError as exc:
            raise InvalidInputError("上传文件不可读取", field="file") from exc
        if int(size_bytes) != actual_size:
            raise InvalidInputError("上传文件长度与接收快照不一致", code="UPLOAD_STORAGE_INTEGRITY_FAILED",
                                    field="file")
        effective_sha = str(sha256 or "")
        if len(effective_sha) != 64:
            raise InvalidInputError("上传文件摘要不合法", code="UPLOAD_STORAGE_INTEGRITY_FAILED",
                                    field="file")
        request = {"filename": filename, "role": role, "sha256": effective_sha}
        with self.repo.heavy(), self.repo.transaction(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "check.upload", operation_key, request)
            if previous:
                return previous
            effective_limits: dict[str, int] = (
                limits if limits is not None else self.core.settings.hard_limits()
            )
            large_limit = int(effective_limits["large_upload_bytes"])
            if actual_size > large_limit:
                raise InvalidInputError(
                    f"文件超过 {large_limit // (1024 * 1024)} MiB 上传上限，请拆分后再上传",
                    field="file")
            try:
                expanded_limit = int(effective_limits.get("expanded_bytes") or 0)
            except Exception:
                expanded_limit = 0
            if suffix == ".docx":
                try:
                    parsed_text, _clues = parse_review_document_path(
                        source_path, max_expanded_bytes=expanded_limit or None, suffix=suffix)
                except TypeError:
                    parsed_text, _clues = parse_review_document_path(source_path, suffix=suffix)
                except ValueError as exc:
                    raise InvalidInputError(f"文件无法安全读取：{exc}", field="file") from exc
                notice = None
                raw_chunks = [line for line in str(parsed_text or "").splitlines() if line.strip()]
                if not raw_chunks and str(parsed_text or "").strip():
                    raw_chunks = [str(parsed_text)]
                units = [ParsedUnit(page_or_section="1", raw_text=chunk, ordinal=index + 1, meta={})
                         for index, chunk in enumerate(raw_chunks)]
                source_sha = effective_sha
                source_doc_id = new_id("DOC")
                source_blob = f"check-{source_doc_id}.bin"
                copy_work_file_atomic(paths, scope.lot_id, source_path, source_blob)
                preview_data: bytes | None = None
                if actual_size <= 64 * 1024 * 1024:
                    preview_data = source_path.read_bytes()
            else:
                try:
                    raw_data = source_path.read_bytes()
                except OSError as exc:
                    raise InvalidInputError("文件无法安全读取", field="file") from exc
                try:
                    parsed = self.core.parser.parse(
                        filename, raw_data, isolate=True, sanitize_active_content=True,
                        max_bytes=large_limit,
                        max_expanded_bytes=effective_limits["expanded_bytes"],
                    )
                except ValueError as exc:
                    raise InvalidInputError(f"文件无法安全读取：{exc}", field="file") from exc
                if any(issue.blocking for issue in parsed.issues):
                    raise InvalidInputError("文件无法安全读取", field="file")
                units = list(parsed.units)
                notice = parsed.sanitization_notice
                source_sha = effective_sha
                source_doc_id = new_id("DOC")
                source_blob = f"check-{source_doc_id}.bin"
                write_work_bytes_atomic(paths, scope.lot_id, source_blob, raw_data)
                preview_data = raw_data if actual_size <= 64 * 1024 * 1024 else None
            source_key_value = source_key(filename)
            source_version, supersedes = next_source_version(conn, scope, source_key_value)
            conn.execute(
                """INSERT INTO sources(project_id,lot_id,source_doc_id,source_key,version,version_label,
                       source_kind,relative_path,origin_label,sha256,ingest_state,ext_json,
                       supersedes_source_doc_id,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, source_doc_id, source_key_value, source_version,
                 "V1.1-check", "procurement" if role == "tender" else "reference",
                 f"02_work/{source_blob}", filename, source_sha, "indexed",
                 json_dump({"origin": "review_check_upload", "role": role,
                            "sanitization_notice": notice}),
                 supersedes, actor.operator, iso()),
            )
            meta_column = _source_units_meta_column(conn)
            for unit in units:
                search_text = unit.raw_text or f"{unit.page_or_section} 扫描页 {unit.meta.get('block_type', '')}"
                if meta_column:
                    conn.execute(
                        """INSERT INTO source_units(project_id,lot_id,source_doc_id,page_or_section,
                               ordinal,raw_text,search_text,meta_json)
                           VALUES(?,?,?,?,?,?,?,?)""",
                        (scope.project_id, scope.lot_id, source_doc_id, unit.page_or_section,
                         unit.ordinal, unit.raw_text, search_text, json_dump(unit.meta)),
                    )
                else:
                    conn.execute(
                        """INSERT INTO source_units(project_id,lot_id,source_doc_id,page_or_section,
                               ordinal,raw_text,search_text)
                           VALUES(?,?,?,?,?,?,?)""",
                        (scope.project_id, scope.lot_id, source_doc_id, unit.page_or_section,
                         unit.ordinal, unit.raw_text, search_text),
                    )
            preview = None
            if preview_data is not None:
                preview = self._preview(
                    scope, actor, paths, conn, filename=filename, data=preview_data,
                    source_doc_id=source_doc_id, source_sha256=source_sha,
                    source_version=source_version, notice=notice,
                )
            receipt = self.repo.create_task(
                conn, scope, actor, kind="review_ingest", zone_id=f"check:uploads:{role}",
                operation_key=operation_key, subject=("source", source_doc_id),
                result={"source_doc_id": source_doc_id,
                        "role": role, "media_type": review_upload_mime(filename),
                        "source_ref": {"source_doc_id": source_doc_id, "version": source_version,
                                       "sha256": source_sha},
                        "preview_id": preview["preview_id"] if preview else None,
                        "preview": preview, "sanitization_notice": notice},
            )
            self.repo.remember(conn, scope, actor, "check.upload", operation_key, request, receipt,
                               receipt["task_id"])
        try:
            from core.services.workbench.rag_sync import sync_workbench_rag_index
            sync_workbench_rag_index(
                self.repo, scope, actor, settings=self.core.settings,
                operation_id=f"check-upload:{operation_key}:rag", units_only=True,
            )
        except Exception as exc:
            _LOGGER.warning("check_upload_rag_hook_failed %s", type(exc).__name__)
        return receipt

    def upload_check_batch(self, scope: Scope, actor: ActorContext, *,
                           files: list[tuple[str, bytes]], role: str, operation_key: str,
                           limits: dict[str, int] | None = None) -> dict[str, Any]:
        """Isolate corrupt files so one bad upload never rolls back the batch.

        ``files`` is a filename/bytes list in request order.  Every accepted
        file gets its own task receipt; corrupt or oversized files are returned
        as ``warnings`` with a human-readable Chinese reason and never fail the
        remaining files.
        """
        receipts: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        for index, (filename, data) in enumerate(files):
            try:
                receipts.append(self.upload_check(
                    scope, actor, filename=filename, data=data, role=role,
                    operation_key=f"{operation_key}:{index:02d}:{hashlib.sha256(data).hexdigest()[:12]}",
                    limits=limits,
                ))
            except (InvalidInputError, ValueError) as exc:
                reason = getattr(exc, "message", None) or str(exc) or "无法安全读取"
                _LOGGER.warning("check_upload_file_skipped %s", type(exc).__name__)
                warnings.append({
                    "code": "corrupt_file_skipped",
                    "filename": Path(str(filename)).name,
                    "reason": str(reason),
                    "message": f"「{Path(str(filename)).name}」无法安全读取，已跳过；同批其他文件已正常保存",
                    "sha256": hashlib.sha256(data).hexdigest(),
                })
        return {"receipts": receipts, "warnings": warnings,
                "accepted": len(receipts), "skipped": len(warnings)}

    def list_check_uploads(self, scope: Scope, actor: ActorContext) -> dict[str, Any]:
        """Return the latest proven, still-staged check upload per source_key."""
        from core.contracts.workbench import SourceRef
        from core.contracts.workbench_documents import CheckUploadList, CheckUploadView

        allowed_roles = CHECK_UPLOAD_ROLES
        with self.repo.open(scope, actor) as (_paths, conn, _repo):
            tasks = conn.execute(
                "SELECT task_id,result_json FROM workbench_tasks "
                "WHERE project_id=? AND lot_id=? AND kind='review_ingest' AND state='completed' "
                "ORDER BY created_at DESC",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            latest: dict[str, tuple[int, dict[str, Any]]] = {}
            for task in tasks:
                result = json_load(task["result_json"], {}) or {}
                if not isinstance(result, dict):
                    continue
                raw_ref = result.get("source_ref")
                if not isinstance(raw_ref, dict):
                    continue
                try:
                    ref = SourceRef.model_validate(raw_ref)
                except Exception:
                    continue
                source = conn.execute(
                    "SELECT source_key,sha256,origin_label,ext_json,created_at FROM sources "
                    "WHERE project_id=? AND lot_id=? AND source_doc_id=? AND version=?",
                    (scope.project_id, scope.lot_id, ref.source_doc_id, ref.version),
                ).fetchone()
                if source is None or str(source["sha256"]) != ref.sha256:
                    continue
                ext = json_load(source["ext_json"], {}) or {}
                if (not isinstance(ext, dict)
                        or ext.get("origin") != "review_check_upload"
                        or ext.get("staged") is False):
                    continue
                role = str(ext.get("role") or "")
                if role not in allowed_roles:
                    continue
                media_type = str(result.get("media_type")
                                 or review_upload_mime(str(source["origin_label"] or "")))
                if not proven_staged_check_upload(
                    conn, scope, ref, role=role, media_type=media_type,
                ):
                    continue
                skey = str(source["source_key"] or "")
                previous = latest.get(skey)
                if previous is not None and previous[0] >= ref.version:
                    continue
                latest[skey] = (ref.version, {
                    "source_ref": ref,
                    "role": role,
                    "filename": str(source["origin_label"] or ""),
                    "media_type": media_type,
                    "preview_id": result.get("preview_id") or None,
                    "task_id": task["task_id"],
                    "created_at": source["created_at"],
                })
            ordered = [item for _version, item in sorted(
                latest.values(),
                key=lambda pair: (str(pair[1]["created_at"]), pair[1]["source_ref"].source_doc_id),
                reverse=True,
            )][:50]
            return CheckUploadList(items=[CheckUploadView.model_validate(item)
                                          for item in ordered]).model_dump(mode="json")

    def delete_check_upload(self, scope: Scope, actor: ActorContext,
                            source_doc_id: str) -> dict[str, Any]:
        """Mark one proven check upload row as staged=false; never delete bytes."""
        from core.contracts.workbench import SourceRef
        from core.contracts.workbench_documents import CheckUploadDeleteView

        with self.repo.transaction(scope, actor) as (_paths, conn, repo):
            row = conn.execute(
                "SELECT version,sha256,origin_label,ext_json FROM sources "
                "WHERE project_id=? AND lot_id=? AND source_doc_id=? "
                "ORDER BY version DESC LIMIT 1",
                (scope.project_id, scope.lot_id, source_doc_id),
            ).fetchone()
            if row is None:
                raise NotFoundError("体检上传记录不存在", field="source_doc_id")
            ext = json_load(row["ext_json"], {}) or {}
            version = int(row["version"])
            ref = SourceRef(source_doc_id=source_doc_id, version=version,
                            sha256=str(row["sha256"]))
            role = str(ext.get("role") or "") if isinstance(ext, dict) else ""
            if (not isinstance(ext, dict)
                    or ext.get("staged") is False
                    or not proven_staged_check_upload(conn, scope, ref, role=role)):
                raise NotFoundError("体检上传记录不存在", field="source_doc_id")
            conn.execute(
                "UPDATE sources SET ext_json=? WHERE project_id=? AND lot_id=? "
                "AND source_doc_id=? AND version=?",
                (json_dump({**ext, "staged": False}),
                 scope.project_id, scope.lot_id, source_doc_id, version),
            )
            repo.append_audit(
                scope=scope,
                event_type="check_upload_discard",
                target_type="source",
                target_id=source_doc_id,
                operator=actor.operator,
                operation_key=f"check.discard:{source_doc_id}:{version}",
                request_digest=hashlib.sha256(
                    f"{scope.project_id}:{scope.lot_id}:{source_doc_id}:{version}".encode()
                ).hexdigest(),
                details={"version": version, "sha256": ref.sha256,
                         "action": "staged_false"},
            )
            return CheckUploadDeleteView(source_doc_id=source_doc_id,
                                         staged=False).model_dump(mode="json")
