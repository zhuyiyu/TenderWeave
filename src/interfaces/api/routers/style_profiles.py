"""REQ-13 writing style profiles API routes (multipart upload, org-isolated)."""
from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from core.errors import InvalidInputError
from interfaces.api.dependencies import _require_auth, _scope
from interfaces.api.upload_stream import stream_upload_to_private_file


class StyleConfirmBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approve_rule_ids: list[str] = Field(default_factory=list)
    reject_rule_ids: list[str] = Field(default_factory=list)


class StyleProfileCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    layer: Literal["personal_base", "industry_pack"] = "personal_base"
    industry_tag: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=1000)
    is_default: bool = False
    status: Literal["draft", "active", "archived"] = "active"


class StyleProfilePatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=120)
    industry_tag: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    layer: Literal["personal_base", "industry_pack"] | None = None
    status: Literal["draft", "active", "archived"] | None = None
    is_default: bool | None = None


class StyleRuleCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rule_id: str | None = Field(default=None, max_length=80)
    profile_id: str | None = None
    dimension: Literal["de_ai_tone", "writing_structure", "deviation_phrasings"] = "writing_structure"
    rule_text: str = Field(min_length=1, max_length=2000)
    anti_pattern: str = Field(default="", max_length=1000)
    sanitized_example: str = Field(default="", max_length=1000)
    source_kind: Literal["historical_bids", "project_harvest", "manual"] = "manual"
    status: Literal["pending_confirm", "confirmed", "rejected"] = "confirmed"


class StyleRulePatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dimension: Literal["de_ai_tone", "writing_structure", "deviation_phrasings"] | None = None
    rule_text: str | None = Field(default=None, min_length=1, max_length=2000)
    anti_pattern: str | None = Field(default=None, max_length=1000)
    sanitized_example: str | None = Field(default=None, max_length=1000)
    status: Literal["pending_confirm", "confirmed", "rejected"] | None = None


class StyleBindBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: str


def register(router: APIRouter, service: Any) -> None:
    wb = service.workbench

    @router.get("/api/v1/style/profiles")
    def list_profiles(layer: str | None = Query(default=None),
                      status: str | None = Query(default=None),
                      actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return {"items": wb.style_list_profiles(layer=layer, status=status, actor=actor),
                "actor": actor.operator}

    @router.get("/api/v1/style/profiles/{profile_id}")
    def show_profile(profile_id: str, actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.style_show_profile(profile_id, actor=actor)

    @router.post("/api/v1/style/learn")
    async def learn(
        request: Request,
        layer: str = Form("personal_base"),
        industry_tag: str = Form(""),
        profile_id: str | None = Form(None),
        dry_run: bool = Form(False),
        files: list[UploadFile] = File(...),
        actor: Any = Depends(_require_auth),
    ) -> dict[str, Any]:
        if len(files) < 1 or len(files) > 10:
            raise InvalidInputError("风格学习每批必须上传 1 至 10 个文件", field="files")
        limits = getattr(request.state, "document_limits", None)
        if limits is None:
            try:
                raw_limits = service.settings.hard_limits()
            except Exception:
                raw_limits = {"large_upload_bytes": 1024 * 1024 * 1024}
            max_bytes = int(raw_limits.get("large_upload_bytes") or 1024 * 1024 * 1024)
        else:
            max_bytes = int(getattr(limits, "large_upload_bytes", 1024 * 1024 * 1024))
        org_id = str(getattr(actor, "org_id", "default") or "default")
        staging = service.projects_root / "_staging" / "style" / org_id / uuid.uuid4().hex
        staged_paths: list[Path] = []
        try:
            for upload in files:
                filename = upload.filename or "sample.txt"
                suffix = Path(filename).suffix.lower()
                if suffix == ".docm":
                    raise InvalidInputError("拒绝接收含宏 .docm 样本", code="DOCX_SANITIZE_UNSUPPORTED", field="files")
                if suffix not in {".docx", ".pdf", ".txt", ".md"}:
                    raise InvalidInputError("仅支持 .docx/.pdf/.txt/.md 风格样本", field="files")
                staged, _size, _sha = stream_upload_to_private_file(
                    upload, staging, max_bytes=max_bytes, suffix=suffix)
                staged_paths.append(staged)
                if suffix == ".docx":
                    from core.security.ooxml_document import open_safe_docx_path

                    archive = open_safe_docx_path(staged)
                    archive.close()
            return await run_in_threadpool(
                wb.style_learn_from_bid_paths, actor, inputs=staged_paths, layer=layer,
                industry_tag=industry_tag, profile_id=profile_id, org_id=org_id, dry_run=dry_run)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

    @router.post("/api/v1/style/profiles/{profile_id}/confirm")
    def confirm(profile_id: str, body: StyleConfirmBody,
                actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.style_confirm_rules(actor, profile_id=profile_id, **body.model_dump())

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/style/bind")
    def bind(project_id: str, lot_id: str, body: StyleBindBody,
             actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.style_bind_profile(_scope(project_id, lot_id), actor, body.profile_id)

    @router.post("/api/v1/style/profiles", status_code=201)
    def create_profile(body: StyleProfileCreateBody,
                       actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.style_create_profile(actor, payload=body.model_dump())

    @router.patch("/api/v1/style/profiles/{profile_id}")
    def update_profile(profile_id: str, body: StyleProfilePatchBody,
                       actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.style_update_profile(actor, profile_id,
                                       payload=body.model_dump(exclude_none=True))

    @router.delete("/api/v1/style/profiles/{profile_id}")
    def delete_profile(profile_id: str,
                       actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.style_delete_profile(actor, profile_id)

    @router.post("/api/v1/style/profiles/{profile_id}/rules", status_code=201)
    def create_rule(profile_id: str, body: StyleRuleCreateBody,
                    actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        payload = body.model_dump()
        if payload.get("profile_id") and payload["profile_id"] != profile_id:
            raise InvalidInputError("规则 profile_id 与路径不一致", field="profile_id")
        payload.pop("profile_id", None)
        rule_id = payload.pop("rule_id", None) or ""
        return wb.style_create_rule(actor, profile_id, rule_id, payload=payload)

    @router.post("/api/v1/style/profiles/{profile_id}/rules/{rule_id}", status_code=201)
    def create_rule_id(profile_id: str, rule_id: str, body: StyleRuleCreateBody,
                       actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        payload = body.model_dump()
        if payload.get("profile_id") and payload["profile_id"] != profile_id:
            raise InvalidInputError("规则 profile_id 与路径不一致", field="profile_id")
        payload.pop("profile_id", None)
        payload.pop("rule_id", None)
        return wb.style_create_rule(actor, profile_id, rule_id, payload=payload)

    @router.patch("/api/v1/style/profiles/{profile_id}/rules/{rule_id}")
    def update_rule(profile_id: str, rule_id: str, body: StyleRulePatchBody,
                    actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.style_update_rule(actor, profile_id, rule_id,
                                    payload=body.model_dump(exclude_none=True))

    @router.delete("/api/v1/style/profiles/{profile_id}/rules/{rule_id}")
    def delete_rule(profile_id: str, rule_id: str,
                    actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.style_delete_rule(actor, profile_id, rule_id)
