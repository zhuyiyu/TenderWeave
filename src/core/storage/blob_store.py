"""BlobStore abstraction: Local POSIX (default) and S3/MinIO contract."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from contextlib import AbstractContextManager
from typing import Any, BinaryIO, Protocol, runtime_checkable

from core.errors import CrossProjectIsolationError, InvalidInputError, NotFoundError

_MAX_BLOB_BYTES = 1024 * 1024 * 1024
_CHUNK = 64 * 1024


@dataclass(frozen=True)
class BlobStat:
    key: str
    size_bytes: int
    sha256: str
    content_type: str | None = None


@runtime_checkable
class BlobStore(Protocol):
    def put_stream(
        self, key: str, stream: BinaryIO, *, content_type: str | None = None, max_bytes: int | None = None
    ) -> BlobStat: ...
    def get_stream(self, key: str) -> AbstractContextManager[BinaryIO]: ...
    def stat(self, key: str) -> BlobStat | None: ...
    def delete(self, key: str) -> bool: ...


def _parts(key: str) -> tuple[str, ...]:
    if not isinstance(key, str) or not key or len(key) > 1024:
        raise InvalidInputError("对象键不合法", field="key")
    if "\x00" in key or "\\" in key or key.startswith("/"):
        raise InvalidInputError("对象键包含非法字符或绝对路径", field="key")
    parts = tuple(key.split("/"))
    if any(part in {"", ".", ".."} for part in parts):
        raise CrossProjectIsolationError("对象键不允许路径穿越")
    return parts


class LocalPosixBlobStore:
    """Local private-dir BlobStore delegating to POSIX fd-anchored IO."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().absolute()
        if not self.root.exists():
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = os.lstat(self.root)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise PermissionError("blob root 必须是目录且非符号链接")
        if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
            raise PermissionError("blob root 权限必须为 0700 且属主一致")

    @classmethod
    def from_env(cls, root: str | Path) -> LocalPosixBlobStore:
        return cls(root)

    def _open_root(self) -> int:
        return os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    def _enter_parent(self, parts: tuple[str, ...], *, create: bool) -> tuple[int, str]:
        base = self._open_root()
        try:
            st = os.fstat(base)
            if stat.S_IMODE(st.st_mode) != 0o700:
                raise PermissionError("blob 目录权限必须为 0700")
            fd = base
            for part in parts[:-1]:
                if create:
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                if fd != base:
                    os.close(fd)
                fd = child
                child_st = os.fstat(fd)
                if (
                    stat.S_ISLNK(child_st.st_mode)
                    or stat.S_IMODE(child_st.st_mode) != 0o700
                    or child_st.st_uid != os.geteuid()
                ):
                    raise PermissionError("blob 子目录权限必须为 0700 且非符号链接")
            return fd, parts[-1]
        except FileNotFoundError as exc:
            if fd != base:
                os.close(fd)
            os.close(base)
            raise NotFoundError("blob 不存在") from exc
        except OSError as exc:
            if fd != base:
                os.close(fd)
            os.close(base)
            if exc.errno in {40, 20}:  # ELOOP / ENOTDIR
                raise CrossProjectIsolationError("blob 路径疑似符号链接或目录逃逸") from exc
            raise

    def put_bytes(
        self, key: str, data: bytes, *, content_type: str | None = None, max_bytes: int | None = None
    ) -> BlobStat:
        return self.put_stream(key, io.BytesIO(data), content_type=content_type, max_bytes=max_bytes)

    def put_stream(
        self, key: str, stream: BinaryIO, *, content_type: str | None = None, max_bytes: int | None = None
    ) -> BlobStat:
        parts = _parts(key)
        limit = _MAX_BLOB_BYTES if max_bytes is None else int(max_bytes)
        if limit <= 0 or limit > _MAX_BLOB_BYTES:
            raise InvalidInputError("max_bytes 超出安全范围", field="max_bytes")
        fd, name = self._enter_parent(parts, create=True)
        temp = f".gaw-tmp-{uuid.uuid4().hex}"
        temp_fd = None
        try:
            existed = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(existed.st_mode):
                raise CrossProjectIsolationError("blob 目标不允许符号链接")
        except FileNotFoundError:
            pass
        try:
            temp_fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            digest = hashlib.sha256()
            size = 0
            while True:
                chunk = stream.read(_CHUNK)
                if not chunk:
                    break
                if not isinstance(chunk, (bytes, bytearray)):
                    raise InvalidInputError("blob 流必须返回字节", field="stream")
                size += len(chunk)
                if size > limit:
                    raise InvalidInputError("blob 超过大小上限", field="stream")
                digest.update(chunk)
                view = memoryview(chunk)
                while view:
                    written = os.write(temp_fd, view)
                    view = view[written:]
            os.fsync(temp_fd)
            os.close(temp_fd)
            temp_fd = None
            os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
            return BlobStat(key=key, size_bytes=size, sha256=digest.hexdigest(), content_type=content_type)
        except BaseException:
            if temp_fd is not None:
                try:
                    os.close(temp_fd)
                except OSError:
                    pass
            try:
                os.unlink(temp, dir_fd=fd)
            except OSError:
                pass
            raise
        finally:
            os.close(fd)

    def get_stream(self, key: str) -> AbstractContextManager[BinaryIO]:
        store = self

        class _Ctx:
            def __enter__(self) -> BinaryIO:
                parts = _parts(key)
                fd, name = store._enter_parent(parts, create=False)
                try:
                    try:
                        file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=fd)
                    except OSError as exc:
                        if exc.errno in {40, 20}:
                            raise CrossProjectIsolationError("blob 路径疑似符号链接或目录逃逸") from exc
                        if exc.errno == 2:
                            raise NotFoundError("blob 不存在") from exc
                        raise
                finally:
                    os.close(fd)
                try:
                    st = os.fstat(file_fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or stat.S_IMODE(st.st_mode) != 0o600:
                        raise PermissionError("blob 文件权限或类型不安全")
                except BaseException:
                    os.close(file_fd)
                    raise
                self._file = os.fdopen(file_fd, "rb")
                return self._file

            def __exit__(self, *exc: Any) -> None:
                self._file.close()

        return _Ctx()

    def stat(self, key: str) -> BlobStat | None:
        parts = _parts(key)
        try:
            fd, name = self._enter_parent(parts, create=False)
        except (NotFoundError, FileNotFoundError):
            return None
        try:
            try:
                file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=fd)
            except FileNotFoundError:
                return None
            except OSError as exc:
                if exc.errno in {40, 20}:
                    raise CrossProjectIsolationError("blob 路径疑似符号链接") from exc
                raise
            try:
                st = os.fstat(file_fd)
                if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600:
                    raise PermissionError("blob 文件权限或类型不安全")
                digest = hashlib.sha256()
                while True:
                    chunk = os.read(file_fd, _CHUNK)
                    if not chunk:
                        break
                    digest.update(chunk)
                return BlobStat(key=key, size_bytes=int(st.st_size), sha256=digest.hexdigest())
            finally:
                os.close(file_fd)
        finally:
            os.close(fd)

    def delete(self, key: str) -> bool:
        parts = _parts(key)
        try:
            fd, name = self._enter_parent(parts, create=False)
        except (NotFoundError, FileNotFoundError):
            return False
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                raise CrossProjectIsolationError("blob 不允许删除符号链接")
            os.unlink(name, dir_fd=fd)
            os.fsync(fd)
            return True
        except FileNotFoundError:
            return False
        finally:
            os.close(fd)


