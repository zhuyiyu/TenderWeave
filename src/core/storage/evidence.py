"""Deterministic evidence snapshot/digest helpers (D009/M4)."""

from __future__ import annotations

from typing import Any

from core.storage.repository import canonical_digest


def build_evidence_snapshot(
    *,
    evidence_id: str,
    source_doc_id: str,
    unit_id: int,
    source_quote: str,
    locator: dict[str, Any],
    source_sha256: str,
    source_version: str,
) -> dict[str, Any]:
    return {
        "evidence_id": evidence_id,
        "source_doc_id": source_doc_id,
        "unit_id": unit_id,
        "source_quote": source_quote,
        "locator": locator,
        "source_sha256": source_sha256,
        "source_version": source_version,
    }


def evidence_digest(snapshot: dict[str, Any]) -> str:
    return canonical_digest(snapshot)
