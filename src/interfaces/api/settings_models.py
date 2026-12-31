"""Settings DTOs split out of the router to keep the adapter bounded."""

from __future__ import annotations

from typing import Annotated, Any, Literal
from unicodedata import category

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    FieldSerializationInfo,
    SecretStr,
    field_serializer,
    model_validator,
)

from core.plugins import DOCLING_ENABLED
from core.services.writing_prompts import MAX_CHARS


def inline_model_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Inline local Pydantic definitions for schemas embedded in OpenAPI."""
    schema = model.model_json_schema()
    definitions = schema.pop("$defs", {})

    def expand(value: Any) -> Any:
        if isinstance(value, list):
            return [expand(item) for item in value]
        if not isinstance(value, dict):
            return value
        ref = value.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            name = ref.removeprefix("#/$defs/")
            return {**expand(definitions[name]), **expand({k: v for k, v in value.items() if k != "$ref"})}
        if "propertyName" in value and "mapping" in value:
            # Discriminator mappings point at definitions that are now inlined.
            # Keep the discriminator and the expanded oneOf schemas without
            # leaving dangling mapping targets in the document.
            return {key: expand(item) for key, item in value.items() if key != "mapping"}
        return {key: expand(item) for key, item in value.items()}

    return expand(schema)


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    @model_validator(mode="before")
    @classmethod
    def reject_explicit_null(cls, value: object) -> object:
        if isinstance(value, dict):
            allowed_null = {
                "writing_prompts.chapter_draft",
                "writing_prompts.commercial_draft",
                "writing_prompts.inline_rewrite",
                "writing_prompts.outline_gen",
                "writing_prompts.deviation_draft",
                "review_visual_consent",
                "context_window",
                "max_output_tokens",
            }
            if any(
                item is None and key not in allowed_null and not key.startswith("models.")
                for key, item in value.items()
            ):
                raise ValueError("null is not a settings input")
        return value


_CatalogPrefix = Annotated[str, Field(min_length=1, max_length=128)]
_CatalogAction = Literal["enable", "disable", "block"]


class _CatalogBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class CatalogPrefixRule(_CatalogBody):
    prefix: _CatalogPrefix
    action: _CatalogAction


class CatalogPolicy(_CatalogBody):
    allow_prefixes: list[_CatalogPrefix] = Field(default_factory=list, max_length=32)
    prefix_rules: list[CatalogPrefixRule] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def unique_prefixes(self) -> CatalogPolicy:
        if len(self.allow_prefixes) != len(set(self.allow_prefixes)):
            raise ValueError("duplicate allow prefix")
        prefixes = [item.prefix for item in self.prefix_rules]
        if len(prefixes) != len(set(prefixes)):
            raise ValueError("duplicate prefix rule")
        return self


class _Follow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    mode: Literal["follow"]


class _Selected(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    mode: Literal["selected"]
    provider_id: Annotated[str, Field(min_length=1, max_length=128)]
    model_id: Annotated[str, Field(min_length=1, max_length=128)]


class _Unassigned(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    mode: Literal["unassigned"]


class _VisionConfirmation(_CatalogBody):
    confirmed: bool
    notice_version: Literal["d050-v1", "d066-v2"]
    provider_id: Annotated[str, Field(min_length=1, max_length=128)]
    model_id: Annotated[str, Field(min_length=1, max_length=128)]
    target: Annotated[str, Field(min_length=1)]


class _ReviewVisualConsent(_CatalogBody):
    confirmed: bool
    notice_version: Literal["d066-v3"]
    provider_id: Annotated[str, Field(min_length=1, max_length=128)]
    model_id: Annotated[str, Field(min_length=1, max_length=128)]
    target: Annotated[str, Field(min_length=1)]


class _DocumentParserProbe(_Body):
    kind: Literal["docling", "mineru"]
    base_url: str | None = Field(default=None, max_length=2048)
    protocol: str | None = Field(default=None, max_length=64)
    credential: str | None = Field(default=None, max_length=8192, repr=False)
    api_key: str | None = Field(default=None, max_length=8192, repr=False)


_SERVICE_INPUT = object()


def _model_id(value: str) -> str:
    if any(char.isspace() or category(char) in {"Cc", "Cf"} for char in value):
        raise ValueError("invalid model identifier")
    return value


def _provider_name(value: str) -> str:
    if any(category(char) == "Cc" for char in value) or not 1 <= len(value.strip()) <= 64:
        raise ValueError("invalid provider name")
    return value


def _client_ua(value: str) -> str:
    if "  " in value.strip():
        raise ValueError("invalid user agent")
    return value


def _confirm(value: bool) -> bool:
    if value is not True:
        raise ValueError("confirmation is required")
    return value


_ModelId = Annotated[str, Field(min_length=1, max_length=128), AfterValidator(_model_id)]
_ProviderId = Annotated[str, Field(min_length=1, max_length=128)]
_Name = Annotated[str, AfterValidator(_provider_name)]
_NonEmptyString = Annotated[str, Field(min_length=1)]
_Confirm = Annotated[bool, AfterValidator(_confirm)]
_UserAgent = Annotated[str, Field(max_length=128, pattern=r"^[A-Za-z0-9._/+:() -]*$"), AfterValidator(_client_ua)]
_Preset = Literal[
    "builtin_gateway", "openai", "deepseek_preset", "dashscope", "zhipu", "ollama", "vllm", "openai_compatible"
]
_Capability = Literal["chat", "reasoning", "vision", "long_context"]
_ProviderField = Literal["name", "base_url", "enabled", "allow_no_key", "catalog_policy"]


class _Credential(_Body):
    api_key_action: Literal["keep", "replace", "clear"] | None = None
    api_key: SecretStr | None = Field(default=None, min_length=1, max_length=512, repr=False)

    @field_serializer("api_key", when_used="unless-none")
    def serialize_key(self, value: SecretStr, info: FieldSerializationInfo) -> str:
        return value.get_secret_value() if info.context is _SERVICE_INPUT else str(value)

    @model_validator(mode="after")
    def validate_action(self) -> _Credential:
        if self.api_key_action == "replace":
            key = self.api_key.get_secret_value() if self.api_key is not None else ""
            if not key.strip() or any(not " " <= char <= "~" for char in key):
                raise ValueError("invalid credential")
        elif self.api_key is not None:
            raise ValueError("replacement action is required")
        return self


_ModelSelection = Annotated[_Follow | _Selected, Field(discriminator="mode")]
_OptionalModelSelection = Annotated[_Unassigned | _Selected, Field(discriminator="mode")]


class _OcrDraft(_Body):
    docling_enabled: bool | None = Field(None, alias=DOCLING_ENABLED)
    mode: Literal["disabled", "docling_http", "vision_model"] | None = Field(None, alias="ocr.mode")
    docling_base_url: _NonEmptyString | None = Field(None, alias="ocr.docling.base_url")
    docling_protocol: Literal["bridge_v1", "docling_serve_v1", "docling_serve_async_v1"] | None = Field(
        None, alias="ocr.docling.protocol"
    )
    vision: _ModelSelection | None = Field(None, alias="ocr.vision")
    allow_external_send: bool | None = Field(None, alias="ocr.allow_external_send")
    dpi: int | None = Field(None, alias="ocr.dpi", ge=200, le=300)
    max_pages: int | None = Field(None, alias="ocr.max_pages", ge=1, le=600)
    language: Literal["zh_en", "zh", "en"] | None = Field(None, alias="ocr.language")
    page_timeout_secs: int | None = Field(None, alias="ocr.page_timeout_secs", ge=10, le=300)


class _Overrides(_OcrDraft):
    general: _ModelSelection | None = Field(None, alias="models.general")
    fast: _ModelSelection | None = Field(None, alias="models.fast")
    extract: _ModelSelection | None = Field(None, alias="models.extract")
    draft: _ModelSelection | None = Field(None, alias="models.draft")
    review: _ModelSelection | None = Field(None, alias="models.review")
    main: _ModelSelection | None = Field(None, alias="models.main")
    tender_parse: _ModelSelection | None = Field(None, alias="models.tender_parse")
    vendor_verify: _ModelSelection | None = Field(None, alias="models.vendor_verify")
    deviation: _ModelSelection | None = Field(None, alias="models.deviation")
    draft_rewrite: _ModelSelection | None = Field(None, alias="models.draft_rewrite")
    bid_review: _ModelSelection | None = Field(None, alias="models.bid_review")
    copilot: _ModelSelection | None = Field(None, alias="models.copilot")
    stage_1: _ModelSelection | None = Field(None, alias="models.stage.1")
    stage_2: _ModelSelection | None = Field(None, alias="models.stage.2")
    stage_3: _ModelSelection | None = Field(None, alias="models.stage.3")
    stage_4: _ModelSelection | None = Field(None, alias="models.stage.4")
    stage_5: _ModelSelection | None = Field(None, alias="models.stage.5")
    model_vision: _ModelSelection | None = Field(None, alias="models.vision")
    embedding: _OptionalModelSelection | None = Field(None, alias="models.embedding")
    rerank: _OptionalModelSelection | None = Field(None, alias="models.rerank")
    chunk_target_chars: int | None = Field(None, alias="retrieval.chunk_target_chars", ge=200, le=2600)
    chunk_overlap_percent: int | None = Field(None, alias="retrieval.chunk_overlap_percent", ge=0, le=25)
    top_k: int | None = Field(None, alias="retrieval.top_k", ge=1, le=20)
    timeout_secs: int | None = Field(None, alias="models.timeout_secs", ge=10, le=600)
    max_retries: int | None = Field(None, alias="models.max_retries", ge=0, le=3)
    client_ua: _UserAgent | None = Field(None, alias="models.client_ua")
    upload_mb: int | None = Field(None, alias="documents.upload_mb", ge=1)
    large_upload_mb: int | None = Field(None, alias="documents.large_upload_mb", ge=1)
    expanded_mb: int | None = Field(None, alias="documents.expanded_mb", ge=10)
    theme: Literal["system", "light", "dark"] | None = Field(None, alias="workbench.theme")
    show_onboarding: bool | None = Field(None, alias="workbench.show_onboarding")
    collapse_error_details: bool | None = Field(None, alias="workbench.collapse_error_details")
    deviation_export_default: Literal["strict", "working"] | None = Field(
        None, alias="workbench.deviation_export_default"
    )
    word_export_default: Literal["auto", "review_draft"] | None = Field(None, alias="workbench.word_export_default")
    repeat_table_header: bool | None = Field(None, alias="workbench.repeat_table_header")
    editor_default_view: Literal["editor", "preview"] | None = Field(None, alias="workbench.editor_default_view")
    retrieval_enabled: bool | None = Field(None, alias="retrieval.enabled")
    fresh_review_full: _ModelSelection | None = Field(None, alias="models.fresh_review_full")
    parsing_engine_policy: Literal["auto_hybrid", "vision_only", "offline_docling", "mineru_http"] | None = Field(
        None, alias="parsing.engine_policy"
    )
    parsing_vision_concurrency: int | None = Field(None, alias="parsing.vision.concurrency", ge=1, le=6)
    plugins_mineru_enabled: bool | None = Field(None, alias="plugins.mineru.enabled")
    parsing_mineru_protocol: Literal["mineru_cloud_v4", "mineru_selfhosted_v1"] | None = Field(
        None, alias="parsing.mineru.protocol"
    )
    parsing_mineru_base_url: str | None = Field(None, alias="parsing.mineru.base_url", max_length=2048)
    rag_rerank_enabled: bool | None = Field(None, alias="rag.rerank.enabled")
    rag_synonyms_custom_json: str | None = Field(None, alias="rag.synonyms.custom_json", max_length=100_000)
    writing_chapter_draft: str | None = Field(None, alias="writing_prompts.chapter_draft", max_length=MAX_CHARS)
    writing_commercial_draft: str | None = Field(None, alias="writing_prompts.commercial_draft", max_length=MAX_CHARS)
    writing_inline_rewrite: str | None = Field(None, alias="writing_prompts.inline_rewrite", max_length=MAX_CHARS)
    writing_outline_gen: str | None = Field(None, alias="writing_prompts.outline_gen", max_length=MAX_CHARS)
    writing_deviation_draft: str | None = Field(None, alias="writing_prompts.deviation_draft", max_length=MAX_CHARS)


_SETTING_KEYS = frozenset(field.alias for field in _Overrides.model_fields.values())


class _Put(_Body):
    overrides: _Overrides | None = None
    reset_keys: list[str] = Field(default_factory=list, max_length=len(_SETTING_KEYS))
    docling_credential: _Credential | None = None
    mineru_credential: _Credential | None = None
    vision_confirmation: _VisionConfirmation | None = None
    review_visual_consent: _ReviewVisualConsent | None = None

    @model_validator(mode="after")
    def validate_reset_keys(self) -> _Put:
        keys = set(self.reset_keys)
        if keys - _SETTING_KEYS:
            raise ValueError("unknown setting to reset")
        if self.overrides is not None and keys.intersection(
            self.overrides.model_dump(exclude_unset=True, by_alias=True)
        ):
            raise ValueError("setting cannot be changed and reset together")
        return self


class _ModelUpsert(_Body):
    model_id: _ModelId
    alias: str | None = Field(None, max_length=64)
    enabled: bool | None = None
    capabilities: list[_Capability] | None = Field(None, max_length=4)
    origin: Literal["manual", "fetched"] | None = None
    context_window: int | None = Field(None, ge=1024, le=100_000_000)
    max_output_tokens: int | None = Field(None, ge=1, le=10_000_000)


class _ProviderFields(_Credential):
    name: _Name | None = None
    base_url: _NonEmptyString | None = None
    enabled: bool | None = None
    allow_no_key: bool | None = None
    catalog_policy: CatalogPolicy | None = None
    upsert_models: list[_ModelUpsert] | None = Field(None, max_length=512)


class _ProviderDraft(_ProviderFields):
    preset: _Preset | None = None


class _CreateProvider(_ProviderFields):
    preset: _Preset


class _UpdateProvider(_ProviderFields):
    remove_model_ids: list[_ModelId] | None = Field(None, max_length=512)
    reset_fields: list[_ProviderField] | None = Field(None, max_length=4)
    confirm_affected: bool | None = None


class _FetchModels(_Body):
    provider_id: _ProviderId | None = None
    draft: _ProviderDraft | None = None


class _TestProvider(_FetchModels):
    model_id: _ModelId | None = None
    test_model_id: _ModelId | None = None


class _TestOcr(_Body):
    draft: _OcrDraft | None = None
    docling_credential: _Credential | None = None
    vision_confirmation: _VisionConfirmation | None = None


class _Reset(_Body):
    scope: Literal["all"]
    confirm: _Confirm
    vision_confirmation: _VisionConfirmation | None = None


_FIELDS = frozenset(
    _SETTING_KEYS
    | {
        "if_match",
        "confirm_affected",
        "overrides",
        "reset_keys",
        "docling_credential",
        "mineru_credential",
        "vision_confirmation",
        "review_visual_consent",
        "review_visual_consent.confirmed",
        "review_visual_consent.notice_version",
        "review_visual_consent.provider_id",
        "review_visual_consent.model_id",
        "review_visual_consent.target",
        "preset",
        "name",
        "base_url",
        "enabled",
        "allow_no_key",
        "catalog_policy",
        "catalog_policy.allow_prefixes",
        "catalog_policy.prefix_rules",
        "catalog_policy.prefix_rules.prefix",
        "catalog_policy.prefix_rules.action",
        "api_key_action",
        "api_key",
        "upsert_models",
        "remove_model_ids",
        "reset_fields",
        "provider_id",
        "model_id",
        "alias",
        "capabilities",
        "origin",
        "context_window",
        "max_output_tokens",
        "draft",
        "test_model_id",
        "scope",
        "confirm",
        "confirmed",
        "notice_version",
        "target",
        *(f"overrides.{key}" for key in _SETTING_KEYS),
        *(
            f"draft.{key}"
            for key in _SETTING_KEYS
            if key is not None and (key.startswith("ocr.") or key == DOCLING_ENABLED)
        ),
        "draft.base_url",
        "draft.api_key_action",
        "draft.api_key",
        "docling_credential.api_key_action",
        "docling_credential.api_key",
    }
)