class InMemoryS3Fake:
    """In-memory boto3 S3 client stand-in for BlobStore contract tests."""

    def __init__(self, *, bucket: str = "gaw") -> None:
        self.bucket = bucket
        self.objects: dict[tuple[str, str], tuple[bytes, str | None]] = {}
        self._lock = threading.RLock()

    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: Any,
        Metadata: Mapping[str, str] | None = None,
        ContentType: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        data = Body.read() if hasattr(Body, "read") else bytes(Body)
        with self._lock:
            self.objects[(Bucket, Key)] = (bytes(data), ContentType)
        return {"ETag": hashlib.md5(data).hexdigest()}

    def get_object(self, *, Bucket: str, Key: str, **_: Any) -> dict[str, Any]:
        with self._lock:
            item = self.objects.get((Bucket, Key))
        if item is None:
            raise KeyError(Key)
        data, content_type = item
        return {
            "Body": io.BytesIO(data),
            "ContentLength": len(data),
            "ContentType": content_type,
            "Metadata": {"sha256": hashlib.sha256(data).hexdigest()},
        }

    def head_object(self, *, Bucket: str, Key: str, **_: Any) -> dict[str, Any]:
        with self._lock:
            item = self.objects.get((Bucket, Key))
        if item is None:
            raise KeyError(Key)
        data, content_type = item
        return {
            "ContentLength": len(data),
            "ContentType": content_type,
            "Metadata": {"sha256": hashlib.sha256(data).hexdigest()},
        }

    def delete_object(self, *, Bucket: str, Key: str, **_: Any) -> dict[str, Any]:
        with self._lock:
            self.objects.pop((Bucket, Key), None)
        return {}


