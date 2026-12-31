"""Unified Document Hub parsing package (thin facade + engines)."""

from core.services.parsing.hub import CanonicalDocument, DocumentHub
from core.services.parsing.page_router import HybridDocumentParser, PageClassifier, PageRouteDecision

__all__ = ["CanonicalDocument", "DocumentHub", "HybridDocumentParser", "PageClassifier", "PageRouteDecision"]
