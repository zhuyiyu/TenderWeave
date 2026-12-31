"""Phase 2a AI protocol DTOs: S5 telemetry, Stage 4 rewrite/section backfill,
explicit placeholders, desensitized enterprise assets, and `.docx` export contract.

Zero interaction-framework imports (no typer/fastapi/fastmcp).
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from packs.bidding.validators import extract_explicit_placeholders


class ProtocolPhase2Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# S5: Model request / retry / token telemetry DTO (sanitized, no prompt/secret)


class ModelCallTelemetry(ProtocolPhase2Model):
    """Single model invocation telemetry record .

    Unknown token usage reported by an upstream gateway MUST be `None` (never
    fabricated as 0).  Prompt bodies, raw original text, and credentials are
    strictly excluded by `extra="forbid"`.
    """

    request_id: str = Field(..., min_length=4, max_length=128)
    run_id: str | None = Field(default=None, max_length=128)
    task_id: str | None = Field(default=None, max_length=128)
    pack_id: str = Field(..., pattern=r"^[a-z0-9_-]+$")
    pack_version: str = Field(..., pattern=r"^\d+\.\d+\.\d+$")
    stage_num: int | None = Field(default=None, ge=1, le=20)
    model_tier: Literal["fast", "extract", "draft", "review", "general"]
    model_name: str = Field(..., min_length=1, max_length=160)
    request_count: int = Field(..., ge=1, le=100)
    validation_retry_count: int = Field(default=0, ge=0, le=20)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    latency_ms: int = Field(..., ge=0)
    termination_reason: Literal[
        "completed",
        "validation_exhausted_degraded",
        "short_circuited",
        "timeout",
        "gateway_error",
        "cancelled",
    ]
    recorded_at: datetime

    @model_validator(mode="after")
    def validate_token_consistency(self) -> "ModelCallTelemetry":
        if (
            self.input_tokens is not None
            and self.output_tokens is not None
            and self.total_tokens is not None
            and self.total_tokens < self.input_tokens + self.output_tokens
        ):
            raise ValueError("total_tokens 不得小于 input_tokens + output_tokens")
        if self.validation_retry_count >= self.request_count:
            raise ValueError("validation_retry_count 必须小于 request_count")
        return self


class StageExecutionTelemetrySummary(ProtocolPhase2Model):
    """Aggregated per-run/per-stage telemetry view for audit & L2 regression reports."""

    run_id: str = Field(..., min_length=2, max_length=128)
    stage_num: int = Field(..., ge=1, le=20)
    pack_id: str
    pack_version: str
    calls: list[ModelCallTelemetry] = Field(default_factory=list)

    @property
    def total_requests(self) -> int:
        return sum(call.request_count for call in self.calls)

    @property
    def total_retries(self) -> int:
        return sum(call.validation_retry_count for call in self.calls)

    @property
    def known_total_tokens(self) -> int | None:
        if not self.calls or any(call.total_tokens is None for call in self.calls):
            return None
        return sum(call.total_tokens or 0 for call in self.calls)


# ---------------------------------------------------------------------------
# Stage 4: Outline tree, deterministic target_section_no backfill & local rewrite


class OutlineSectionNode(ProtocolPhase2Model):
    """Single node in the confirmed document outline tree."""

    section_id: str = Field(..., pattern=r"^SEC-[A-Z0-9_-]{2,48}$")
    section_no: str = Field(..., pattern=r"^\d+(?:\.\d+){0,5}$")
    title: str = Field(..., min_length=1, max_length=120)
    parent_section_id: str | None = Field(default=None, pattern=r"^SEC-[A-Z0-9_-]{2,48}$")
    order_index: int = Field(..., ge=1)
    active: bool = True


class SectionBackfillBinding(ProtocolPhase2Model):
    """Deterministic binding between a Stage-4 draft and the confirmed outline tree."""

    draft_id: str = Field(..., pattern=r"^DRF-\d{3,}$")
    req_id: str = Field(..., pattern=r"^REQ-\d{3,}$")
    target_section_id: str = Field(..., pattern=r"^SEC-[A-Z0-9_-]{2,48}$")
    outline_revision: int = Field(..., ge=1)
    target_section_no: str | None = Field(default=None, pattern=r"^\d+(?:\.\d+){0,5}$")
    binding_status: Literal["valid", "stale_needs_recheck", "broken_deleted"]

    @model_validator(mode="after")
    def validate_binding_state(self) -> "SectionBackfillBinding":
        if self.binding_status == "valid" and not self.target_section_no:
            raise ValueError("valid 状态必须绑定确定的 target_section_no")
        if self.binding_status == "broken_deleted" and self.target_section_no is not None:
            raise ValueError("已删除章节断链禁止以相邻章节号替代")
        return self


def resolve_section_backfill(
    *,
    draft_id: str,
    req_id: str,
    target_section_id: str,
    previous_section_no: str | None,
    outline_revision: int,
    outline_nodes: list[OutlineSectionNode],
) -> SectionBackfillBinding:
    """Deterministically resolve `target_section_no` from a confirmed outline tree.

    Rules:
    - Deleted or inactive target section -> `broken_deleted` with `target_section_no=None`
      (NEVER substituted with a neighbouring section number).
    - Renumbered section -> `stale_needs_recheck` with the new deterministic number so
      downstream tables/approvals re-verify.
    - Unchanged active section -> `valid`.
    """
    node_map = {node.section_id: node for node in outline_nodes}
    node = node_map.get(target_section_id)
    if node is None or not node.active:
        return SectionBackfillBinding(
            draft_id=draft_id,
            req_id=req_id,
            target_section_id=target_section_id,
            outline_revision=outline_revision,
            target_section_no=None,
            binding_status="broken_deleted",
        )
    if previous_section_no is not None and previous_section_no != node.section_no:
        return SectionBackfillBinding(
            draft_id=draft_id,
            req_id=req_id,
            target_section_id=target_section_id,
            outline_revision=outline_revision,
            target_section_no=node.section_no,
            binding_status="stale_needs_recheck",
        )
    return SectionBackfillBinding(
        draft_id=draft_id,
        req_id=req_id,
        target_section_id=target_section_id,
        outline_revision=outline_revision,
        target_section_no=node.section_no,
        binding_status="valid",
    )


class Stage4LocalRewriteSpec(ProtocolPhase2Model):
    """Protocol contract for Stage 4 single-section rewrite with optimistic concurrency."""

    project_id: str = Field(..., min_length=2, max_length=64)
    lot_id: str = Field(..., min_length=1, max_length=64)
    draft_id: str = Field(..., pattern=r"^DRF-\d{3,}$")
    req_id: str = Field(..., pattern=r"^REQ-\d{3,}$")
    expected_revision: int = Field(..., ge=1)
    operation_key: str = Field(..., min_length=2, max_length=128)
    target_section_id: str = Field(..., pattern=r"^SEC-[A-Z0-9_-]{2,48}$")
    outline_revision: int = Field(..., ge=1)
    target_section_no: str = Field(..., pattern=r"^\d+(?:\.\d+){0,5}$")
    rewrite_instruction: str = Field(..., min_length=2, max_length=1000)
    allowed_evidence_ids: list[str] = Field(default_factory=list)
    preserve_existing_citations: bool = True
    allow_explicit_placeholders: bool = True


# ---------------------------------------------------------------------------
# Explicit `【待填写：...】` placeholder & desensitized enterprise asset injection


_SENSITIVE_SNIPPET_RE = re.compile(
    r"(sk-[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16}|(?:^|\s)/(?:home|etc|opt|var|Users)/|[A-Za-z]:\\)",
    re.IGNORECASE,
)


class ExplicitPlaceholderSpec(ProtocolPhase2Model):
    """Structured declaration of a `【待填写：...】` manual-fill slot."""

    placeholder_id: str = Field(..., pattern=r"^PH-[A-Z0-9_-]{2,48}$")
    draft_id: str = Field(..., pattern=r"^DRF-\d{3,}$")
    field_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{1,63}$")
    label: str = Field(..., min_length=1, max_length=80)
    token_literal: str = Field(..., pattern=r"^【待填写：[^】]{1,80}】$")
    category: Literal["contact_info", "schedule_date", "personnel", "commercial_manual", "other"]
    requires_human_review_after_fill: bool = True
    state: Literal["open", "filled_pending_review", "verified_by_human"] = "open"

    @model_validator(mode="after")
    def validate_token_matches_label(self) -> "ExplicitPlaceholderSpec":
        expected = f"【待填写：{self.label}】"
        if self.token_literal != expected:
            raise ValueError(f"token_literal 必须等于 {expected}")
        return self


class DesensitizedAssetSnippet(ProtocolPhase2Model):
    """Project/lot-scoped desensitized enterprise asset snippet for Stage 3/4 prompt injection."""

    asset_id: str = Field(..., pattern=r"^AST-[A-Z0-9_-]{2,48}$")
    project_id: str = Field(..., min_length=2, max_length=64)
    lot_id: str = Field(..., min_length=1, max_length=64)
    asset_type: Literal["enterprise_cert", "case_study", "product_spec", "service_sla", "team_bio"]
    name: str = Field(..., min_length=1, max_length=120)
    version: str = Field(..., min_length=1, max_length=64)
    linked_evidence_id: str | None = Field(default=None, pattern=r"^EVID-\d{3,}$")
    covered_models: list[str] = Field(default_factory=list)
    valid_until: date | None = None
    desensitized_summary: str = Field(..., min_length=4, max_length=2000)
    redacted_fields: list[str] = Field(default_factory=list)
    scope_boundary: Literal["project_lot_only"] = "project_lot_only"

    @field_validator("desensitized_summary")
    @classmethod
    def reject_raw_paths_or_secrets(cls, v: str) -> str:
        if _SENSITIVE_SNIPPET_RE.search(v):
            raise ValueError("脱敏企业素材摘要禁止包含宿主机绝对路径或明文密钥特征")
        return v


# ---------------------------------------------------------------------------
# `.docx` Export Structure Contract


class DocxExportSectionEntry(ProtocolPhase2Model):
    draft_id: str = Field(..., pattern=r"^DRF-\d{3,}$")
    req_id: str = Field(..., pattern=r"^REQ-\d{3,}$")
    target_section_id: str = Field(..., pattern=r"^SEC-[A-Z0-9_-]{2,48}$")
    target_section_no: str | None = Field(default=None, pattern=r"^\d+(?:\.\d+){0,5}$")
    binding_status: Literal["valid", "stale_needs_recheck", "broken_deleted"]
    heading_title: str = Field(..., min_length=1, max_length=160)
    response_text: str = Field(..., min_length=1)
    cited_evidence_ids: list[str] = Field(default_factory=list)
    verification_status: str
    open_placeholders: list[str] = Field(default_factory=list)


class DocxDeviationRow(ProtocolPhase2Model):
    req_id: str = Field(..., pattern=r"^REQ-\d{3,}$")
    req_title: str
    claimed_compliance: str
    target_section_no: str | None = Field(default=None, pattern=r"^\d+(?:\.\d+){0,5}$")
    cited_evidence_ids: list[str] = Field(default_factory=list)
    deviation_note: str = ""


class DocxExportContract(ProtocolPhase2Model):
    """Canonical `.docx` export snapshot contract ."""

    project_id: str
    lot_id: str
    pack_id: str
    pack_version: str
    run_id: str
    ledger_revision: int = Field(..., ge=1)
    outline_revision: int = Field(..., ge=1)
    export_profile_id: str = Field(..., pattern=r"^[a-z0-9_-]{2,64}$")
    template_id: str = Field(..., pattern=r"^[a-z0-9_-]{2,64}$")
    release_mode: Literal["formal", "review_draft"]
    cp4_approved: bool
    cp5_approved: bool
    blocking_finding_count: int = Field(..., ge=0)
    sections: list[DocxExportSectionEntry] = Field(..., min_length=1)
    deviation_table: list[DocxDeviationRow] = Field(default_factory=list)
    watermark_notice: str | None = None
    artifact_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_export_invariants(self) -> "DocxExportContract":
        if self.release_mode == "review_draft" and not self.watermark_notice:
            raise ValueError("审阅副本导出必须标明 watermark_notice（用途与缺项提示）")
        return self


def validate_docx_export_readiness(contract: DocxExportContract) -> list[str]:
    """Return deterministic blocker codes preventing `.docx` export (empty list = allowed)."""
    blockers: list[str] = []
    if contract.release_mode == "formal":
        if not contract.cp4_approved or not contract.cp5_approved:
            blockers.append("EXPORT_CHECKPOINT_NOT_APPROVED")
        if contract.blocking_finding_count > 0:
            blockers.append("EXPORT_BLOCKING_FINDINGS_OPEN")
    section_no_by_req: dict[str, str | None] = {}
    for sec in contract.sections:
        section_no_by_req[sec.req_id] = sec.target_section_no
        if sec.binding_status == "broken_deleted":
            blockers.append(f"SECTION_BACKFILL_BROKEN:{sec.draft_id}")
        elif sec.binding_status == "stale_needs_recheck" and contract.release_mode == "formal":
            blockers.append(f"SECTION_BACKFILL_STALE:{sec.draft_id}")
        found_placeholders = extract_explicit_placeholders(sec.response_text)
        if contract.release_mode == "formal" and (found_placeholders or sec.open_placeholders):
            blockers.append(f"UNRESOLVED_PLACEHOLDER_BLOCKER:{sec.draft_id}")
    for row in contract.deviation_table:
        expected_no = section_no_by_req.get(row.req_id)
        if row.target_section_no != expected_no:
            blockers.append(f"DEVIATION_SECTION_NO_DRIFT:{row.req_id}")
    return blockers
