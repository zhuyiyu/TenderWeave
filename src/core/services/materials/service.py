"""Compose lot material, document and review operations."""

from __future__ import annotations

from core.packs.loader import PackRegistry
from core.services.materials.state import MaterialState
from core.services.materials.ownership import MaterialOwnership
from core.services.materials.intake import VendorIntake
from core.services.document.media import DocumentMedia
from core.services.document.ocr import DocumentOcr
from core.services.review.technical import TechnicalReview
from core.services.review.dispositions import ReviewDispositions
from core.services.artifacts.spreadsheets import SpreadsheetExports
from core.services.materials.durable_tasks import LotDurableTasks


class LotMaterialService(
    MaterialState,
    MaterialOwnership,
    VendorIntake,
    DocumentMedia,
    DocumentOcr,
    TechnicalReview,
    ReviewDispositions,
    SpreadsheetExports,
    LotDurableTasks,
):
    def __init__(self, projects_root, packs=None, artifacts=None, *, settings=None, access=None) -> None:
        self.projects_root = projects_root
        self.packs = packs if packs is not None else PackRegistry()
        self.artifacts = artifacts
        self.settings = settings
        self.access = access
