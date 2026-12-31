"""Shared request-scoped upload limit snapshot."""

from __future__ import annotations

from fastapi import Request


def limits_snapshot(request: Request) -> dict[str, int] | None:
    limits = getattr(request.state, "document_limits", None)
    if limits is None:
        return None
    return {"upload_bytes": limits.upload_bytes, "large_upload_bytes": limits.large_upload_bytes,
            "expanded_bytes": limits.expanded_bytes, "pdf_pages": 600}
