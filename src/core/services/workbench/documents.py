"""Compatibility imports for tender/vendor/deviation services."""

from core.services.workbench.deviation import DeviationService
from core.services.workbench.tender import TenderService
from core.services.workbench.vendors import VendorService

__all__ = ["TenderService", "VendorService", "DeviationService"]
