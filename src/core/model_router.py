"""Layered model gateway routing with SecretStr isolation.

Never hardcode credentials; missing configuration raises before any call.
"""

from __future__ import annotations

import os
import re
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from hashlib import sha256
from importlib import metadata
from typing import Any, Protocol
from uuid import uuid4

from openai import AsyncOpenAI, OpenAIError
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import ModelRequestParameters, StreamedResponse
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.tools import RunContext

from core.errors import DomainError, InvalidModelConfigError, UpstreamUnavailableError
from core.services.outbound_http import OutboundPolicy, async_model_client, normalize_endpoint
from core.storage.settings import SettingsError


_CLIENT_NAME = "general-agent-workflow"
_SESSION_ID_MAX_LENGTH = 128
_UNSAFE_SESSION_CHAR = re.compile(r"[^A-Za-z0-9._:-]")
current_model_session_id: ContextVar[str | None] = ContextVar(
    "current_model_session_id", default=None
)


def client_version() -> str:
    try:
        return metadata.version(_CLIENT_NAME)
    except metadata.PackageNotFoundError:
        return "1.0.1"


def sanitize_session_id(raw: str) -> str:
    clean = _UNSAFE_SESSION_CHAR.sub("", raw)[:_SESSION_ID_MAX_LENGTH]
    return clean or f"gaw-anon:{uuid4().hex[:12]}"


def scoped_model_session_id(prefix: str, scope_key: str, operation_id: str) -> str:
    session_id = f"{prefix}:{scope_key}:{operation_id}"
    if len(session_id) <= _SESSION_ID_MAX_LENGTH:
        return session_id
    # Long scope IDs must not truncate the operation ID and merge sessions.
    scope_hash = sha256(scope_key.encode("utf-8")).hexdigest()[:32]
    return f"{prefix}:scope-{scope_hash}:{operation_id}"


def client_headers(session_id: str | None = None, *, user_agent: str | None = None) -> dict[str, str]:
    session_id = session_id or current_model_session_id.get()
    if user_agent is None:
        user_agent = os.environ.get("GAW_MODEL_CLIENT_UA", "")
    user_agent = user_agent.strip()
    if user_agent and not re.fullmatch(r"[A-Za-z0-9._/+:() -]{1,128}", user_agent):
        raise InvalidModelConfigError("模型客户端标识格式无效")
    return {
        "User-Agent": user_agent or f"{_CLIENT_NAME}/{client_version()}",
        "X-Client-Name": _CLIENT_NAME,
        "X-Title": _CLIENT_NAME,
        "X-Session-ID": (
            sanitize_session_id(session_id) if session_id else f"gaw-session:{uuid4().hex[:16]}"
        ),
    }


@contextmanager
def model_session_context(session_id: str | None) -> Iterator[None]:
    token = current_model_session_id.set(session_id)
    try:
        yield
    finally:
        current_model_session_id.reset(token)


class ModelRouterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    base_url: str = Field(default="http://127.0.0.1:3425/v1", repr=False)
    api_key: SecretStr = Field(repr=False, exclude=True)
    tier_models: dict[str, str] = Field(default_factory=dict)
    stage_overrides: dict[int, str] = Field(default_factory=dict)
    general_model: str | None = None
    max_retries: int = Field(default=2, ge=0, le=3)
    timeout_secs: int = Field(default=120, ge=1)
    client_ua: str | None = None
    allow_no_key: bool = False
    policy: Any = Field(default=None, repr=False, exclude=True)

    @field_validator("base_url")
    @classmethod
    def canonical_base_url(cls, value: str) -> str:
        try:
            return normalize_endpoint(value)
        except SettingsError as exc:
            raise model_settings_error(exc) from None

    @model_validator(mode="after")
    def check_key(self) -> ModelRouterConfig:
        self.require_api_key()
        return self

    def require_api_key(self) -> str:
        key = self.api_key.get_secret_value()
        if not key and not self.allow_no_key:
            raise InvalidModelConfigError("缺少模型网关凭据 GAW_MODEL_API_KEY")
        return key

    def resolve_model_name(self, *, mode: str, stage_num: int | None, tier: str) -> str:
        fast = self.tier_models.get("fast", "")
        if mode == "free":
            candidate = self.general_model or fast
        else:
            candidate = self.stage_overrides.get(stage_num or -1) or self.tier_models.get(tier) or fast
        candidate = candidate.strip()
        if not candidate:
            raise InvalidModelConfigError("未配置模型，请在设置中选择模型", code="MODEL_NOT_CONFIGURED")
        if any(ch.isspace() or not ch.isprintable() for ch in candidate):
            raise InvalidModelConfigError("模型标识格式无效")
        return candidate

    @classmethod
    def from_env(cls, *, require_key: bool = True) -> ModelRouterConfig:
        key = os.environ.get("GAW_MODEL_API_KEY", "")
        if require_key and not key:
            raise InvalidModelConfigError(
                "缺少 GAW_MODEL_API_KEY；离线纯规则模式可不设，调用模型时必须提供",
                code="MODEL_NOT_CONFIGURED",
            )
        tier_models = {}
        for tier in ("fast", "extract", "draft", "review"):
            value = os.environ.get(f"GAW_MODEL_{tier.upper()}", "").strip()
            if value:
                tier_models[tier] = value
        overrides: dict[int, str] = {}
        for stage in range(1, 21):
            value = os.environ.get(f"GAW_MODEL_STAGE_{stage}", "").strip()
            if value:
                overrides[stage] = value
        general = os.environ.get("GAW_MODEL_GENERAL", "").strip() or None
        retries_raw = os.environ.get("GAW_MODEL_MAX_RETRIES", "2")
        timeout_raw = os.environ.get("GAW_MODEL_TIMEOUT_SECS", "120")
        try:
            retries = max(0, min(3, int(retries_raw)))
            timeout = max(1, int(timeout_raw))
        except ValueError:
            raise InvalidModelConfigError("模型重试/超时配置不是整数") from None
        return cls(
            base_url=os.environ.get("GAW_MODEL_BASE_URL", "http://127.0.0.1:3425/v1"),
            api_key=SecretStr(key),
            tier_models=tier_models,
            stage_overrides=overrides,
            general_model=general,
            max_retries=retries,
            timeout_secs=timeout,
            client_ua=os.environ.get("GAW_MODEL_CLIENT_UA", ""),
            allow_no_key=not require_key,
        )


class ModelSettingsSource(Protocol):
    def model_config(self, *, mode: str, stage_num: int | None, tier: str) -> ModelRouterConfig: ...


def model_settings_error(exc: SettingsError) -> DomainError:
    if exc.status < 500:
        reason = (exc.details or {}).get("reason")
        if reason is not None and reason not in (
            "unconfigured", "missing", "unassigned", "provider_disabled", "model_disabled",
            "credential_unavailable", "policy_blocked", "address_policy", "endpoint_syntax",
        ):
            reason = "configuration"
        details = {"reason": reason} if reason is not None else None
        error = InvalidModelConfigError(
            "模型配置不可用，请检查模型分配和目标地址", code=exc.code, details=details,
        )
    elif exc.code in {"SETTINGS_STORE_UNAVAILABLE", "SETTINGS_CREDENTIAL_UNAVAILABLE"}:
        error = UpstreamUnavailableError("无法读取模型设置或凭据", code=exc.code)
    else:
        messages = {
            "SETTINGS_PROBE_TIMEOUT": "模型网关请求超时",
            "SETTINGS_UPSTREAM_REDIRECT": "模型网关返回了重定向，请检查目标地址",
            "SETTINGS_UPSTREAM_LIMIT": "模型网关响应超出大小限制",
        }
        error = UpstreamUnavailableError(
            messages.get(exc.code, "模型网关请求失败"), code=exc.code,
            retryable=exc.code not in {"SETTINGS_UPSTREAM_REDIRECT", "SETTINGS_UPSTREAM_LIMIT"},
        )
    error.http_status = exc.status
    return error


