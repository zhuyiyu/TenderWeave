"""Compose export, layout and artifact retrieval services."""

from __future__ import annotations

from pathlib import Path

from core.packs.loader import PackRegistry
from core.security.access import AccessControl
from core.storage.business import artifact_payloads
from core.services.artifacts.layout import ArtifactLayout
from core.services.artifacts.word import WordExports
from core.services.artifacts.checklist import ChecklistExports
from core.services.artifacts.catalog import ArtifactCatalog


class ArtifactService(WordExports, ChecklistExports, ArtifactLayout, ArtifactCatalog):
    def __init__(self, projects_root: Path, packs: PackRegistry | None = None,
                 storage_backend: object | None = None, *, access: AccessControl | None = None) -> None:
        self.projects_root = projects_root.resolve()
        self.packs = packs or PackRegistry()
        self.storage_backend = storage_backend
        self.payloads = artifact_payloads(storage_backend)
        self.access = access or AccessControl()
