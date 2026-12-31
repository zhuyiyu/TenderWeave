"""Private 0700/0600 streaming upload helper (1 MiB chunks, no shared /tmp)."""
from __future__ import annotations

import hashlib
import os
import stat
import uuid
from pathlib import Path

from core.errors import InvalidInputError
from fastapi import UploadFile

from interfaces.api.body_limit import BodyLimitError

_CHUNK = 1024 * 1024


def ensure_private_upload_dir(staging_dir: str | os.PathLike[str]) -> Path:
    path = Path(staging_dir)
    try:
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
        info = os.lstat(path)
    except OSError as exc:
        raise InvalidInputError("上传暂存目录不可用", field="file") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise InvalidInputError("上传暂存目录不安全", field="file")
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.chmod(path, 0o700)
    return path


def stream_upload_to_private_file(
    file: UploadFile,
    staging_dir: str | os.PathLike[str],
    *,
    max_bytes: int,
    suffix: str,
    chunk_size: int = _CHUNK,
) -> tuple[Path, int, str]:
    clean_suffix = suffix if suffix.startswith(".") else f".{suffix}"
    if not clean_suffix or len(clean_suffix) > 16 or any(
            ch not in ".abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" for ch in clean_suffix):
        raise InvalidInputError("上传文件后缀不合法", field="file")
    if clean_suffix.lower() == ".docm":
        raise InvalidInputError("拒绝接收含宏 .docm 文件", code="DOCX_SANITIZE_UNSUPPORTED", field="file")
    if max_bytes <= 0:
        raise BodyLimitError(413, "PAYLOAD_TOO_LARGE", "上传请求超过预算")
    directory = ensure_private_upload_dir(staging_dir)
    temp_path = directory / f".upload-{uuid.uuid4().hex}.tmp"
    fd = os.open(
        temp_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    digest = hashlib.sha256()
    total = 0
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as sink:
            fd = -1
            while True:
                chunk = file.file.read(chunk_size)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise BodyLimitError(
                        413, "PAYLOAD_TOO_LARGE",
                        f"文件超过 {max_bytes // (1024 * 1024)} MiB 上限",
                    )
                digest.update(chunk)
                sink.write(chunk)
            sink.flush()
            os.fsync(sink.fileno())
        final_path = directory / f"upload-{uuid.uuid4().hex}{clean_suffix.lower()}"
        os.replace(temp_path, final_path)
        return final_path, total, digest.hexdigest()
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise
