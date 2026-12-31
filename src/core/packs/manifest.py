"""Domain Pack manifest contract & safe UI/API catalog projection.

Manifest contract and validation rules:
- Backward-compatible with Phase 1 manifests (`manifest_schema_version="1.0"` default).
- Enforces fail-closed validation on unknown schema versions, untrusted runtime/validator
  references, unauthorized tool declarations, and unsafe UI column / export declarations.
- Projects strictly whitelisted metadata (`SafePackCatalogItem`) for API/Web/MCP consumers.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ModelTier = Literal["fast", "extract", "draft", "review"]
ManifestSchemaVersion = Literal["1.0", "2.0"]
PackCapability = Literal[
    "skills",
    "general",
    "workflow",
    "assets",
    "placeholders",
    "export",
    "section_rewrite",
    "addendum_rerun",
]
UiColumnValueType = Literal[
    "text",
    "badge",
    "code",
    "date",
    "number",
    "status",
    "list_short",
]

TRUSTED_RUNTIME_IDS: frozenset[str] = frozenset({"bidding", "general"})
TRUSTED_VALIDATOR_PROFILES: frozenset[str] = frozenset({"bidding", "general"})
TRUSTED_RUNTIME_MODULES: dict[str, str] = {
    "bidding": "packs.bidding.runtime",
    "general": "packs.general.runtime",
}
TRUSTED_VALIDATOR_MODULES: dict[str, str] = {
    "bidding": "packs.bidding.validators",
    "general": "packs.general.validators",
}
TRUSTED_OUTPUT_SCHEMAS: dict[str, tuple[str, str]] = {
    "packs.bidding.schemas:IntakeManifestOutput": ("packs.bidding.schemas", "IntakeManifestOutput"),
    "packs.bidding.schemas:ClauseExtractionOutput": ("packs.bidding.schemas", "ClauseExtractionOutput"),
    "packs.bidding.schemas:SelectionEvidenceOutput": ("packs.bidding.schemas", "SelectionEvidenceOutput"),
    "packs.bidding.schemas:DraftingOutput": ("packs.bidding.schemas", "DraftingOutput"),
    "packs.bidding.schemas:FinalReviewOutput": ("packs.bidding.schemas", "FinalReviewOutput"),
    "packs.general.schemas:GeneralAnswer": ("packs.general.schemas", "GeneralAnswer"),
}
TRUSTED_EXPORT_TEMPLATE_IDS: frozenset[str] = frozenset(
    {
        "bidding_response_standard_v1",
        "bidding_review_summary_v1",
        "vendor_materials_checklist_v1",
        "generic_review_summary_v1",
    }
)
TRUSTED_ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        # General free mode
        "load_skill",
        "read_user_workspace_file",
        "write_scratch_note",
        # Workflow read/suggest/validate tools (read-only originals, no shell/network)
        "read_original_readonly",
        "search_project_fts",
        "query_project_ledger",
        "save_ai_suggestion_to_ledger",
        "run_deterministic_validators",
        # Phase 2 managed tools
        "query_project_assets",
        "fill_placeholder",
        "rewrite_draft_section",
        "export_docx_artifact",
    }
)

FORBIDDEN_UI_FIELD_KEYS: frozenset[str] = frozenset(
    {
        "ext_json",
        "body_json",
        "raw_text",
        "file_path",
        "host_path",
        "storage_path",
        "relative_path",
        "api_key",
        "token",
        "secret",
        "password",
        "dsn",
    }
)

_UNSAFE_TEXT_RE = re.compile(
    r"(<\s*/?\s*[a-zA-Z]|javascript:|data:|vbscript:|https?://|\.\./|\.\.\\)",
    re.IGNORECASE,
)


def _reject_unsafe_ui_text(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空白")
    if _UNSAFE_TEXT_RE.search(stripped):
        raise ValueError(f"{field_name} 禁止包含 HTML、脚本、URL 或路径穿越字符")
    return stripped


class StageSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage_num: int = Field(..., ge=1, le=20)
    stage_id: str = Field(..., pattern=r"^[a-z0-9_]+$")
    display_name: str = Field(..., min_length=1, max_length=80)
    exec_node: str = Field(..., pattern=r"^stage_\d+_exec$")
    gate_node: str = Field(..., pattern=r"^stage_\d+_gate$")
    checkpoint_id: str = Field(..., pattern=r"^CP\d+$")
    skill_name: str = Field(..., pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")
    prompt_file: str = Field(..., min_length=1, max_length=160)
    output_schema_ref: str = Field(..., min_length=3, max_length=160)
    model_tier: ModelTier
    validators: list[str] = Field(default_factory=list)
    allowed_return_stages: list[int] = Field(default_factory=list)

    @field_validator("display_name")
    @classmethod
    def validate_display_name(cls, v: str) -> str:
        return _reject_unsafe_ui_text(v, "stage.display_name")

    @field_validator("prompt_file")
    @classmethod
    def validate_prompt_file(cls, v: str) -> str:
        if v.startswith("/") or "\\" in v or ".." in v.split("/"):
            raise ValueError("prompt_file 必须是 pack 内的安全相对路径")
        if not v.startswith("prompts/") or not v.endswith(".md"):
            raise ValueError("prompt_file 必须位于 prompts/*.md")
        return v


class UiColumnSpec(BaseModel):
    """Whitelisted dynamic UI column declaration."""

    model_config = ConfigDict(extra="forbid")

    field_key: str = Field(..., pattern=r"^[a-z][a-z0-9_]{0,63}$")
    label: str = Field(..., min_length=1, max_length=40)
    value_type: UiColumnValueType = "text"
    max_display_chars: int = Field(default=120, ge=8, le=240)
    item_kinds: list[str] = Field(default_factory=list)

    @field_validator("field_key")
    @classmethod
    def reject_forbidden_field_key(cls, v: str) -> str:
        if v in FORBIDDEN_UI_FIELD_KEYS or any(
            token in v for token in ("secret", "token", "password", "path", "ext_json", "body_json")
        ):
            raise ValueError(f"ui_columns 禁止暴露敏感或原始 JSON 字段: {v}")
        return v

    @field_validator("label")
    @classmethod
    def validate_label(cls, v: str) -> str:
        return _reject_unsafe_ui_text(v, "ui_columns.label")

    @field_validator("item_kinds")
    @classmethod
    def validate_item_kinds(cls, v: list[str]) -> list[str]:
        for kind in v:
            if not re.match(r"^[a-z][a-z0-9_]{0,47}$", kind):
                raise ValueError(f"非法 item_kind: {kind}")
        return v


class ExportProfileSpec(BaseModel):
    """Managed export profile bound to a trusted template ID (no host paths/URLs)."""

    model_config = ConfigDict(extra="forbid")

    profile_id: str = Field(..., pattern=r"^[a-z0-9_-]{2,64}$")
    display_name: str = Field(..., min_length=1, max_length=80)
    format: Literal["docx", "markdown", "json"] = "docx"
    template_id: str = Field(..., pattern=r"^[a-z0-9_-]{2,64}$")
    requires_completed_run: bool = True
    allow_review_copy: bool = True

    @field_validator("display_name")
    @classmethod
    def validate_display_name(cls, v: str) -> str:
        return _reject_unsafe_ui_text(v, "export_profiles.display_name")

    @field_validator("template_id")
    @classmethod
    def validate_template_id(cls, v: str) -> str:
        if v not in TRUSTED_EXPORT_TEMPLATE_IDS:
            raise ValueError(f"未注册的受管导出模板 ID: {v}")
        return v


class SafeStageProjection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage_num: int = Field(..., ge=1, le=20)
    stage_id: str
    title: str
    gate_type: str
    allowed_return_stages: list[int] = Field(default_factory=list)


class SafePackCatalogItem(BaseModel):
    """Safe, whitelisted Pack projection exposed to API/MCP consumers."""

    model_config = ConfigDict(extra="forbid")

    manifest_schema_version: ManifestSchemaVersion
    pack_id: str
    version: str
    display_name: str
    mode: Literal["free", "workflow"]
    description: str
    content_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    capabilities: list[PackCapability] = Field(default_factory=list)
    stages: list[SafeStageProjection] = Field(default_factory=list)
    ui_columns: list[UiColumnSpec] = Field(default_factory=list)
    export_profiles: list[ExportProfileSpec] = Field(default_factory=list)


class PackManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest_schema_version: ManifestSchemaVersion = "1.0"
    pack_id: str = Field(..., pattern=r"^[a-z0-9_-]+$")
    version: str = Field(..., pattern=r"^\d+\.\d+\.\d+$")
    display_name: str = Field(..., min_length=1, max_length=120)
    mode: Literal["free", "workflow"]
    description: str = Field(..., max_length=500)
    isolate_from_project_ledgers: bool = False
    allow_skill_shell_exec: Literal[False] = False
    allowed_tools: list[str]
    runtime_id: str | None = Field(default=None, pattern=r"^[a-z0-9_-]+$")
    validator_profile_id: str | None = Field(default=None, pattern=r"^[a-z0-9_-]+$")
    capabilities: list[PackCapability] = Field(default_factory=list)
    ui_columns: list[UiColumnSpec] = Field(default_factory=list)
    export_profiles: list[ExportProfileSpec] = Field(default_factory=list)
    stages: list[StageSpec] = Field(default_factory=list)

    @field_validator("display_name", "description")
    @classmethod
    def validate_safe_text(cls, v: str) -> str:
        return _reject_unsafe_ui_text(v, "manifest text")

    @field_validator("allowed_tools")
    @classmethod
    def validate_allowed_tools(cls, v: list[str]) -> list[str]:
        unknown = [tool for tool in v if tool not in TRUSTED_ALLOWED_TOOLS]
        if unknown:
            raise ValueError(f"Pack 声明了未授权或越权工具: {unknown}")
        return v

    @field_validator("runtime_id")
    @classmethod
    def validate_runtime_id(cls, v: str | None) -> str | None:
        if v is not None and v not in TRUSTED_RUNTIME_IDS:
            raise ValueError(f"未注册的受信任运行时 ID: {v}")
        return v

    @field_validator("validator_profile_id")
    @classmethod
    def validate_validator_profile_id(cls, v: str | None) -> str | None:
        if v is not None and v not in TRUSTED_VALIDATOR_PROFILES:
            raise ValueError(f"未注册的受信任校验规则集 ID: {v}")
        return v

    @model_validator(mode="after")
    def validate_mode_consistency(self) -> "PackManifest":
        if self.mode == "workflow" and not self.stages:
            raise ValueError("workflow 模式必须至少声明 1 个 stage")
        if self.mode == "free" and not self.isolate_from_project_ledgers:
            raise ValueError("free 模式必须开启 isolate_from_project_ledgers=True（FR-020）")
        if self.mode == "free" and any(
            cap in {"workflow", "assets", "placeholders", "section_rewrite", "addendum_rerun"}
            for cap in self.capabilities
        ):
            raise ValueError("free 模式不得声明项目台账或工作流写能力")
        if self.stages:
            nums = [stage.stage_num for stage in self.stages]
            if nums != list(range(1, len(nums) + 1)):
                raise ValueError("stages 必须从 1 开始连续编号")
            for stage in self.stages:
                for ret in stage.allowed_return_stages:
                    if ret < 1 or ret >= stage.stage_num:
                        raise ValueError(
                            f"阶段 {stage.stage_num} 的 allowed_return_stages 含非法回退目标 {ret}"
                        )
        col_keys = [col.field_key for col in self.ui_columns]
        if len(col_keys) != len(set(col_keys)):
            raise ValueError("ui_columns 中存在重复 field_key")
        profile_ids = [profile.profile_id for profile in self.export_profiles]
        if len(profile_ids) != len(set(profile_ids)):
            raise ValueError("export_profiles 中存在重复 profile_id")
        return self

    def stage(self, stage_num: int) -> StageSpec:
        for stage in self.stages:
            if stage.stage_num == stage_num:
                return stage
        raise KeyError(stage_num)

    def effective_capabilities(self) -> list[PackCapability]:
        if self.capabilities:
            return list(dict.fromkeys(self.capabilities))
        if self.mode == "free":
            return ["skills", "general"]
        return ["skills", "workflow"]

    def to_safe_catalog_item(self, *, content_digest: str | None = None) -> SafePackCatalogItem:
        return SafePackCatalogItem(
            manifest_schema_version=self.manifest_schema_version,
            pack_id=self.pack_id,
            version=self.version,
            display_name=self.display_name,
            mode=self.mode,
            description=self.description,
            content_digest=content_digest,
            capabilities=self.effective_capabilities(),
            stages=[
                SafeStageProjection(
                    stage_num=stage.stage_num,
                    stage_id=stage.stage_id,
                    title=stage.display_name,
                    gate_type=stage.checkpoint_id,
                    allowed_return_stages=list(stage.allowed_return_stages),
                )
                for stage in self.stages
            ],
            ui_columns=list(self.ui_columns),
            export_profiles=list(self.export_profiles),
        )
