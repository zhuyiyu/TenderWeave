"""Compose the read-only document preview projection service."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.security.access import AccessControl
from core.services.document.projection import DocumentProjection


class WorkingDocumentService(DocumentProjection):
    def __init__(
        self, projects_root: Path, *, artifacts: Any | None = None,
        access: AccessControl | None = None,
    ) -> None:
        self.projects_root = projects_root.resolve()
        self.access = access or AccessControl()
        self.artifacts = artifacts
