"""HTTP-only companion upload validation kept out of the router LOC budget."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from fastapi import UploadFile

from core.errors import InvalidInputError


def read_companion(
    companion: UploadFile | None, kind: str, name: str, data_size: int, limit: int,
    reader: Callable[[UploadFile, int], tuple[str, bytes]],
) -> tuple[str, bytes] | None:
    if companion is None:
        return None
    if kind != "procurement" or Path(name).suffix.lower() != ".pdf":
        raise InvalidInputError("companion_docx 仅支持 procurement PDF 主件", field="companion_docx")
    companion_name, companion_data = reader(companion, max(1, limit - data_size))
    if data_size + len(companion_data) > limit:
        raise InvalidInputError("主件与 companion_docx 合计超过安全上限", field="companion_docx")
    if Path(companion_name).suffix.lower() not in {".docx", ".docm"}:
        raise InvalidInputError("companion_docx 必须为 DOCX", field="companion_docx")
    return companion_name, companion_data
