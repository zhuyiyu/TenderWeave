"""Check upload queueing and idempotent replay methods (S2.04)."""

from __future__ import annotations

import json
from typing import Any, cast

from core.errors import InvalidInputError
from core.models import ActorContext, Scope
from core.services.workbench.repository import iso, new_id


class _IdempotentReplay(Exception):
    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__("idempotent replay")
        self.payload = payload

class CheckQueueMixin:
    core: Any
    repo: Any

    def enqueue_check_upload(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        filename: str,
        data: bytes,
        role: str,
        operation_key: str,
        allow_rule_fallback: bool = False,
        limits: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        limits = cast(dict[str, int], limits or self.core.settings.document_limits() or {})
        from core.storage.worldirs import ensure_storage_quota, write_work_bytes_atomic
        import hashlib

        request = {
            "filename": filename,
            "role": role,
            "allow_rule_fallback": allow_rule_fallback,
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        blob = f"async-{new_id('BLOB')}.bin"
        paths = None
        try:
            with self.repo.transaction(scope, actor) as (paths, conn, _repo):
                previous = self.repo.idempotent(conn, scope, actor, "check.upload.async", operation_key, request)
                if previous:
                    return previous
                ensure_storage_quota(paths, scope.lot_id, len(data))
                write_work_bytes_atomic(paths, scope.lot_id, blob, data)
                receipt = self.repo.create_task(
                    conn,
                    scope,
                    actor,
                    kind="review_ingest",
                    zone_id=f"check:uploads:{role}",
                    operation_key=operation_key,
                    subject=None,
                    state="queued",
                )
                conn.execute(
                    """INSERT INTO workbench_task_inputs(project_id,lot_id,task_id,actor_subject,kind,
                           blob_id,blob_path,sha256,size_bytes,command_json,max_bytes,max_expanded_bytes,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        scope.project_id,
                        scope.lot_id,
                        receipt["task_id"],
                        actor.operator,
                        "review_ingest",
                        blob,
                        blob,
                        hashlib.sha256(data).hexdigest(),
                        len(data),
                        json.dumps({**request, "filename": filename, "role": role, "operation_key": operation_key}),
                        limits["large_upload_bytes"],
                        limits["expanded_bytes"],
                        __import__("core.services.workbench.repository", fromlist=["iso"]).iso(),
                    ),
                )
                self.repo.remember(
                    conn, scope, actor, "check.upload.async", operation_key, request, receipt, receipt["task_id"]
                )
                return receipt
        except BaseException:
            if paths is not None:
                try:
                    # Best-effort cleanup; unlink is safe only through the lot fd helper's directory.
                    import os
                    from core.storage.worldirs import open_work_lot_fds

                    with open_work_lot_fds(paths, scope.lot_id) as (_w, lot_fd):
                        os.unlink(blob, dir_fd=lot_fd)
                except Exception:
                    pass
            raise

    def enqueue_check_upload_path(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        filename: str,
        path: Any,
        role: str,
        operation_key: str,
        allow_rule_fallback: bool = False,
        limits: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Queue a large local check upload by streaming the source path in 1 MiB chunks."""
        import hashlib
        import os
        import stat as stat_module
        import tempfile
        import uuid
        from pathlib import Path as _Path
        from core.services.workbench.check_upload import check_upload_suffix_supported
        from core.storage.worldirs import ensure_storage_quota, open_work_lot_fds

        limits = cast(dict[str, int], limits or self.core.settings.document_limits() or {})
        if not check_upload_suffix_supported(filename):
            raise InvalidInputError("仅支持 Word、PDF、Excel、RTF/WPS 与图片格式", field="file")
        source_path = _Path(path)
        try:
            st = os.lstat(source_path)
        except OSError as exc:
            raise InvalidInputError("上传文件不存在或不可读取", field="file") from exc
        if stat_module.S_ISLNK(st.st_mode) or not stat_module.S_ISREG(st.st_mode):
            raise InvalidInputError("上传文件路径不安全", field="file")
        max_bytes = int(limits.get("large_upload_bytes") or 0)
        if max_bytes and int(st.st_size) > max_bytes:
            raise InvalidInputError(f"文件超过 {max_bytes // (1024 * 1024)} MiB 上传上限，请拆分后再上传", field="file")
        blob = f"async-{new_id('BLOB')}.bin"
        temp = f".upload-{uuid.uuid4().hex}.tmp"
        staging_path: _Path | None = None
        sha = hashlib.sha256()
        total = 0
        paths = None
        committed = False
        try:
            # Stage the stream in workspace .upload-staging (0700) in 1 MiB chunks.
            staging_root = _Path(self.core.projects_root) / ".upload-staging"
            if staging_root.is_symlink():
                raise InvalidInputError("上传暂存目录不允许符号链接", field="file")
            os.makedirs(staging_root, mode=0o700, exist_ok=True)
            os.chmod(staging_root, 0o700)
            stage_fd, stage_name = tempfile.mkstemp(prefix=".upload-", dir=str(staging_root))
            staging_path = _Path(stage_name)
            try:
                os.fchmod(stage_fd, 0o600)
                with open(source_path, "rb") as stream:
                    while True:
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if max_bytes and total > max_bytes:
                            raise InvalidInputError(
                                f"文件超过 {max_bytes // (1024 * 1024)} MiB 上传上限，请拆分后再上传", field="file"
                            )
                        sha.update(chunk)
                        offset = 0
                        while offset < len(chunk):
                            written = os.write(stage_fd, chunk[offset:])
                            if written <= 0:
                                raise OSError("upload staging made no progress")
                            offset += written
                os.fsync(stage_fd)
            finally:
                os.close(stage_fd)
            # Copy staged file to the trusted lot work directory in chunks.
            with self.repo.open(scope, actor) as (paths, _c, _r):
                ensure_storage_quota(paths, scope.lot_id, total)
                with open_work_lot_fds(paths, scope.lot_id) as (_work_fd, lot_fd):
                    fd = os.open(
                        temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=lot_fd
                    )
                    try:
                        with staging_path.open("rb") as staged:
                            while True:
                                chunk = staged.read(1024 * 1024)
                                if not chunk:
                                    break
                                offset = 0
                                while offset < len(chunk):
                                    written = os.write(fd, chunk[offset:])
                                    if written <= 0:
                                        raise OSError("upload copy made no progress")
                                    offset += written
                        os.fsync(fd)
                    finally:
                        os.close(fd)
            digest = sha.hexdigest()
            request = {"filename": filename, "role": role, "allow_rule_fallback": allow_rule_fallback, "sha256": digest}
            with self.repo.transaction(scope, actor) as (paths, conn, _repo):
                previous = self.repo.idempotent(conn, scope, actor, "check.upload.async", operation_key, request)
                if previous:
                    raise _IdempotentReplay(previous)
                with open_work_lot_fds(paths, scope.lot_id) as (_work_fd, lot_fd):
                    os.replace(temp, blob, src_dir_fd=lot_fd, dst_dir_fd=lot_fd)
                committed = True
                receipt = self.repo.create_task(
                    conn,
                    scope,
                    actor,
                    kind="review_ingest",
                    zone_id=f"check:uploads:{role}",
                    operation_key=operation_key,
                    subject=None,
                    state="queued",
                )
                conn.execute(
                    """INSERT INTO workbench_task_inputs(project_id,lot_id,task_id,actor_subject,kind,
                           blob_id,blob_path,sha256,size_bytes,command_json,max_bytes,max_expanded_bytes,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        scope.project_id,
                        scope.lot_id,
                        receipt["task_id"],
                        actor.operator,
                        "review_ingest",
                        blob,
                        blob,
                        digest,
                        total,
                        json.dumps({**request, "filename": filename, "role": role, "operation_key": operation_key}),
                        limits["large_upload_bytes"],
                        limits["expanded_bytes"],
                        iso(),
                    ),
                )
                self.repo.remember(
                    conn, scope, actor, "check.upload.async", operation_key, request, receipt, receipt["task_id"]
                )
                return receipt
        except _IdempotentReplay as replay:
            return replay.payload
        finally:
            if staging_path is not None:
                try:
                    staging_path.unlink()
                except OSError:
                    pass
            if not committed and paths is not None:
                try:
                    with open_work_lot_fds(paths, scope.lot_id) as (_work_fd, lot_fd):
                        for name in (temp, blob):
                            try:
                                os.unlink(name, dir_fd=lot_fd)
                            except OSError:
                                pass
                except Exception:
                    pass