def read_model_config(
    settings: ModelSettingsSource | None,
    legacy: ModelRouterConfig | None,
    *,
    mode: str,
    stage_num: int | None,
    tier: str,
) -> ModelRouterConfig:
    try:
        if legacy is not None:
            return legacy
        if settings is not None:
            return settings.model_config(mode=mode, stage_num=stage_num, tier=tier)
        return ModelRouterConfig.from_env()
    except SettingsError as exc:
        raise model_settings_error(exc) from None
    except ValidationError:
        raise InvalidModelConfigError("模型配置格式无效") from None


def protocol_failure_info(exc: BaseException, *, envelope: bool = False) -> tuple[str, int | None]:
    """Return an allowlisted protocol category and actual HTTP status only."""
    from pydantic_ai.exceptions import ModelConnectionError, ModelTimeoutError

    details = getattr(exc, "details", None)
    if isinstance(details, dict) and details.get("protocol_category") in {
        "format_incompatible", "schema_validation", "transport", "bad_envelope", "auth", "refusal", "unknown",
    }:
        value = details.get("upstream_status")
        return str(details["protocol_category"]), value if type(value) is int and 100 <= value <= 599 else None
    status = getattr(exc, "status_code", None)
    status = status if type(status) is int and 100 <= status <= 599 else None
    code = str(getattr(exc, "code", "") or "")
    message = str(exc).casefold()
    if status in {401, 403} or code == "SETTINGS_UPSTREAM_AUTH_FAILED":
        return "auth", status
    if code == "MODEL_OUTPUT_FORMAT_UNSUPPORTED" or (status in {400, 422} and any(
            token in message for token in ("response_format", "json_schema", "structured output"))):
        return "format_incompatible", status
    if (status in {408, 429, 502, 503, 504}
            or code in {"SETTINGS_PROBE_TIMEOUT", "UPSTREAM_RATE_LIMITED", "SETTINGS_UPSTREAM_UNREACHABLE"}
            or isinstance(exc, (ModelConnectionError, ModelTimeoutError, TimeoutError, ConnectionError))):
        return "transport", status
    envelope_tokens = (
        "chat completions endpoint", "responses endpoint", "chatcompletion",
        "completion chunk", "expected json data", "invalid response from",
        "empty response", "empty content", "no content", "malformed response",
        "empty reply", "without content",
    )
    has_envelope_token = any(token in message for token in envelope_tokens)
    structured_refusal = (
        getattr(exc, "finish_reason", None) in {"content_filter", "refusal"}
        or code in {"CONTENT_FILTER", "MODEL_REFUSAL"}
        or bool(re.search(r"finish_reason['\":=\s]+(?:content_filter|refusal)", message))
        or (not has_envelope_token and ("refused to answer" in message or "content_filter" in message))
        or (not envelope and not has_envelope_token and "refusal" in message
            and not any(token in message for token in ("validation error", "field required", "expected json")))
    )
    if structured_refusal:
        return "refusal", status
    if isinstance(exc, UnexpectedModelBehavior) and (envelope or has_envelope_token):
        return "bad_envelope", status
    if isinstance(exc, ValidationError) or code == "LLM_SCHEMA_VALIDATION_FAILED":
        return "schema_validation", status
    if isinstance(exc, UnexpectedModelBehavior) and any(token in message for token in (
            "schema", "validation", "structured output", "output format", "output type",
            "output retries", "json")):
        return "schema_validation", status
    if code == "SETTINGS_UPSTREAM_BAD_RESPONSE" or (status is not None and 200 <= status < 300):
        return "bad_envelope", status
    return "unknown", status


