from __future__ import annotations
import unicodedata

import hashlib
import json
import logging
import re
from typing import Any, Literal, TypedDict
from pydantic import BaseModel, Field
from core.models import Scope

"""V1.2 slice 4 bid-review LangGraph audit subgraph.

The graph is deliberately deterministic at the forensic layer.  Semantic
review is delegated to ``models.bid_review`` through the existing
``WorkbenchLLMClient``; a rule-only result is only possible after an explicit
user request.  Checkpoints use a dedicated, private SQLite database so graph
state can never be confused with business-state rows.
"""

_LOGGER = logging.getLogger(__name__)

REVIEW_STATE_VERSION = 1

NODES = ("forensic_probes", "semantic_review", "anchor_verify", "synthesize_report")

class VisualField(BaseModel):
    """One visual check field extracted from an embedded image."""

    check: str = ""
    readability: str = "clear"
    verdict: str = ""
    observed: str | None = None
    bbox: list[float] | None = None

class VisualImageExtract(BaseModel):
    """Structured reading of one embedded image (V1.4 REQ-02)."""

    image_id: str
    document_kind: str = "embedded_image"
    summary_text: str = ""
    issuer_entity: str | None = None
    has_official_seal: bool | None = None
    seal_text: str | None = None
    issue_date: str | None = None
    readability: Literal["clear", "partial", "unreadable"] = "clear"
    fields: list[VisualField] = Field(default_factory=list)

class ReviewVisualOut(VisualImageExtract):
    confidence: float | None = None
    notes: str | None = None

def _escape_untrusted(text: str) -> str:
    """Escape model-visible document text so closing tags cannot escape."""
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace("\x00", ""))

def _as_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}

def _build_review_context_fp(
    documents: list[dict[str, Any]], *, shared_review_baseline: str,
    baseline_revision: int | None, mode: str | None,
) -> str:
    """Fingerprint the full tender baseline for review_slice cache invalidation."""
    entries: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
    for item in documents:
        role = str(item.get("role") or "")
        if role not in {"tender", "procurement", "addendum"}:
            continue
        raw_ref = item.get("source_ref")
        source_ref: dict[str, Any] = raw_ref if isinstance(raw_ref, dict) else {}
        source_doc_id = str(item.get("source_doc_id") or source_ref.get("source_doc_id") or "")
        entries.append(((role, source_doc_id, str(item.get("display_name") or "")), {
            "role": role,
            "source_doc_id": source_doc_id,
            "source_ref_version": source_ref.get("version"),
            "source_ref_sha256": str(source_ref.get("sha256") or ""),
            "text_sha256": hashlib.sha256(str(item.get("text") or "").encode("utf-8")).hexdigest(),
        }))
    entries.sort(key=lambda entry: entry[0])
    rows = [entry[1] for entry in entries]
    tender_baseline_sha256 = hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    rubric_sha256 = hashlib.sha256(shared_review_baseline.encode("utf-8")).hexdigest()
    rev_str = "" if baseline_revision is None else str(int(baseline_revision))
    mode_str = str(mode or "")
    return hashlib.sha256(
        f"{tender_baseline_sha256}|{rubric_sha256}|{rev_str}|{mode_str}".encode()
    ).hexdigest()

def _build_shared_review_baseline(documents: list[dict[str, Any]]) -> str:
    """Deterministic tender baseline + ★/▲ checklist for prefix-cache sharing."""
    tender_roles = {"tender", "procurement", "addendum"}
    selected = [
        item for item in documents
        if str(item.get("role") or "") in tender_roles
    ]
    selected.sort(key=lambda item: (
        str(item.get("source_doc_id") or ""), str(item.get("display_name") or ""),
    ))
    chunks: list[str] = []
    for item in selected:
        text = str(item.get("text") or "")
        name = str(item.get("display_name") or item.get("source_doc_id") or "招标文件")
        quotes = [
            line.strip() for line in text.splitlines()
            if "★" in line or "▲" in line
        ][:80]
        if quotes:
            chunks.append(f"<CORE_CLAUSES>{_escape_untrusted(name)}\n" + "\n".join(quotes) + "</CORE_CLAUSES>")
    body = "\n".join(chunks)
    if len(body) > 24000:
        body = body[:24000]
    if not body:
        body = "<CORE_CLAUSES>当前项目未提供可用的招标基线条款。</CORE_CLAUSES>"
    return body

