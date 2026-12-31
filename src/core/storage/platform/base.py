"""Platform filesystem and lock port."""

from __future__ import annotations

from contextlib import AbstractContextManager
from pathlib import Path
from typing import Protocol


class PlatformFsAdapter(Protocol):
    name: str

    def validate_relative_path(self, relative_path: str) -> str: ...

    def resolve_within(self, root: Path, relative_path: str) -> Path: ...

    def read_file(self, root: Path, relative_path: str) -> bytes: ...

    def write_file_atomic(
        self, root: Path, relative_path: str, data: bytes, *, overwrite: bool = False
    ) -> None: ...

    def lock(self, root: Path, name: str = ".gaw.lock", timeout: float = 5.0) -> AbstractContextManager[None]: ...
