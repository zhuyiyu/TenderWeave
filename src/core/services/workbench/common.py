"""Shared tender/vendor/deviation projections."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from core.services.workbench.repository import json_load

LEVELS = ("star_disqualify", "triangle_key", "scoring", "normal")
DELIVERY_STAGES = {"bid_submission", "post_award", "both"}


def _delivery_stage(value):
    return value if isinstance(value, str) and value in DELIVERY_STAGES else None


_LEVEL_PATTERNS = (
    ("star_disqualify", re.compile(r"(?:★|无效投标|废标|否决投标|实质性不响应)")),
    ("triangle_key", re.compile(r"(?:▲|重要技术参数|负偏离.{0,12}扣)")),
    ("scoring", re.compile(r"(?:评分|得分|分值|技术分|售后分|实施分|业绩分)")),
)
_SOFTENERS = ("如有必要", "可", "或", "酌情", "视项目情况")
_PARTY_RE = re.compile(r"(原厂|制造商|生产厂家|供应商|乙方|投标人|中标人)")


def _score(text: str) -> Decimal | None:
    match = re.search(r"(\d+(?:\.\d+)?)\s*分", text)
    if not match:
        return None
    try:
        return Decimal(match.group(1))
    except InvalidOperation:
        return None


def _level(text: str, score: Decimal | None) -> str:
    for level, pattern in _LEVEL_PATTERNS:
        if pattern.search(text):
            return level
    return "scoring" if score is not None else "normal"


def _levels(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"level": level, "count": sum(1 for item in items if item["requirement_level"] == level)} for level in LEVELS
    ]


def _normalize_anchor_rects(anchors: Any) -> list[dict[str, Any]]:
    result = []
    for anchor in anchors if isinstance(anchors, list) else []:
        if not isinstance(anchor, dict):
            continue
        item = dict(anchor)
        rects = []
        for rect in item.get("rects", []) if isinstance(item.get("rects"), list) else []:
            if not isinstance(rect, dict):
                continue
            try:
                raw_page = rect.get("page")
                page = int(raw_page) if raw_page is not None else 0
                x1, y1, x2, y2 = (float(rect[key]) for key in ("x1", "y1", "x2", "y2"))
                width = float(rect.get("width", 1.0))
                height = float(rect.get("height", 1.0))
            except (TypeError, ValueError, KeyError):
                continue
            if (
                page >= 1
                and 0 <= x1 < x2 <= width + 1e-3
                and 0 <= y1 < y2 <= height + 1e-3
                and width > 0
                and height > 0
            ):
                rects.append({"page": page, "x1": x1, "y1": y1, "x2": x2, "y2": y2, "width": width, "height": height})
        item["rects"] = rects
        result.append(item)
    return result


def _naturalize_pipe_text(value: Any) -> str:
    """Turn Word-table pipe joins into natural Chinese separators for business display.

    Table parsing keeps the raw `` | `` structure; this helper is only applied at
    persistence/display boundaries (requirement title/quote, deviation text,
    vendor ledger) so users never see ``1 | WAF | 2 | 台`` artifacts.
    """
    text = str(value or "")
    if "|" not in text:
        return text
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out_lines: list[str] = []
    for line in text.split("\n"):
        if "|" not in line:
            out_lines.append(line)
            continue
        parts = [re.sub(r"\s+", " ", part.strip()) for part in re.split(r"\s*\|\s*", line)]
        parts = [part for part in parts if part]
        if parts:
            joined = "；".join(parts)
            joined = re.sub(r"；{2,}", "；", joined).strip("； ")
            out_lines.append(joined)
    return "\n".join(out_lines).strip("； \t\n")


def _naturalize_anchor_locator(locator: Any) -> Any:
    if not isinstance(locator, dict) or locator.get("anchor_snippet") is None:
        return locator
    return {
        **locator,
        "anchor_snippet": _naturalize_pipe_text(locator.get("anchor_snippet")),
    }


def _requirement(row) -> dict[str, Any]:
    body = json_load(row["body_json"], {})
    return {
        "req_id": row["req_id"],
        "revision": int(row["revision"]),
        "requirement_level": row["requirement_level"],
        "original_marker": row["original_marker"],
        "clause_label": _naturalize_pipe_text(row["clause_label"]),
        "title": _naturalize_pipe_text(row["title"]),
        "source_quote": _naturalize_pipe_text(row["source_quote"]),
        "score_points": float(row["score_points"]) if row["score_points"] is not None else None,
        "source_ref": {
            "source_doc_id": row["source_doc_id"],
            "version": int(row["source_version"]),
            "sha256": row["source_sha256"],
        },
        "anchors": _normalize_anchor_rects(body.get("anchors", [])),
        "level_needs_review": bool(row["level_needs_review"]),
        "default_collapsed": row["requirement_level"] == "normal",
        "party_role_verbatim": body.get("party_role_verbatim", "bidder"),
        "softener_terms": body.get("softener_terms", []),
        "change": row["change_kind"],
        "affected": body.get("affected", []),
        "section_path": _naturalize_pipe_text(body.get("section_path")),
        "owner": body.get("owner"),
        "delivery_stage": _delivery_stage(body.get("delivery_stage")),
        "requires_vendor_seal": body.get("requires_vendor_seal"),
        "hidden_commercial_item": body.get("hidden_commercial_item"),
        "anchor_locator": _naturalize_anchor_locator(body.get("anchor_locator")),
        "evidence_spans": body.get("evidence_spans", []),
        "chapter_id": row["chapter_id"],
        "chapter_path": row["chapter_path"],
        "requirement_domain": row["requirement_domain"],
        "product_group": _naturalize_pipe_text(row["product_group"]),
        "vendor_scope": row["vendor_scope"],
        "material_kind": row["material_kind"],
        "source_order": int(row["source_order"]) if row["source_order"] is not None else None,
        "domain_needs_review": bool(row["domain_needs_review"]),
    }


__all__ = [
    "LEVELS",
    "DELIVERY_STAGES",
    "_delivery_stage",
    "_score",
    "_level",
    "_levels",
    "_requirement",
    "_naturalize_pipe_text",
    "_SOFTENERS",
    "_PARTY_RE",
]