class S3BlobStore:
    """S3/MinIO-compatible BlobStore; boto3 is imported lazily only on use."""

    def __init__(
        self,
        bucket: str | None = None,
        *,
        endpoint: str | None = None,
        prefix: str | None = None,
        org_id: str = "default",
        project_id: str = "default",
        lot_id: str = "default",
        region: str | None = None,
        client: Any | None = None,
    ) -> None:
        self.bucket = bucket or os.environ.get("GAW_S3_BUCKET", "")
        self.endpoint = endpoint or os.environ.get("GAW_S3_ENDPOINT")
        self.prefix = (prefix if prefix is not None else os.environ.get("GAW_S3_PREFIX", "")).strip("/")
        self.org_id = org_id
        self.project_id = project_id
        self.lot_id = lot_id
        self.region = region or os.environ.get("GAW_S3_REGION") or "us-east-1"
        self._client = client
        if not self.bucket and client is None:
            raise InvalidInputError("未配置 GAW_S3_BUCKET", field="bucket")

    def _scope_prefix(self, org_id: str | None = None, project_id: str | None = None, lot_id: str | None = None) -> str:
        parts = (org_id or self.org_id, project_id or self.project_id, lot_id or self.lot_id)
        if any(not str(part or "").strip() or "/" in str(part) or ".." in str(part) for part in parts):
            raise InvalidInputError("S3 租户前缀不合法", field="scope")
        return f"{parts[0]}/{parts[1]}/{parts[2]}"

    def _key(
        self, key: str, *, org_id: str | None = None, project_id: str | None = None, lot_id: str | None = None
    ) -> str:
        parts = _parts(key)
        scope = self._scope_prefix(org_id, project_id, lot_id)
        body = "/".join(parts)
        return f"{self.prefix + '/' if self.prefix else ''}{scope}/{body}"

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                import boto3  # type: ignore[import-not-found]
            except ImportError as exc:
                raise InvalidInputError("S3BlobStore 需要可选 extra [s3] (boto3)", field="client") from exc
            client = boto3.client(
                "s3",
                endpoint_url=self.endpoint,
                region_name=self.region,
                aws_access_key_id=os.environ.get("GAW_S3_ACCESS_KEY_ID") or None,
                aws_secret_access_key=os.environ.get("GAW_S3_SECRET_ACCESS_KEY") or None,
            )
            self._client = client
        return self._client

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str | None = None,
        max_bytes: int | None = None,
        org_id: str | None = None,
        project_id: str | None = None,
        lot_id: str | None = None,
    ) -> BlobStat:
        return self.put_stream(
            key,
            io.BytesIO(data),
            content_type=content_type,
            max_bytes=max_bytes,
            org_id=org_id,
            project_id=project_id,
            lot_id=lot_id,
        )

    def put_stream(
        self,
        key: str,
        stream: BinaryIO,
        *,
        content_type: str | None = None,
        max_bytes: int | None = None,
        org_id: str | None = None,
        project_id: str | None = None,
        lot_id: str | None = None,
    ) -> BlobStat:
        limit = _MAX_BLOB_BYTES if max_bytes is None else int(max_bytes)
        if limit <= 0 or limit > _MAX_BLOB_BYTES:
            raise InvalidInputError("max_bytes 超出安全范围", field="max_bytes")
        data = bytearray()
        digest = hashlib.sha256()
        while True:
            chunk = stream.read(_CHUNK)
            if not chunk:
                break
            if not isinstance(chunk, (bytes, bytearray)):
                raise InvalidInputError("blob 流必须返回字节", field="stream")
            data.extend(chunk)
            digest.update(chunk)
            if len(data) > limit:
                raise InvalidInputError("blob 超过大小上限", field="stream")
        full_key = self._key(key, org_id=org_id, project_id=project_id, lot_id=lot_id)
        self._get_client().put_object(
            Bucket=self.bucket,
            Key=full_key,
            Body=io.BytesIO(bytes(data)),
            ContentType=content_type or "application/octet-stream",
        )
        return BlobStat(key=key, size_bytes=len(data), sha256=digest.hexdigest(), content_type=content_type)

    def get_stream(
        self, key: str, *, org_id: str | None = None, project_id: str | None = None, lot_id: str | None = None
    ) -> AbstractContextManager[BinaryIO]:
        store = self
        full_key = self._key(key, org_id=org_id, project_id=project_id, lot_id=lot_id)

        class _Ctx:
            def __enter__(self) -> BinaryIO:
                try:
                    response = store._get_client().get_object(Bucket=store.bucket, Key=full_key)
                except KeyError as exc:
                    raise NotFoundError("blob 不存在") from exc
                body = response.get("Body")
                return body if hasattr(body, "read") else io.BytesIO(bytes(body or b""))

            def __exit__(self, *exc: Any) -> None:
                return None

        return _Ctx()

    def stat(
        self, key: str, *, org_id: str | None = None, project_id: str | None = None, lot_id: str | None = None
    ) -> BlobStat | None:
        full_key = self._key(key, org_id=org_id, project_id=project_id, lot_id=lot_id)
        try:
            response = self._get_client().head_object(Bucket=self.bucket, Key=full_key)
        except KeyError:
            return None
        metadata = response.get("Metadata") or {}
        sha = str(metadata.get("sha256") or "")
        if not sha:
            with self.get_stream(key, org_id=org_id, project_id=project_id, lot_id=lot_id) as stream:
                data = stream.read()
            sha = hashlib.sha256(data).hexdigest()
        return BlobStat(
            key=key,
            size_bytes=int(response.get("ContentLength") or 0),
            sha256=sha,
            content_type=response.get("ContentType"),
        )

    def delete(
        self, key: str, *, org_id: str | None = None, project_id: str | None = None, lot_id: str | None = None
    ) -> bool:
        full_key = self._key(key, org_id=org_id, project_id=project_id, lot_id=lot_id)
        if self.stat(key, org_id=org_id, project_id=project_id, lot_id=lot_id) is None:
            return False
        self._get_client().delete_object(Bucket=self.bucket, Key=full_key)
        return True


def blob_store_from_env(
    root: str | Path, *, org_id: str = "default", project_id: str = "default", lot_id: str = "default"
) -> BlobStore:
    backend = (os.environ.get("GAW_BLOB_STORE") or "local").strip().lower()
    if backend == "s3":
        return S3BlobStore(org_id=org_id, project_id=project_id, lot_id=lot_id)
    return LocalPosixBlobStore(root)


__all__ = [
    "BlobStat",
    "BlobStore",
    "InMemoryS3Fake",
    "LocalPosixBlobStore",
    "S3BlobStore",
    "blob_store_from_env",
]
