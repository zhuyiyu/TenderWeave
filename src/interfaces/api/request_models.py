"""API request DTOs shared with the compatibility entry point."""

from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, SecretStr


class PairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=22, max_length=22, pattern=r"^[A-Za-z0-9_-]{22}$")


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str
    password: SecretStr


class LotCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lot_id: str
    name: str


class AssetCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: str | None = None
    asset_type: str
    name: str
    version: str
    valid_from: str | None = None
    valid_until: str | None = None
    covered_models: list[str] = Field(default_factory=list)
    source_doc_id: str | None = None
    ext_json: dict[str, Any] = Field(default_factory=dict)
    operation_key: str


class BatchFillBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[Any]


class AssetArchiveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_key: str


class SectionRewriteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    operation_key: str
    section_path: str
    target_section_no: str
    new_text: str


class CheckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stage: int | None = None
    item_ids: list[str] = Field(default_factory=list)


class AddendumBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_key: str
    addendum_source_doc_id: str
    target_req_ids: list[str] = Field(min_length=1)
    reason: str = Field(min_length=2, max_length=500)
    addendum_source_version: str | None = Field(
        default=None,
        description="已登记来源的业务版次标签，必须匹配 GET /sources 的 version_label（非整数 version）",
    )
    addendum_source_sha256: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    targets: list[dict[str, Any]] = Field(default_factory=list)


class ArtifactExportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str
    operation_key: str
    export_mode: Literal["formal", "review_draft"] = "formal"
    title: str = "投标应答文件（审核导出）"
    confirm_open_marks: bool = False
    expected_marks_revision: int | None = None
    export_profile_id: Literal[
        "bidding_response_docx", "vendor_materials_checklist_docx"
    ] | None = None
    confirmed_owner_ids: list[str] | None = None
    vendor_label: str | None = None
    unlabelled_only: bool = False
    salutation: str | None = None


class SessionTurnBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=20000)
    skill_names: list[str] = Field(default_factory=list)