@contextmanager
def _model_request_errors() -> Iterator[None]:
    try:
        yield
    except SettingsError as exc:
        error = model_settings_error(exc)
        category, status = protocol_failure_info(exc)
        error.details = {**(error.details or {}), "protocol_category": category, "upstream_status": status}
        raise error from None
    except (ModelAPIError, OpenAIError, UnexpectedModelBehavior) as exc:
        status = getattr(exc, "status_code", None)
        if status in {401, 403}:
            error = UpstreamUnavailableError(
                "模型网关拒绝鉴权，请检查凭据", code="SETTINGS_UPSTREAM_AUTH_FAILED", retryable=False,
            )
        elif status == 404:
            error = UpstreamUnavailableError(
                "模型网关找不到所选模型，请检查模型分配", code="SETTINGS_MODEL_NOT_FOUND", retryable=False,
            )
        elif status in {408, 504}:
            error = UpstreamUnavailableError(
                "模型网关请求超时", code="SETTINGS_PROBE_TIMEOUT", retryable=True,
            )
        elif status == 429:
            error = UpstreamUnavailableError(
                "模型网关返回限流，请稍后重试", code="UPSTREAM_RATE_LIMITED", retryable=True,
            )
        elif status in {400, 422} and any(token in str(exc).lower()
                                         for token in ("response_format", "json_schema", "structured output")):
            error = UpstreamUnavailableError(
                "模型网关不支持当前结构化输出格式", code="MODEL_OUTPUT_FORMAT_UNSUPPORTED", retryable=False,
            )
        elif status in {502, 503}:
            error = UpstreamUnavailableError(
                "模型网关暂时不可达", code="SETTINGS_UPSTREAM_UNREACHABLE", retryable=True,
            )
        else:
            error = UpstreamUnavailableError("模型网关请求失败")
        category, upstream_status = protocol_failure_info(exc, envelope=True)
        error.details = {**(error.details or {}), "protocol_category": category,
                         "upstream_status": upstream_status}
        error.http_status = 502
        raise error from None


class _GuardedChatModel(OpenAIChatModel):
    async def request(
        self, messages: list[ModelMessage], model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        with _model_request_errors():
            return await super().request(messages, model_settings, model_request_parameters)

    @asynccontextmanager
    async def request_stream(
        self, messages: list[ModelMessage], model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters, run_context: RunContext[Any] | None = None,
    ) -> AsyncIterator[StreamedResponse]:
        with _model_request_errors():
            async with super().request_stream(messages, model_settings, model_request_parameters, run_context) as response:
                yield response


def build_gateway_model(
    cfg: ModelRouterConfig, model_name: str, *, session_id: str | None = None,
    deadline: float | None = None,
    before_send: Callable[[], None] | None = None,
) -> OpenAIChatModel:
    key = cfg.require_api_key()
    # An explicit None is a resolved snapshot's default. Older injected configs
    # with no UA field still use the D049 environment default.
    user_agent = (cfg.client_ua or "") if "client_ua" in cfg.model_fields_set else None
    headers = client_headers(session_id, user_agent=user_agent)
    try:
        base_url = normalize_endpoint(cfg.base_url)
        policy = cfg.policy if cfg.policy is not None else OutboundPolicy.from_env()
        http_client = async_model_client(policy, base_url, timeout=cfg.timeout_secs,
                                         deadline=deadline, api_key=key,
                                         before_send=before_send)
    except SettingsError as exc:
        raise model_settings_error(exc) from None

    client = AsyncOpenAI(
        base_url=base_url,
        # The guarded transport owns real wire authentication, including the no-key case.
        api_key="gaw-egress",
        admin_api_key="",
        organization="",
        project="",
        webhook_secret="",
        timeout=cfg.timeout_secs,
        max_retries=cfg.max_retries,
        default_headers=headers,
        http_client=http_client,
    )
    # OpenAI 3.58 merges OPENAI_CUSTOM_HEADERS even when explicit headers are supplied.
    client._custom_headers = headers
    client._ambient_authorizations = frozenset()
    provider = OpenAICompatibleProvider("gateway", openai_client=client)
    profile = None
    name = model_name.rsplit("/", 1)[-1].strip().casefold()
    if name.startswith(("claude", "anthropic")):
        from pydantic_ai.profiles.openai import OpenAIModelProfile
        profile = OpenAIModelProfile(
            openai_supports_prompt_cache_breakpoints=True,
        )
    # PydanticAI sets its own request User-Agent unless extra_headers overrides it.
    return _GuardedChatModel(
        model_name, provider=provider, profile=profile,
        settings=OpenAIChatModelSettings(extra_headers=headers),
    )


def model_for_stage(
    cfg: ModelRouterConfig,
    *,
    mode: str,
    stage_num: int | None,
    tier: str,
    session_id: str | None = None,
) -> OpenAIChatModel:
    name = cfg.resolve_model_name(mode=mode, stage_num=stage_num, tier=tier)
    return build_gateway_model(cfg, name, session_id=session_id)
