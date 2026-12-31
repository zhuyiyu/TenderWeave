"""Heavy task classification and legacy slot coordinator imports."""

from core.storage.heavy_slots import (
    MAX_HEAVY_SLOTS as MAX_HEAVY_SLOTS,
    HeavySlotCoordinator as HeavySlotCoordinator,
    HeavySlotUnavailable as HeavySlotUnavailable,
    PostgresHeavySlotCoordinator as PostgresHeavySlotCoordinator,
)

HEAVY_TASK_KINDS = frozenset({
    "phase2b_ingest", "media_render", "ocr_extract",
    "vendor_reconciliation", "external_technical_review", "whole_bid_assembly_qa",
})


def is_heavy_task(kind: str) -> bool:
    return kind in HEAVY_TASK_KINDS