_TENSE_POLLUTION_RE = re.compile(r"将(?:不少于|不低于|不小于|不超过)")

_REAL_NEGATIVE_RE = re.compile(
    r"(?:不予提供|不能满足|无法满足|不满足|不支持|不提供|未提供|不响应|拒绝(?:提供|响应|承诺)|负偏离)"
)

_PLACEHOLDER_RE = re.compile(
    r"(【待补充|【待填写|TBD|TODO|XXX|<待填|20XX年XX月XX日|____年__月__日)", re.I
)

_OBLIGATION_MODALS = ("不少于", "不低于", "不小于", "至少", "须", "必须", "应",
                      "≥", "≤", ">=", "<=", "免费", "原厂", "7×24", "7*24")

_TEMPLATE_WORDS = ("基坑", "脚手架", "混凝土", "塔吊", "土建", "机房装修", "开挖")

_NUMBER_PATTERNS = (
    ("warranty_years", re.compile(r"(?:质保|保修|维保)[^。；;\n]{0,20}?(\d+(?:\.\d+)?)\s*年")),
    ("renewal_rate", re.compile(r"(?:续保费率|维保费率|费率)[^。；;\n]{0,20}?(\d+(?:\.\d+)?)\s*%")),
    ("sla_minutes", re.compile(r"(?:响应|SLA)[^。；;\n]{0,20}?(\d+(?:\.\d+)?)\s*分钟")),
    ("sla_hours", re.compile(r"(?:响应|SLA)[^。；;\n]{0,20}?(\d+(?:\.\d+)?)\s*(?:小时|h)")),
)

class ReviewGraphState(TypedDict, total=False):
    schema_version: int
    project_id: str
    lot_id: str
    report_id: str
    report_revision: int
    mode: Literal["technical", "whole_bid"]
    baseline_revision: int | None
    input_digest: str
    target_files: list[dict[str, Any]]
    allow_rule_fallback: bool
    forensic_summary: list[dict[str, Any]]
    candidates: list[dict[str, Any]]
    scan_verdicts: list[dict[str, Any]]
    unresolved_ids: list[str]
    retry_count: int
    unverified_scope: list[dict[str, Any]]
    fallback_mode: str | None
    invocation_ids: list[str]
    graph_trace: list[dict[str, Any]]
    resumed_from_node: str | None
    report: dict[str, Any] | None
    task_id: str | None
    visual_checked: int
    visual_total: int
    embedded_images: list[dict[str, Any]]
    embedded_image_extracts: list[dict[str, Any]]
    visual_plan: dict[str, Any]
    visual_cache_hits: int
    embedded_images_detected: int
    sensitive_images_detected: int
    unverified_embedded_images: int
    visual_invocation_ids: list[str]
    resume_requested: bool
    error_code: str | None
    _retried: bool
    bypass_cache: bool
    visual_strategy: str | None
    prompt_override_sha12: str

def thread_id(scope: Scope, report_id: str) -> str:
    """Server-derived thread id; never accepts the checkpoint id from clients."""
    return f"review:{scope.project_id}:{scope.lot_id}:{report_id}"

def canonical_digest(value: Any) -> str:
    import json
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

_SECTION_HEADING_RE = re.compile(
    r"^(?:第(?P<chapter>[一二三四五六七八九十百\d]+)(?P<unit>[章节篇])|"
    r"(?P<number>\d+(?:\.\d+){0,4})[、.\s])\s*(?P<title>[^，。；;]{0,40})$"
)

_SECTION_TOC_RE = re.compile(r"(?:\.{3,}|…{2,}|\s\d{1,3}\s*$)")

_SECTION_TOC_LEADER_RE = re.compile(r"(?:\.{3,}|…{2,})")

def _semantic_norm(value: str) -> str:
    text = unicodedata.normalize("NFKC", value or "").casefold()
    return re.sub(r"[\W_]+", "", text, flags=re.UNICODE)


def _pkg_attr(name: str) -> Any:
    import sys
    pkg = sys.modules.get("core.services.workbench.review_graph")
    if pkg is not None and hasattr(pkg, name):
        return getattr(pkg, name)
    raise AttributeError(name)

