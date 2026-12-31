"""Artifact service and compatibility exports."""

from core.services.artifacts.gates import _internal_artifact_ids
from core.services.artifacts.readback import _readback_docx
from core.services.artifacts.service import ArtifactService

__all__ = ["ArtifactService", "_internal_artifact_ids", "_readback_docx"]
