"""V1.2 workbench LLM client: real settings routing, JSON repair and audit."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Literal, TypeVar, Union, get_args, get_origin
from collections.abc import AsyncIterator, Callable, Sequence
from urllib.parse import urlsplit

from pydantic import BaseModel, ValidationError

from core.errors import DomainError, InvalidInputError
from core.model_router import client_headers
from core.models import ActorContext, Scope
from core.services.outbound_http import MODEL_LIMIT, normalize_endpoint, request_json
from core.services.settings import DEFAULT_CONTEXT_WINDOW
from core.services.workbench.repository import iso
from uuid import uuid4
from pydantic import SecretStr
from pydantic_ai import Agent, AgentRetries, NativeOutput, PromptedOutput
from pydantic_ai.models.openai import OpenAIChatModelSettings
from pydantic_ai.exceptions import OutputTokenLimitExceeded
from core.model_router import ModelRouterConfig, build_gateway_model

T = TypeVar("T", bound=BaseModel)
_PURPOSE = Literal["regular", "classification"]
_TEXT_SLOTS = {"main", "fast", "tender_parse", "vendor_verify", "deviation", "draft_rewrite", "bid_review", "fresh_review_full", "copilot", "ocr.vision"}
_VENDOR_OUTBOUND = threading.BoundedSemaphore(4)


def _vision_timeout_seconds(plan: Any) -> int:
    import os

    base = float(getattr(plan, "timeout_secs", 20) or 20)
    floor = max(base, 90.0)
    raw = (os.environ.get("GAW_VISION_TIMEOUT_SECONDS") or "").strip()
    if raw:
        try:
            floor = float(raw)
        except ValueError:
            pass
    return int(max(30.0, min(180.0, floor)))
_PREAMBLE = ("[SYSTEM_PREAMBLE_ICT_BIDDING] 你是受控的 ICT 投标文件助手。只依据输入证据回答，"
             "严禁编造事实、数值、型号、期限、主体或引用；不得跳过人工拍板。")

_REPAIR = """你是严格 JSON 校验修复器。仅根据「原始模型输出」与「Pydantic 校验错误」输出符合目标 Schema 的纯 JSON。
硬性约束：1) 仅输出合法 JSON 对象，禁止解释文字与代码块围栏；2) 严禁编造、推断或补全原输出中不存在的事实、数值、引用或条款；3) 无法修复的缺失字段若 Schema 允许置 null/[]，否则原样保留以便系统报错终止。
<TARGET_SCHEMA>{schema}</TARGET_SCHEMA>
<VALIDATION_ERRORS>{errors}</VALIDATION_ERRORS>
<RAW_OUTPUT>{raw}</RAW_OUTPUT>"""


@dataclass(frozen=True)
class ChatMessage:
    role: Literal["system", "user", "assistant"]
    content: str

    def __post_init__(self) -> None:
        if self.role not in {"system", "user", "assistant"} or not isinstance(self.content, str):
            raise InvalidInputError("LLM 消息格式不合法", field="messages")


@dataclass(frozen=True)
class CallContext:
    scope: Scope
    actor: ActorContext
    request_id: str
    task_id: str | None = None
    purpose: _PURPOSE = "regular"
    prompt_override_applied: bool = False
    prompt_override_slot: str | None = None
    prompt_override_sha12: str | None = None
    prompt_settings_revision: int | None = None
    thinking: Literal["auto", "default", "none", "low"] = "auto"
    deadline_monotonic: float | None = None
    task_call_kind: str | None = None
    model_override: Any = None
    call_budget: InvocationBudget | None = None
    allow_format_retry: bool = True
    file_id: str | None = None
    before_attempt: Callable[[], None] | None = None
    assert_active: Callable[[], None] | None = None
    bypass_cache: bool = False


@dataclass(frozen=True)
class InvocationMeta:
    log_id: str
    slot: str
    provider_id: str
    model_id: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int
    created_at: str
    cached_input_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None
    cache_hit: bool = False
    origin_log_id: str | None = None


@dataclass(frozen=True)
class LLMResult[T]:
    value: T
    invocation: InvocationMeta
    attempt_log_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class LLMChunk:
    delta: dict[str, str] | None = None
    done: InvocationMeta | None = None


class WorkbenchLLMError(DomainError):
    http_status = 502
    retryable = True


class InvocationBudget:
    """Thread-safe reservation shared by every dispatch in one operation."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.used = 0
        self._lock = threading.Lock()

    @property
    def remaining(self) -> int:
        with self._lock:
            return max(0, self.limit - self.used)

    def expand_to(self, limit: int, *, hard_limit: int) -> None:
        if type(limit) is not int or type(hard_limit) is not int:
            raise ValueError("budget limit must be an integer")
        if limit < 0 or hard_limit < 0:
            raise ValueError("budget limit must not be negative")
        with self._lock:
            if limit < self.limit:
                raise ValueError("budget limit cannot shrink")
            if self.used > limit or limit > hard_limit:
                raise WorkbenchLLMError("模型调用次数已达上限，请缩小输入后重试",
                                        code="LLM_CALL_BUDGET_EXCEEDED", retryable=False)
            self.limit = limit

    def reserve(self) -> None:
        with self._lock:
            if self.used >= self.limit:
                raise WorkbenchLLMError("模型调用次数已达上限，请缩小输入后重试",
                                        code="LLM_CALL_BUDGET_EXCEEDED", retryable=False)
            self.used += 1

    def reserve_pair(self) -> tuple[InvocationBudget, InvocationBudget]:
        with self._lock:
            if self.used + 2 > self.limit:
                raise WorkbenchLLMError("剩余模型调用预算不足以拆分当前批次",
                                        code="LLM_CALL_BUDGET_EXCEEDED", retryable=False)
            self.used += 2
        return _PrepaidInvocation(self), _PrepaidInvocation(self)

    def reserve_roots(self, count: int) -> tuple[InvocationBudget, ...]:
        if count < 0:
            raise ValueError("root count must not be negative")
        with self._lock:
            if self.used + count > self.limit:
                raise WorkbenchLLMError("模型调用预算不足以覆盖所有首发批次",
                                        code="LLM_CALL_BUDGET_EXCEEDED", retryable=False)
            self.used += count
        return tuple(_PrepaidInvocation(self) for _ in range(count))


class _PrepaidInvocation(InvocationBudget):
    def __init__(self, parent: InvocationBudget) -> None:
        self._parent = parent
        self._available = True
        self._lock = threading.Lock()

    def reserve(self) -> None:
        with self._lock:
            if self._available:
                self._available = False
                return
        self._parent.reserve()

    def reserve_pair(self) -> tuple[InvocationBudget, InvocationBudget]:
        return self._parent.reserve_pair()

    @property
    def remaining(self) -> int:
        with self._lock:
            own = 1 if self._available else 0
        return own + self._parent.remaining


def _format_compatibility_error(exc: Exception) -> bool:
    """Recognize output/schema failures without reclassifying provider errors."""
    from pydantic_ai.exceptions import UnexpectedModelBehavior

    if str(getattr(exc, "code", "")) == "MODEL_OUTPUT_FORMAT_UNSUPPORTED":
        return True
    if isinstance(exc, ValidationError):
        return True
    if isinstance(exc, UnexpectedModelBehavior):
        text = str(exc).casefold()
        return any(token in text for token in ("json", "schema", "structured output", "output validation",
                                                "output format", "output type"))
    return False


def _sanitize_for_model(model: type[BaseModel], value: Any) -> Any:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="python")
    if not isinstance(value, dict):
        return value
    fields = getattr(model, "model_fields", {})
    cleaned: dict[str, Any] = {}
    for name, field in fields.items():
        keys = [name]
        alias = getattr(field, "alias", None)
        if alias:
            keys.append(alias)
        found = next((key for key in keys if key in value), None)
        if found is None:
            continue
        cleaned[name] = _sanitize_value(field.annotation, value[found])
    return cleaned


def _sanitize_value(annotation: Any, value: Any) -> Any:
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin in (list, tuple, set):
        if not isinstance(value, (list, tuple, set)):
            return value
        item_type = args[0] if args else Any
        return [_sanitize_value(item_type, item) for item in value]
    if origin is dict:
        return value
    if origin is Union:
        for option in args:
            if option is type(None):
                continue
            if hasattr(option, "model_fields"):
                return _sanitize_for_model(option, value)
        return value
    if hasattr(annotation, "model_fields"):
        return _sanitize_for_model(annotation, value)
    return value


def _model_supports_strict_json_schema(output_type: Any) -> bool:
    try:
        schema = output_type.model_json_schema()
    except Exception:
        return False

    def _bad(node: Any) -> bool:
        if isinstance(node, dict):
            if node.get("type") == "object":
                props = node.get("properties")
                if not isinstance(props, dict):
                    return True
                addl = node.get("additionalProperties")
                if addl not in (None, False):
                    return True
            if "anyOf" in node or "oneOf" in node or "allOf" in node:
                return True
            return any(_bad(value) for value in node.values())
        if isinstance(node, list):
            return any(_bad(item) for item in node)
        return False

    return not _bad(schema)


def _model_family(model_id: str) -> str:
    """Classify a routed model id without changing the outbound model name."""
    name = str(model_id or "").rsplit("/", 1)[-1].strip().casefold()
    for family in ("deepseek", "qwen", "gemini", "glm"):
        if name.startswith(family):
            return family
    if name.startswith(("claude", "anthropic")):
        return "anthropic"
    if name.startswith(("gpt-", "o1", "o3", "o4")):
        return "openai"
    return "unknown"


_LENGTH_FINISH_REASONS = frozenset({"length", "max_tokens"})
PROTOCOL_REQUIRED_MAX_TOKENS = frozenset({"anthropic", "anthropic_messages", "messages"})
DEFAULT_PHYSICAL_MAX_OUTPUT_TOKENS = 64_000


def _exc_chain(exc: BaseException | None) -> list[BaseException]:
    chain: list[BaseException] = []
    current = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def finish_reason_of(exc: BaseException | None) -> str | None:
    """Return the provider ``finish_reason`` carried by an exception, if any."""
    for item in _exc_chain(exc):
        reason = getattr(item, "finish_reason", None)
        if isinstance(reason, str) and reason:
            return reason
        completion = getattr(item, "completion", None)
        choices = getattr(completion, "choices", None)
        if isinstance(choices, list) and choices:
            choice_reason = getattr(choices[0], "finish_reason", None)
            if isinstance(choice_reason, str) and choice_reason:
                return choice_reason
    return None


def partial_text_of(exc: BaseException | None) -> str:
    """Return any usable half-finished text captured before truncation."""
    for item in _exc_chain(exc):
        if isinstance(item, WorkbenchLLMError):
            text = (item.details or {}).get("partial_text")
            if isinstance(text, str):
                return text
        completion = getattr(item, "completion", None)
        choices = getattr(completion, "choices", None)
        if isinstance(choices, list) and choices:
            message = getattr(choices[0], "message", None)
            content = getattr(message, "content", None)
            if isinstance(content, str) and content:
                return content
        text = getattr(item, "partial_text", None)
        if isinstance(text, str) and text:
            return text
    return ""


def is_output_token_limit_error(exc: BaseException | None) -> bool:
    """Detect physical output truncation across PydanticAI/OpenAI/our errors."""
    for item in _exc_chain(exc):
        if isinstance(item, OutputTokenLimitExceeded):
            return True
        if type(item).__name__ == "LengthFinishReasonError":
            return True
        if isinstance(item, WorkbenchLLMError) and item.code == "OUTPUT_TOKEN_LIMIT_EXCEEDED":
            return True
        reason = getattr(item, "finish_reason", None)
        if isinstance(reason, str) and reason in _LENGTH_FINISH_REASONS:
            return True
    return False


def _provider_requires_max_tokens(model) -> bool:
    """Only native protocols that mandate ``max_tokens`` receive a physical cap."""
    protocol = str(getattr(model, "protocol", "") or "").strip().casefold()
    if protocol in PROTOCOL_REQUIRED_MAX_TOKENS:
        return True
    base_url = str(getattr(model, "base_url", "") or "")
    try:
        host = (urlsplit(base_url).hostname or "").casefold()
    except ValueError:
        host = ""
    return _model_family(getattr(model, "model_id", "")) == "anthropic" and host.endswith("anthropic.com")


class WorkbenchLLMClient:
    def __init__(self, core) -> None:
        self.core = core

    def _write_log(self, context: CallContext, model, *, status: str, error_code: str | None,
                   input_tokens: int | None, output_tokens: int | None, latency_ms: int,
                   created_at: str, reasoning_tokens: int | None = None,
                   cached_input_tokens: int | None = None,
                   cache_write_tokens: int | None = None,
                   cache_hit: bool = False,
                   origin_log_id: str | None = None) -> str:
        log_id = uuid4().hex
        from core.services.workbench.repository import new_id

        log_id = new_id("LOG")
        from core.observability.otel import current_trace, new_trace
        from core.storage.business import db_bool
        trace = current_trace() or new_trace(slot=model.requested_slot)
        with self.core.workbench.repo.open(context.scope, context.actor) as (_paths, conn, _repo):
            conn.execute(
                """INSERT INTO llm_invocation_logs(
                       log_id,project_id,lot_id,slot,provider_id,model_id,status,error_code,
                       input_tokens,output_tokens,latency_ms,created_at,trace_id,span_id,
                       prompt_override_applied,prompt_override_slot,prompt_override_sha12,prompt_settings_revision,
                       reasoning_tokens,task_id,task_call_kind,cached_input_tokens,cache_write_tokens,
                       cache_hit,origin_log_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (log_id, context.scope.project_id, context.scope.lot_id, model.requested_slot,
                 model.provider_id, model.model_id, status, error_code,
                 input_tokens, output_tokens, latency_ms, created_at,
                 trace.trace_id if trace else None, trace.span_id if trace else None,
                 db_bool(conn, context.prompt_override_applied),
                 context.prompt_override_slot if context.prompt_override_applied else None,
                 context.prompt_override_sha12 if context.prompt_override_applied else None,
                 context.prompt_settings_revision if context.prompt_override_applied else None,
                 reasoning_tokens, context.task_id, context.task_call_kind,
                 cached_input_tokens, cache_write_tokens, db_bool(conn, cache_hit),
                 origin_log_id),
            )
            conn.execute(
                "INSERT INTO llm_invocation_outbox(log_id,project_id,lot_id) VALUES(?,?,?)",
                (log_id, context.scope.project_id, context.scope.lot_id),
            )
        self._deliver(context, log_id, model, status=status, error_code=error_code,
                      input_tokens=input_tokens, output_tokens=output_tokens,
                      latency_ms=latency_ms, created_at=created_at,
                      cached_input_tokens=cached_input_tokens,
                      cache_write_tokens=cache_write_tokens,
                      cache_hit=cache_hit, reasoning_tokens=reasoning_tokens,
                      origin_log_id=origin_log_id)
        return log_id

    def _deliver(self, context: CallContext, log_id: str, model, *, status: str,
                 error_code: str | None = None, input_tokens: int | None,
                 output_tokens: int | None, latency_ms: int, created_at: str,
                 cached_input_tokens: int | None = None,
                 cache_write_tokens: int | None = None,
                 cache_hit: bool = False, reasoning_tokens: int | None = None,
                 origin_log_id: str | None = None) -> None:
        """Project one completed business invocation into the settings workspace."""
        try:
            self.core.settings.repository.record_probe({
                "log_id": log_id, "project_id": None, "lot_id": None,
                "slot": model.requested_slot, "provider_id": model.provider_id,
                "model_id": model.model_id, "status": status,
                "error_code": error_code if status != "ok" else None,
                "input_tokens": input_tokens, "output_tokens": output_tokens,
                "latency_ms": latency_ms, "created_at": created_at,
                "cached_input_tokens": cached_input_tokens,
                "cache_write_tokens": cache_write_tokens,
                "cache_hit": cache_hit, "reasoning_tokens": reasoning_tokens,
                "origin_log_id": origin_log_id,
            })
            with self.core.workbench.repo.open(context.scope, context.actor) as (_paths, conn, _repo):
                conn.execute(
                    "UPDATE llm_invocation_outbox SET delivered_at=? WHERE log_id=?",
                    (iso(), log_id),
                )
        except Exception:
            # Delivery is retryable; the outbox row remains pending.
            return

    @staticmethod
    def _usage(data: dict) -> tuple[int | None, int | None]:
        raw_usage = data.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
        completion = usage.get("completion_tokens", usage.get("output_tokens"))
        return (prompt if type(prompt) is int and prompt >= 0 else None,
                completion if type(completion) is int and completion >= 0 else None)

    @staticmethod
    def _cache_tokens(usage: Any) -> tuple[int | None, int | None]:
        """Read provider cache token counts from the OpenAI/DeepSeek/Anthropic/Gemini shapes."""
        details = getattr(usage, "details", None)
        detail_map = details if isinstance(details, dict) else {}

        def _int(value: Any) -> int | None:
            return value if type(value) is int and value >= 0 else None

        cached = _int(getattr(usage, "cache_read_tokens", None))
        for key in ("cached_tokens", "cache_read_input_tokens", "cached_content_token_count"):
            candidate = _int(detail_map.get(key))
            if candidate is not None and candidate > 0 and (
                    cached is None or cached == 0 or candidate > cached):
                cached = candidate
        write = _int(getattr(usage, "cache_write_tokens", None))
        for key in ("cache_creation_input_tokens", "cache_write_tokens"):
            candidate = _int(detail_map.get(key))
            if candidate is not None and (write is None or candidate > write):
                write = candidate
        one_hour = _int(getattr(usage, "cache_write_1h_tokens", None))
        if one_hour is not None and (write is None or one_hour > write):
            write = one_hour
        return cached, write

    @staticmethod
    def _reasoning_tokens(usage: Any) -> int | None:
        details = getattr(usage, "details", None)
        if isinstance(details, dict):
            if "reasoning_tokens" in details:
                value = details.get("reasoning_tokens")
                if type(value) is int and value >= 0:
                    return value
            if "reasoning" in details:
                value = details.get("reasoning")
                if type(value) is int and value >= 0:
                    return value
        value = getattr(usage, "reasoning_tokens", None)
        return value if type(value) is int and value >= 0 else None

    @staticmethod
    def _content(data: dict) -> str:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return ""
        message = choices[0].get("message")
        content = message.get("content") if isinstance(message, dict) else None
        return content if isinstance(content, str) else ""

    def _request(self, model, messages: Sequence[ChatMessage], *,
                 max_output_tokens: int | None,
                 response_format: dict | None) -> tuple[int, str, int | None, int | None, int]:
        headers = client_headers(f"gaw-workbench:{model.requested_slot}", user_agent=model.client_ua or "")
        if model.credential:
            headers["Authorization"] = f"Bearer {model.credential}"
        payload: dict[str, Any] = {
            "model": model.model_id,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": 0,
        }
        if max_output_tokens is not None and int(max_output_tokens) > 0:
            payload["max_tokens"] = max(1, int(max_output_tokens))
        elif _provider_requires_max_tokens(model):
            payload["max_tokens"] = max(
                1, int(getattr(model, "physical_max_output_tokens", None)
                       or DEFAULT_PHYSICAL_MAX_OUTPUT_TOKENS))
        if response_format is not None:
            payload["response_format"] = response_format
        started = time.monotonic()
        status, data = request_json(
            self.core.settings.policy, model.base_url, "/chat/completions",
            kind="model", method="POST", payload=payload, headers=headers,
            deadline=time.monotonic() + model.timeout_secs, limit=MODEL_LIMIT,
        )
        latency = max(1, round((time.monotonic() - started) * 1000))
        if 200 <= status < 300:
            choices = data.get("choices")
            finish_reason = None
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                finish_reason = choices[0].get("finish_reason")
            if isinstance(finish_reason, str) and finish_reason in _LENGTH_FINISH_REASONS:
                raise WorkbenchLLMError(
                    "模型输出在物理上限处被截断，系统将自动缩小批次或续写",
                    code="OUTPUT_TOKEN_LIMIT_EXCEEDED", retryable=True,
                    details={"finish_reason": finish_reason, "partial_text": self._content(data)},
                )
        input_tokens, output_tokens = self._usage(data)
        return status, self._content(data), input_tokens, output_tokens, latency

    def _raise_for_status(self, status: int) -> None:
        if status in {401, 403}:
            raise WorkbenchLLMError("模型服务鉴权未通过", code="SETTINGS_UPSTREAM_AUTH_FAILED")
        if status == 404:
            raise WorkbenchLLMError("指定模型不存在", code="SETTINGS_MODEL_NOT_FOUND")
        if status == 429:
            raise WorkbenchLLMError("模型响应受限", code="UPSTREAM_RATE_LIMITED")
        if status == 408 or status == 504:
            raise WorkbenchLLMError("模型响应超时", code="SETTINGS_PROBE_TIMEOUT")
        if status in {502, 503}:
            raise WorkbenchLLMError("模型网关返回 502/503，暂时不可达", code="SETTINGS_UPSTREAM_UNREACHABLE")
        if status:
            raise WorkbenchLLMError("模型网关返回错误", code="SETTINGS_UPSTREAM_BAD_RESPONSE")

    @staticmethod
    def _json_text(raw: str) -> str:
        text = raw.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1] if "\n" in text else ""
            if text.rstrip().endswith("```"):
                text = text.rstrip()[:-3]
        return text.strip()

    def _agent_model(self, model, *, context: CallContext | None = None, before_send=None,
                     session_key: str | None = None):
        cfg = ModelRouterConfig(
            base_url=model.base_url,
            api_key=SecretStr(model.credential or ""),
            tier_models={"fast": model.model_id}, general_model=model.model_id,
            max_retries=0, timeout_secs=model.timeout_secs,
            client_ua=model.client_ua, allow_no_key=not bool(model.credential),
            policy=self.core.settings.policy,
        )
        deadline = context.deadline_monotonic if context is not None else None
        if session_key is None and context is not None:
            from core.services.workbench.cache_utils import sticky_session_key
            session_key = sticky_session_key(context.scope, model.requested_slot)
        return build_gateway_model(cfg, model.model_id,
                                  session_id=session_key or f"gaw-workbench:{model.requested_slot}",
                                  deadline=deadline, before_send=before_send)

    @staticmethod
    def _agent_history(messages: Sequence[ChatMessage]) -> tuple[str, list[Any]]:
        from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
        visible = [message for message in messages if message.role in {"user", "assistant"}]
        if not visible:
            return "", []
        last_user_index = max((index for index, message in enumerate(visible) if message.role == "user"),
                              default=len(visible) - 1)
        prompt = visible[last_user_index].content if visible and visible[last_user_index].role == "user" else ""
        history: list[Any] = []
        last_was_request = False
        for message in visible[:last_user_index]:
            if message.role == "user":
                history.append(ModelRequest(parts=[UserPromptPart(message.content)]))
                last_was_request = True
            elif message.role == "assistant" and last_was_request:
                history.append(ModelResponse(parts=[TextPart(message.content)]))
                last_was_request = False
        return prompt, history

    @staticmethod
    def _model_settings(model, context: CallContext,
                        max_output_tokens: int | None = None) -> OpenAIChatModelSettings:
        options: dict[str, Any] = {}
        # V1.4 REQ-03: never impose a human token ceiling.  Omit max_tokens
        # unless the caller explicitly asked for a limit or the wire protocol
        # requires the field (native Anthropic Messages).
        if max_output_tokens is not None and int(max_output_tokens) > 0:
            options["max_tokens"] = max(1, int(max_output_tokens))
        elif _provider_requires_max_tokens(model):
            physical = int(getattr(model, "physical_max_output_tokens", None)
                           or DEFAULT_PHYSICAL_MAX_OUTPUT_TOKENS)
            options["max_tokens"] = max(1, physical)
        if context.deadline_monotonic is not None:
            options["timeout"] = max(0.001, context.deadline_monotonic - time.monotonic())
        family = _model_family(model.model_id)
        if family in {"openai", "deepseek", "qwen", "glm", "unknown"}:
            from core.services.workbench.cache_utils import sticky_session_key
            options["openai_prompt_cache_key"] = sticky_session_key(
                context.scope, getattr(model, "requested_slot", "main"))
        elif family == "anthropic":
            options["openai_cache_instructions"] = True
        if context.thinking == "none":
            from core.services.settings_values import env_gateway_base
            try:
                endpoint = normalize_endpoint(str(getattr(model, "base_url", "") or ""))
                gateway_base = env_gateway_base()
            except Exception:
                endpoint = gateway_base = ""
            is_default_gateway = bool(endpoint and endpoint == gateway_base)
            if family == "glm" and is_default_gateway:
                options["extra_body"] = {"thinking": {"type": "disabled"}}
            else:
                options["openai_reasoning_effort"] = "none"
                if family in {"deepseek", "qwen"} and is_default_gateway:
                    options["extra_body"] = {"enable_thinking": False}
            logging.getLogger(__name__).debug(json.dumps({
                "event": "thinking_none_requested",
                "family": family,
                "model_id": getattr(model, "model_id", ""),
                "extra_body": options.get("extra_body") is not None,
            }, ensure_ascii=False))
        elif context.thinking == "low":
            if family in {"gemini", "openai"}:
                options["openai_reasoning_effort"] = "low"
            else:
                options["extra_body"] = {"enable_thinking": True}
        return OpenAIChatModelSettings(**options)

    @staticmethod
    def _run_agent(agent, prompt: Any, history: list[Any]):
        async def _run():
            return await agent.run(prompt, message_history=history)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(_run())
        # A sync API may be called from an async worker thread. Finish the
        # PydanticAI coroutine in a private thread to avoid nested loops or
        # reusing the caller's event loop.
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(lambda: asyncio.run(_run())).result()

    def _run_outbound(self, agent, prompt: Any, history: list[Any], context: CallContext, *,
                      before_send=None):
        if context.task_call_kind not in {"vendor_verify", "vendor_visual"}:
            if before_send is not None:
                before_send()
            return self._run_agent(agent, prompt, history)
        remaining = (None if context.deadline_monotonic is None else
                     max(0.0, context.deadline_monotonic - time.monotonic()))
        acquired = _VENDOR_OUTBOUND.acquire() if remaining is None else _VENDOR_OUTBOUND.acquire(timeout=remaining)
        if not acquired:
            raise WorkbenchLLMError("原厂核验等待模型通道超时", code="SETTINGS_PROBE_TIMEOUT",
                                    details={"pre_dispatch": True})
        try:
            if before_send is not None:
                before_send()
            return self._run_agent(agent, prompt, history)
        finally:
            _VENDOR_OUTBOUND.release()

    @staticmethod
    def _context_guard(messages: Sequence[ChatMessage], max_output_tokens: int | None,
                       context_window: int) -> None:
        # Conservative UTF-8 estimate; never truncate user instructions or
        # source facts silently.  With no explicit output cap the guard only
        # reserves a realistic share of the real provider window.
        chars = sum(len(message.content) for message in messages)
        window = max(1024, int(context_window or DEFAULT_CONTEXT_WINDOW))
        reserve = (max(4096, int(window * 0.15)) if max_output_tokens is None
                   else max(1, int(max_output_tokens)))
        estimated = max(1, chars // 3) + max(1, reserve)
        if estimated > max(1024, window - 1024):
            from core.errors import PromptContextLimitError
            raise PromptContextLimitError(
                "输入超出模型当前可用上下文，系统会自动分批处理；若仍出现此提示，请减少单次材料范围后重试",
                retryable=False,
                details={"estimated_tokens": estimated, "context_window": window},
            )

    @staticmethod
    def _upstream_error(exc: Exception) -> tuple[str, str] | None:
        """Classify transport/provider failures, including wrapped exceptions."""
        from pydantic_ai.exceptions import ModelConnectionError, ModelServerError, ModelTimeoutError, ModelUnavailableError
        from core.errors import UpstreamUnavailableError
        chain: list[Exception] = []
        current: BaseException | None = exc
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if isinstance(current, Exception):
                chain.append(current)
            current = current.__cause__ or current.__context__
        for item in chain:
            status = getattr(item, "status_code", None)
            text = str(item).lower()
            if (isinstance(item, (TimeoutError, ModelTimeoutError)) or status in {408, 504}
                    or "timeout" in text or "timed out" in text or "504" in text
                    or "gateway timeout" in text or "408" in text):
                return "SETTINGS_PROBE_TIMEOUT", "上游模型网关响应超时或不可达"
        for item in chain:
            status = getattr(item, "status_code", None)
            if status in {401, 403}:
                return "SETTINGS_UPSTREAM_AUTH_FAILED", "上游模型网关拒绝鉴权，请检查模型设置"
            if status == 404:
                return "SETTINGS_MODEL_NOT_FOUND", "上游模型网关找不到所选模型，请检查模型设置"
            if status == 429:
                return "UPSTREAM_RATE_LIMITED", "上游模型网关返回限流，请稍后重试"
        for item in chain:
            status = getattr(item, "status_code", None)
            text = str(item).lower()
            if status in {502, 503} or isinstance(item, (ModelConnectionError, ModelServerError,
                                                          ModelUnavailableError, ConnectionError, OSError)) or any(
                    token in text for token in ("502", "503", "bad gateway", "service unavailable",
                                                 "connection refused", "connect", "empty response", "empty reply")):
                return "SETTINGS_UPSTREAM_UNREACHABLE", "上游模型网关返回 502/503 或连接不可达"
        for item in chain:
            if isinstance(item, WorkbenchLLMError):
                return str(item.code), str(item.message)
            if isinstance(item, UpstreamUnavailableError):
                code = str(getattr(item, "code", "") or "SETTINGS_UPSTREAM_UNREACHABLE")
                if code == "UPSTREAM_UNAVAILABLE":
                    code = "SETTINGS_UPSTREAM_UNREACHABLE"
                return code, getattr(item, "message", "上游模型网关不可用")
            code = str(getattr(item, "code", "") or "")
            if code.startswith("SETTINGS_UPSTREAM") or code in {"UPSTREAM_UNAVAILABLE", "UPSTREAM_TIMEOUT"}:
                return code, str(getattr(item, "message", "上游模型网关不可用"))
        return None

    def _agent_json(self, slot: str, messages: Sequence[ChatMessage], schema: type[T], *,
                    context: CallContext, max_output_tokens: int | None = None) -> LLMResult[T]:
        model = (context.model_override or
                 self.core.settings.resolve_workbench_model(slot, purpose=context.purpose))
        self._context_guard(messages, max_output_tokens,
                            getattr(model, "context_window", DEFAULT_CONTEXT_WINDOW))
        system = "\n".join(message.content for message in messages if message.role == "system")
        user, history = self._agent_history(messages)
        last_error: Exception | None = None
        attempt_log_ids: list[str] = []
        vendor = slot == "vendor_verify" and context.task_call_kind == "vendor_verify"
        native = False
        schema_hint = ""
        for attempt in range(2):
            if context.deadline_monotonic is not None and context.deadline_monotonic <= time.monotonic():
                raise WorkbenchLLMError("模型调用已超过任务截止时间", code="SETTINGS_PROBE_TIMEOUT",
                                        details={"invocation_log_ids": attempt_log_ids})
            started = time.monotonic()
            effective_context = context
            if vendor and attempt == 0:
                effective_context = replace(context, deadline_monotonic=min(
                    context.deadline_monotonic or float("inf"), started + 63.0))
            dispatched = False
            try:
                provider_model = self._agent_model(
                    model, context=effective_context, before_send=effective_context.assert_active,
                )
                model_settings = self._model_settings(model, effective_context, max_output_tokens)
                output = NativeOutput(schema, strict=True) if native else PromptedOutput(schema)
                _sys = "\n".join(part for part in (_PREAMBLE, system, schema_hint) if part)
                agent = Agent(provider_model, output_type=output,
                              system_prompt=[_sys],
                              retries=AgentRetries(output=0 if native else 1, tools=0),
                              model_settings=model_settings)
                if effective_context.assert_active is not None:
                    effective_context.assert_active()
                if context.call_budget is not None:
                    context.call_budget.reserve()
                if effective_context.before_attempt is not None:
                    effective_context.before_attempt()
                dispatched = True
                result = self._run_outbound(agent, user, history, effective_context)
                response = getattr(result, "response", None)
                finish_reason = getattr(response, "finish_reason", None)
                if isinstance(finish_reason, str) and finish_reason in _LENGTH_FINISH_REASONS:
                    raise WorkbenchLLMError(
                        "模型输出在物理上限处被截断，系统将自动缩小批次重试",
                        code="OUTPUT_TOKEN_LIMIT_EXCEEDED", retryable=True,
                        details={"finish_reason": finish_reason, "slot": slot},
                    )
                latency = max(1, round((time.monotonic() - started) * 1000))
                usage = result.usage
                value = result.output
                if not isinstance(value, schema):
                    value = schema.model_validate(_sanitize_for_model(schema, value))
                reasoning_tokens = self._reasoning_tokens(usage)
                cached_input_tokens, cache_write_tokens = self._cache_tokens(usage)
                if context.thinking == "none" and reasoning_tokens:
                    # Some routes (auto/ Flash, Hydrogen) cannot disable
                    # thinking.  Record the observed tokens without prompt or
                    # response body; never fail the call for this alone.
                    logging.getLogger(__name__).info(json.dumps({
                        "event": "thinking_not_disabled", "slot": slot,
                        "model_id": model.model_id, "reasoning_tokens": reasoning_tokens,
                    }, ensure_ascii=False))
                log_id = self._write_log(
                    context, model, status="ok", error_code=None,
                    input_tokens=getattr(usage, "input_tokens", None),
                    output_tokens=getattr(usage, "output_tokens", None),
                    latency_ms=latency, created_at=iso(),
                    reasoning_tokens=reasoning_tokens,
                    cached_input_tokens=cached_input_tokens,
                    cache_write_tokens=cache_write_tokens,
                )
                attempt_log_ids.append(log_id)
                return LLMResult(value=value, invocation=InvocationMeta(
                    log_id=log_id, slot=slot, provider_id=model.provider_id,
                    model_id=model.model_id, input_tokens=getattr(usage, "input_tokens", None),
                    output_tokens=getattr(usage, "output_tokens", None), latency_ms=latency,
                    created_at=iso(), cached_input_tokens=cached_input_tokens,
                    cache_write_tokens=cache_write_tokens,
                    reasoning_tokens=reasoning_tokens,
                ), attempt_log_ids=tuple(attempt_log_ids))
            except Exception as exc:
                last_error = exc
                latency = max(1, round((time.monotonic() - started) * 1000))
                from core.services.workbench.review_graph import ReviewEpochLost
                cur_exc: BaseException | None = exc
                seen_exc: set[int] = set()
                passthrough_exc: BaseException | None = None
                while cur_exc is not None and id(cur_exc) not in seen_exc:
                    seen_exc.add(id(cur_exc))
                    if isinstance(cur_exc, ReviewEpochLost):
                        passthrough_exc = cur_exc
                        break
                    if isinstance(cur_exc, DomainError) and cur_exc.code in {
                        "TENDER_DEADLINE_EXCEEDED", "LLM_CALL_BUDGET_EXCEEDED",
                    }:
                        passthrough_exc = cur_exc
                        break
                    cur_exc = cur_exc.__cause__ or cur_exc.__context__
                if passthrough_exc is not None:
                    if isinstance(passthrough_exc, DomainError):
                        passthrough_exc.details = {
                            **(passthrough_exc.details or {}),
                            "invocation_log_ids": attempt_log_ids,
                        }
                    if passthrough_exc is exc:
                        raise
                    raise passthrough_exc from exc
                if isinstance(exc, WorkbenchLLMError) and (exc.details or {}).get("pre_dispatch"):
                    exc.details = {**exc.details, "invocation_log_ids": attempt_log_ids}
                    raise
                if isinstance(exc, WorkbenchLLMError) and exc.code == "LLM_CALL_BUDGET_EXCEEDED":
                    exc.details = {**(exc.details or {}), "invocation_log_ids": attempt_log_ids}
                    raise
                if not dispatched:
                    if attempt_log_ids and isinstance(exc, WorkbenchLLMError):
                        exc.details = {**(exc.details or {}), "invocation_log_ids": attempt_log_ids}
                    raise
                from core.model_router import protocol_failure_info
                category, upstream_status = protocol_failure_info(exc)
                upstream = self._upstream_error(exc)
                format_error = (category in {"format_incompatible", "schema_validation"}
                                or (category == "unknown" and _format_compatibility_error(exc)))
                if is_output_token_limit_error(exc):
                    error_code = "OUTPUT_TOKEN_LIMIT_EXCEEDED"
                    message = "模型输出在物理上限处被截断，系统将自动缩小批次重试"
                    format_error = False
                    truncation_details = {
                        "finish_reason": finish_reason_of(exc) or "length",
                        "partial_text": partial_text_of(exc),
                    }
                elif upstream is not None and not format_error:
                    error_code, message = upstream
                    truncation_details = {}
                else:
                    error_code = "LLM_SCHEMA_VALIDATION_FAILED" if format_error else "SETTINGS_UPSTREAM_BAD_RESPONSE"
                    message = "模型返回格式不符合业务要求" if format_error else "模型请求失败"
                    truncation_details = {}
                log_id = self._write_log(context, model, status="error", error_code=error_code,
                                         input_tokens=None, output_tokens=None, latency_ms=latency,
                                         created_at=iso())
                attempt_log_ids.append(log_id)
                if vendor:
                    logging.getLogger(__name__).warning(json.dumps({
                        "event": "vendor_llm_attempt_failed", "log_id": log_id, "file_id": context.file_id,
                        "category": category, "http_status": upstream_status, "attempt": attempt + 1,
                    }, ensure_ascii=False, separators=(",", ":")))
                    if attempt == 0 and category in {"format_incompatible", "schema_validation", "transport", "bad_envelope"}:
                        native = (category in {"format_incompatible", "schema_validation"}
                                  and _model_supports_strict_json_schema(schema))
                        delay = random.uniform(0.25, 0.75)
                        if context.deadline_monotonic is None or time.monotonic() + delay < context.deadline_monotonic:
                            time.sleep(delay)
                            continue
                enough_time = (context.deadline_monotonic is None
                               or context.deadline_monotonic - time.monotonic() >= 10.0
                               or context.task_call_kind not in {"body", "addendum"})
                if (not vendor and format_error and attempt == 0 and context.allow_format_retry
                        and enough_time):
                    native = _model_supports_strict_json_schema(schema)
                    if not native:
                        _err_paths = getattr(exc, "errors", None)
                        _paths = []
                        if callable(_err_paths):
                            try:
                                from typing import cast as _cast
                                _raw_errors = list(_cast(Any, _err_paths)() or [])[:8]
                                _paths = [".".join(str(x) for x in _cast(Any, err).get("loc", ()))[:80]
                                          for err in _raw_errors if isinstance(err, dict)]
                            except Exception:
                                _paths = []
                        schema_hint = ("上一轮结构化输出未通过 Schema 校验，请严格按目标字段名与类型重新输出；"
                                       "仅修正以下脱敏字段路径与错误类型：" +
                                       (", ".join(_paths) if _paths else type(exc).__name__))
                    continue
                raise WorkbenchLLMError(message, code=error_code, details={"log_id": log_id,
                                        "protocol_category": category, "upstream_status": upstream_status,
                                        "retryable": error_code == "OUTPUT_TOKEN_LIMIT_EXCEEDED",
                                        **truncation_details,
                                        "invocation_log_ids": attempt_log_ids}) from exc
        if is_output_token_limit_error(last_error):
            raise WorkbenchLLMError("模型输出在物理上限处被截断，系统将自动缩小批次重试",
                                    code="OUTPUT_TOKEN_LIMIT_EXCEEDED", retryable=True,
                                    details={"finish_reason": finish_reason_of(last_error) or "length",
                                             "partial_text": partial_text_of(last_error),
                                             "invocation_log_ids": attempt_log_ids})
        raise WorkbenchLLMError("模型返回格式不符合业务要求", code="LLM_SCHEMA_VALIDATION_FAILED",
                                details={"reason": type(last_error).__name__ if last_error else "unknown",
                                         "invocation_log_ids": attempt_log_ids})

    def _agent_text(self, slot: str, messages: Sequence[ChatMessage], *,
                    context: CallContext, max_output_tokens: int | None = None) -> LLMResult[str]:
        model = self.core.settings.resolve_workbench_model(slot, purpose=context.purpose)
        self._context_guard(messages, max_output_tokens,
                            getattr(model, "context_window", DEFAULT_CONTEXT_WINDOW))
        provider_model = self._agent_model(model, context=context)
        system = "\n".join(message.content for message in messages if message.role == "system")
        user, history = self._agent_history(messages)
        agent = Agent(provider_model, output_type=str,
                      system_prompt=[_PREAMBLE, system] if system else _PREAMBLE,
                      retries=AgentRetries(output=0, tools=0),
                      model_settings=self._model_settings(model, context, max_output_tokens))
        started = time.monotonic()
        try:
            result = self._run_agent(agent, user, history)
            finish_reason = getattr(getattr(result, "response", None), "finish_reason", None)
            if isinstance(finish_reason, str) and finish_reason in _LENGTH_FINISH_REASONS:
                raise WorkbenchLLMError(
                    "模型输出在物理上限处被截断，系统将自动续写或缩小批次",
                    code="OUTPUT_TOKEN_LIMIT_EXCEEDED", retryable=True,
                    details={"finish_reason": finish_reason,
                             "partial_text": str(result.output or "")},
                )
        except Exception as exc:
            latency = max(1, round((time.monotonic() - started) * 1000))
            truncated = is_output_token_limit_error(exc)
            code = "OUTPUT_TOKEN_LIMIT_EXCEEDED" if truncated else "SETTINGS_UPSTREAM_UNREACHABLE"
            message = ("模型输出在物理上限处被截断，系统将自动续写或缩小批次"
                       if truncated else "上游模型网关暂时不可达或返回异常")
            if not truncated:
                classified = self._upstream_error(exc)
                if classified is not None:
                    code, message = classified
            log_id = self._write_log(context, model, status="error", error_code=code,
                                     input_tokens=None, output_tokens=None, latency_ms=latency, created_at=iso())
            if isinstance(exc, DomainError) and not isinstance(exc, WorkbenchLLMError):
                raise
            details = {"reason": type(exc).__name__, "log_id": log_id}
            if truncated:
                details.update({"finish_reason": finish_reason_of(exc) or "length",
                                "partial_text": partial_text_of(exc)})
            raise WorkbenchLLMError(message, code=code, details=details,
                                    retryable=True if truncated else None) from exc
        latency = max(1, round((time.monotonic() - started) * 1000))
        usage = result.usage
        cached_input, cache_write = self._cache_tokens(usage)
        reasoning = self._reasoning_tokens(usage)
        log_id = self._write_log(context, model, status="ok", error_code=None,
                                 input_tokens=getattr(usage, "input_tokens", None),
                                 output_tokens=getattr(usage, "output_tokens", None),
                                 latency_ms=latency, created_at=iso(),
                                 reasoning_tokens=reasoning,
                                 cached_input_tokens=cached_input,
                                 cache_write_tokens=cache_write)
        return LLMResult(value=result.output, invocation=InvocationMeta(
            log_id=log_id, slot=slot, provider_id=model.provider_id, model_id=model.model_id,
            input_tokens=getattr(usage, "input_tokens", None),
            output_tokens=getattr(usage, "output_tokens", None), latency_ms=latency,
            created_at=iso(), cached_input_tokens=cached_input,
            cache_write_tokens=cache_write, reasoning_tokens=reasoning))

    def verify_visual_json_sync(self, plan, pages: Sequence[dict[str, Any] | bytes], schema: type[T], *,
                                context: CallContext, task_call_kind: str = "vendor_visual",
                                max_output_tokens: int | None = None) -> LLMResult[T]:
        """Send real page images to the consent-authorized visual model.

        The caller must pass a plan produced by ``settings.ocr_plan`` for the
        matching purpose.  No outbound request is possible when the plan is
        unauthorized, disabled or of a non-vision mode.
        """
        from types import SimpleNamespace
        from pydantic_ai.messages import BinaryContent

        if not getattr(plan, "authorized", False) or getattr(plan, "mode", "") != "vision_model":
            raise WorkbenchLLMError(
                "视觉核验未授权或未启用，已阻止外发页图",
                code=str(getattr(plan, "reason_code", None) or "VISION_NOT_CONFIGURED"),
                retryable=False,
            )
        settings = getattr(self.core, "settings", None)
        current_plan = getattr(settings, "ocr_plan", None)

        def _assert_visual_consent(message: str) -> None:
            if task_call_kind in {"vendor_visual", "tender_ocr"} and callable(current_plan):
                refreshed = current_plan(purpose=task_call_kind)
                if (not getattr(refreshed, "authorized", False)
                        or getattr(refreshed, "mode", "") != "vision_model"
                        or any(str(getattr(refreshed, key, "") or "") != str(getattr(plan, key, "") or "")
                               for key in ("base_url", "model_id", "provider_id"))):
                    code = ("SETTINGS_OCR_CONSENT_REQUIRED"
                            if task_call_kind == "tender_ocr"
                            else "SETTINGS_REVIEW_VISUAL_CONSENT_REQUIRED")
                    raise WorkbenchLLMError(message, code=code, retryable=False,
                                            details={"pre_dispatch": True})

        _assert_visual_consent("视觉授权或目标已变更，未发送页图")
        base_url = str(getattr(plan, "base_url", "") or "")
        model_id = str(getattr(plan, "model_id", "") or "")
        if not base_url or not model_id:
            raise WorkbenchLLMError("视觉核验模型端点未配置", code="VISION_NOT_CONFIGURED",
                                    retryable=False)
        model = SimpleNamespace(
            requested_slot="ocr.vision", provider_id=getattr(plan, "provider_id", None) or "vision",
            model_id=model_id, base_url=base_url, credential=getattr(plan, "api_key", ""),
            timeout_secs=_vision_timeout_seconds(plan),
            client_ua=getattr(plan, "user_agent", None),
            context_window=int(getattr(plan, "context_window", 0) or DEFAULT_CONTEXT_WINDOW),
        )
        if getattr(context, "thinking", "auto") in {"auto", "default"}:
            context = replace(context, thinking="none")
        current_attempt = {"index": 0}

        def _transport_visual_consent() -> None:
            _assert_visual_consent(
                "视觉授权或目标已变更，未发送页图"
                if current_attempt["index"] == 0 else "视觉授权或目标已变更，未再次发送页图"
            )

        provider_model = self._agent_model(model, context=context, before_send=_transport_visual_consent)
        contents: list[Any] = []
        labels: list[str] = []
        total_bytes = 0
        for index, page in enumerate(pages, start=1):
            image_id = ""
            if isinstance(page, bytes):
                data, media_type = page, "image/png"
                page_no = index
            else:
                data = page.get("data") or page.get("bytes") or page.get("content") or b""
                media_type = str(page.get("media_type") or "image/png")
                page_no = int(page.get("page_no") or page.get("page") or page.get("physical_page_no")
                              or index)
                image_id = str(page.get("image_id") or "")
            if not isinstance(data, (bytes, bytearray)) or not data:
                raise InvalidInputError("视觉核验页图为空", field="pages")
            total_bytes += len(data)
            contents.append(BinaryContent(data=bytes(data), media_type=media_type))
            labels.append(f"第{page_no}页（image_id={image_id}）" if image_id else f"第{page_no}页")
        if not contents:
            raise InvalidInputError("视觉核验至少需要一页图片", field="pages")
        if total_bytes > 24 * 2_500_000:
            raise InvalidInputError("视觉核验页图总大小超出预算", field="pages")
        if task_call_kind == "tender_ocr":
            system = ("[SYSTEM_PREAMBLE_ICT_BIDDING] 你是招标/补遗扫描页 OCR 转录器；"
                      "仅依据随附真实页图逐字转录正文、条款号、★/▲ 标记、表格数值与单位；"
                      "看不清或缺失处标 [难以辨认]，严禁猜测或补写；只输出严格 JSON。")
            user = (f"请逐字转录以下招标/补遗扫描页：{'、'.join(labels)}。"
                    "只输出符合目标 Schema 的 JSON，page_no 必须对应页图页号。")
        else:
            system = ("[SYSTEM_PREAMBLE_ICT_BIDDING] 仅依据随附真实页图识别可见事实；"
                      "看不清、被遮挡或图中不存在的内容必须标记 uncertain 并说明，严禁猜测。只输出严格 JSON。")
            user = (f"请核验以下原厂回稿页图：{'、'.join(labels)}。只输出符合目标 Schema 的 JSON；"
                    "必须原样回填页图对应的 image_id；数值、型号、签章、有效期等必须给出页号与可回查原文。")
        attempt_log_ids: list[str] = []
        for attempt, output in enumerate((PromptedOutput(schema), NativeOutput(schema, strict=True))):
            current_attempt["index"] = attempt
            if context.deadline_monotonic is not None and context.deadline_monotonic <= time.monotonic():
                raise WorkbenchLLMError("视觉核验已超过时间上限", code="SETTINGS_PROBE_TIMEOUT",
                                        details={"invocation_log_ids": attempt_log_ids})
            started = time.monotonic()
            try:
                agent = Agent(provider_model, output_type=output, system_prompt=system,
                              retries=AgentRetries(output=0, tools=0),
                              model_settings=self._model_settings(model, context, max_output_tokens))
                prompt: Any = [*contents, user]

                def _before_visual_send(attempt_index: int = attempt) -> None:
                    _assert_visual_consent(
                        "视觉授权或目标已变更，未发送页图"
                        if attempt_index == 0 else "视觉授权或目标已变更，未再次发送页图"
                    )
                    if context.call_budget is not None:
                        context.call_budget.reserve()

                result = self._run_outbound(agent, prompt, [], context, before_send=_before_visual_send)
                finish_reason = getattr(getattr(result, "response", None), "finish_reason", None)
                if isinstance(finish_reason, str) and finish_reason in _LENGTH_FINISH_REASONS:
                    raise WorkbenchLLMError(
                        "视觉核验输出在模型物理上限处被截断，需人工核对页图",
                        code="OUTPUT_TOKEN_LIMIT_EXCEEDED", retryable=True,
                        details={"finish_reason": finish_reason},
                    )
                usage = result.usage
                value = result.output
                if not isinstance(value, schema):
                    value = schema.model_validate(_sanitize_for_model(schema, value))
                latency = max(1, round((time.monotonic() - started) * 1000))
                cached_input, cache_write = self._cache_tokens(usage)
                reasoning = self._reasoning_tokens(usage)
                log_id = self._write_log(
                    context, model, status="ok", error_code=None,
                    input_tokens=getattr(usage, "input_tokens", None),
                    output_tokens=getattr(usage, "output_tokens", None), latency_ms=latency,
                    created_at=iso(), reasoning_tokens=reasoning,
                    cached_input_tokens=cached_input, cache_write_tokens=cache_write,
                )
                attempt_log_ids.append(log_id)
                return LLMResult(value=value, invocation=InvocationMeta(
                    log_id=log_id, slot="ocr.vision", provider_id=str(model.provider_id),
                    model_id=model_id, input_tokens=getattr(usage, "input_tokens", None),
                    output_tokens=getattr(usage, "output_tokens", None), latency_ms=latency,
                    created_at=iso(), cached_input_tokens=cached_input,
                    cache_write_tokens=cache_write, reasoning_tokens=reasoning,
                ), attempt_log_ids=tuple(attempt_log_ids))
            except Exception as exc:
                pre_dispatch_exc: WorkbenchLLMError | None = None
                cur_exc: BaseException | None = exc
                seen_exc: set[int] = set()
                while cur_exc is not None and id(cur_exc) not in seen_exc:
                    seen_exc.add(id(cur_exc))
                    if isinstance(cur_exc, WorkbenchLLMError) and (
                        cur_exc.code == "LLM_CALL_BUDGET_EXCEEDED" or (cur_exc.details or {}).get("pre_dispatch")
                    ):
                        pre_dispatch_exc = cur_exc
                        break
                    cur_exc = cur_exc.__cause__ or cur_exc.__context__
                if pre_dispatch_exc is not None:
                    pre_dispatch_exc.details = {**(pre_dispatch_exc.details or {}), "invocation_log_ids": attempt_log_ids}
                    raise pre_dispatch_exc from (None if pre_dispatch_exc is exc else exc)
                latency = max(1, round((time.monotonic() - started) * 1000))
                format_error = _format_compatibility_error(exc)
                classified = self._upstream_error(exc)
                if is_output_token_limit_error(exc):
                    code, message = "OUTPUT_TOKEN_LIMIT_EXCEEDED", "视觉核验输出在模型物理上限处被截断，需人工核对页图"
                    format_error = False
                elif classified is not None and not format_error:
                    code, message = classified
                elif format_error:
                    code, message = "LLM_SCHEMA_VALIDATION_FAILED", "视觉核验返回格式不符合业务要求"
                else:
                    code, message = "VISION_REQUEST_FAILED", "视觉核验请求失败，需人工复核页图"
                log_id = self._write_log(context, model, status="error", error_code=code,
                                         input_tokens=None, output_tokens=None, latency_ms=latency,
                                         created_at=iso())
                attempt_log_ids.append(log_id)
                if format_error and attempt == 0:
                    settings = getattr(self.core, "settings", None)
                    current_plan = getattr(settings, "ocr_plan", None)
                    if callable(current_plan):
                        refreshed = current_plan(purpose=task_call_kind)
                        if (not getattr(refreshed, "authorized", False)
                                or getattr(refreshed, "mode", "") != "vision_model"
                                or str(getattr(refreshed, "base_url", "") or "") != base_url
                                or str(getattr(refreshed, "model_id", "") or "") != model_id
                                or str(getattr(refreshed, "provider_id", None) or "vision") != model.provider_id):
                            raise WorkbenchLLMError("视觉授权或目标已变更，未再次发送页图",
                                                    code="SETTINGS_REVIEW_VISUAL_CONSENT_REQUIRED",
                                                    retryable=False,
                                                    details={"invocation_log_ids": attempt_log_ids}) from exc
                    continue
                raise WorkbenchLLMError(message, code=code,
                                        details={"reason": type(exc).__name__, "task_call_kind": task_call_kind,
                                                 "log_id": log_id,
                                                 **({"finish_reason": finish_reason_of(exc) or "length",
                                                     "partial_text": partial_text_of(exc)}
                                                    if code == "OUTPUT_TOKEN_LIMIT_EXCEEDED" else {}),
                                                 "invocation_log_ids": attempt_log_ids}) from exc
        raise WorkbenchLLMError("视觉核验返回格式不符合业务要求", code="LLM_SCHEMA_VALIDATION_FAILED")

    def chat_json_sync(self, slot: str, messages: Sequence[ChatMessage], schema: type[T], *,
                       context: CallContext, max_output_tokens: int | None = None) -> LLMResult[T]:
        if slot not in _TEXT_SLOTS:
            raise InvalidInputError("不支持的模型槽位", field="slot")
        try:
            _budget_model = (context.model_override or
                              self.core.settings.resolve_workbench_model(slot, purpose=context.purpose))
            _budget_window = getattr(_budget_model, "context_window", DEFAULT_CONTEXT_WINDOW)
        except Exception:
            _budget_window = DEFAULT_CONTEXT_WINDOW
        self._context_guard(messages, max_output_tokens, _budget_window)
        # Keep the legacy transport injectable for deterministic unit tests;
        # production traffic is handled by the PydanticAI Agent path.
        if getattr(request_json, "__module__", "") == "core.services.outbound_http":
            return self._agent_json(slot, messages, schema, context=context,
                                    max_output_tokens=max_output_tokens)
        model = (context.model_override or
                 self.core.settings.resolve_workbench_model(slot, purpose=context.purpose))
        schema_dict = schema.model_json_schema()
        attempts: list[ChatMessage] = list(messages)
        raw = ""
        last_errors = ""
        for attempt in range(2):
            response_format = (
                {"type": "json_schema", "json_schema": {"name": schema.__name__, "strict": True, "schema": schema_dict}}
                if attempt == 0 else {"type": "json_object"}
            )
            try:
                status, content, input_tokens, output_tokens, latency = self._request(
                    model, attempts, max_output_tokens=max_output_tokens, response_format=response_format,
                )
            except WorkbenchLLMError as exc:
                log_id = self._write_log(context, model, status="error", error_code=exc.code,
                                         input_tokens=None, output_tokens=None, latency_ms=1,
                                         created_at=iso())
                exc.details = {**(exc.details or {}), "log_id": log_id,
                               "invocation_log_ids": [log_id]}
                raise
            if not 200 <= status < 300:
                if attempt == 0 and status in {400, 422}:
                    # Some compatible gateways reject json_schema while
                    # supporting the same JSON object + local validation.
                    log_id = self._write_log(
                        context, model, status="error", error_code="SETTINGS_UPSTREAM_BAD_RESPONSE",
                        input_tokens=input_tokens, output_tokens=output_tokens,
                        latency_ms=latency, created_at=iso(),
                    )
                    attempts = list(messages)
                    continue
                try:
                    self._raise_for_status(status)
                except WorkbenchLLMError as exc:
                    log_id = self._write_log(
                        context, model, status="error", error_code=exc.code,
                        input_tokens=input_tokens, output_tokens=output_tokens,
                        latency_ms=latency, created_at=iso(),
                    )
                    exc.details.update({"log_id": log_id, "status_code": status})
                    raise
            if not content or not content.strip():
                log_id = self._write_log(
                    context, model, status="error", error_code="SETTINGS_UPSTREAM_UNREACHABLE",
                    input_tokens=input_tokens, output_tokens=output_tokens,
                    latency_ms=latency, created_at=iso(),
                )
                raise WorkbenchLLMError("模型网关返回空响应，暂时不可达",
                                        code="SETTINGS_UPSTREAM_UNREACHABLE",
                                        details={"log_id": log_id})
            raw = content
            try:
                parsed = json.loads(self._json_text(content))
                value = schema.model_validate(_sanitize_for_model(schema, parsed))
            except (ValidationError, ValueError, json.JSONDecodeError) as exc:
                last_errors = str(exc)[:4000]
                log_id = self._write_log(
                    context, model, status="error", error_code="LLM_SCHEMA_VALIDATION_FAILED",
                    input_tokens=input_tokens, output_tokens=output_tokens,
                    latency_ms=latency, created_at=iso(),
                )
                if attempt == 1:
                    raise WorkbenchLLMError(
                        "模型返回格式不符合业务要求", code="LLM_SCHEMA_VALIDATION_FAILED",
                        details={"repair_attempts": 1, "log_id": log_id},
                    ) from exc
                attempts = [*messages, ChatMessage("assistant", content or "{}"), ChatMessage(
                    "user", _REPAIR.format(schema=json.dumps(schema_dict, ensure_ascii=False),
                                            errors=last_errors, raw=raw),
                )]
                continue
            created_at = iso()
            log_id = self._write_log(
                context, model, status="ok", error_code=None, input_tokens=input_tokens,
                output_tokens=output_tokens, latency_ms=latency, created_at=created_at,
            )
            return LLMResult(value=value, invocation=InvocationMeta(
                log_id=log_id, slot=slot, provider_id=model.provider_id, model_id=model.model_id,
                input_tokens=input_tokens, output_tokens=output_tokens, latency_ms=latency,
                created_at=iso(),
            ))
        raise WorkbenchLLMError("模型返回格式不符合业务要求", code="LLM_SCHEMA_VALIDATION_FAILED",
                                details={"repair_attempts": 1})

    async def chat_json(self, slot: str, messages: Sequence[ChatMessage], schema: type[T], *,
                        context: CallContext, max_output_tokens: int | None = None) -> LLMResult[T]:
        return await asyncio.to_thread(
            self.chat_json_sync, slot, messages, schema,
            context=context, max_output_tokens=max_output_tokens,
        )

    def chat_text_sync(self, slot: str, messages: Sequence[ChatMessage], *,
                       context: CallContext, max_output_tokens: int | None = None) -> LLMResult[str]:
        if slot not in _TEXT_SLOTS:
            raise InvalidInputError("不支持的模型槽位", field="slot")
        try:
            _budget_model = self.core.settings.resolve_workbench_model(slot, purpose=context.purpose)
            _budget_window = getattr(_budget_model, "context_window", DEFAULT_CONTEXT_WINDOW)
        except Exception:
            _budget_window = DEFAULT_CONTEXT_WINDOW
        self._context_guard(messages, max_output_tokens, _budget_window)
        # Keep the legacy transport injectable for deterministic unit tests;
        # production traffic is handled by the PydanticAI Agent path.
        if getattr(request_json, "__module__", "") == "core.services.outbound_http":
            return self._agent_text(slot, messages, context=context,
                                    max_output_tokens=max_output_tokens)
        model = self.core.settings.resolve_workbench_model(slot, purpose=context.purpose)
        try:
            status, content, input_tokens, output_tokens, latency = self._request(
                model, messages, max_output_tokens=max_output_tokens, response_format=None,
            )
        except WorkbenchLLMError as exc:
            log_id = self._write_log(context, model, status="error", error_code=exc.code,
                                     input_tokens=None, output_tokens=None, latency_ms=1,
                                     created_at=iso())
            exc.details = {**(exc.details or {}), "log_id": log_id,
                           "invocation_log_ids": [log_id]}
            raise
        if not 200 <= status < 300:
            try:
                self._raise_for_status(status)
            except WorkbenchLLMError as exc:
                log_id = self._write_log(
                    context, model, status="error", error_code=exc.code,
                    input_tokens=input_tokens, output_tokens=output_tokens,
                    latency_ms=latency, created_at=iso(),
                )
                exc.details.update({"log_id": log_id, "status_code": status})
                raise
        if not isinstance(content, str) or not content:
            log_id = self._write_log(
                context, model, status="error", error_code="SETTINGS_UPSTREAM_UNREACHABLE",
                input_tokens=input_tokens, output_tokens=output_tokens,
                latency_ms=latency, created_at=iso(),
            )
            raise WorkbenchLLMError("模型网关返回空响应，暂时不可达",
                                    code="SETTINGS_UPSTREAM_UNREACHABLE", details={"log_id": log_id})
        created_at = iso()
        log_id = self._write_log(
            context, model, status="ok", error_code=None, input_tokens=input_tokens,
            output_tokens=output_tokens, latency_ms=latency, created_at=created_at,
        )
        return LLMResult(value=content, invocation=InvocationMeta(
            log_id=log_id, slot=slot, provider_id=model.provider_id, model_id=model.model_id,
            input_tokens=input_tokens, output_tokens=output_tokens, latency_ms=latency, created_at=iso(),
        ))

    async def chat_text(self, slot: str, messages: Sequence[ChatMessage], *,
                        context: CallContext, max_output_tokens: int | None = None) -> LLMResult[str]:
        return await asyncio.to_thread(
            self.chat_text_sync, slot, messages, context=context, max_output_tokens=max_output_tokens,
        )

    async def stream_chat(self, slot: str, messages: Sequence[ChatMessage], *,
                          context: CallContext, max_output_tokens: int | None = None) -> AsyncIterator[LLMChunk]:
        """True incremental stream using the guarded transport and PydanticAI.

        The audit row is written only after the provider stream ends (or
        fails); the compatibility signature and ``LLMChunk`` contract remain
        unchanged for callers and deterministic test doubles.
        """
        if slot not in _TEXT_SLOTS:
            raise InvalidInputError("不支持的模型槽位", field="slot")
        model = self.core.settings.resolve_workbench_model(slot, purpose=context.purpose)
        provider_model = self._agent_model(model, context=context)
        system = "\n".join(message.content for message in messages if message.role == "system")
        user, history = self._agent_history(messages)
        agent = Agent(provider_model, output_type=str,
                      system_prompt=[_PREAMBLE, system] if system else _PREAMBLE,
                      retries=AgentRetries(output=0, tools=0),
                      model_settings=self._model_settings(model, context, max_output_tokens))
        started = time.monotonic()
        saw_delta = False
        result = None
        try:
            from pydantic_ai import AgentRunResultEvent
            from pydantic_ai.messages import PartDeltaEvent, PartStartEvent, TextPart, TextPartDelta
            async with agent.run_stream_events(user, message_history=history) as events:
                async for event in events:
                    if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
                        if event.part.content:
                            saw_delta = True
                            yield LLMChunk(delta={"text": event.part.content})
                    elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                        if event.delta.content_delta:
                            saw_delta = True
                            yield LLMChunk(delta={"text": event.delta.content_delta})
                    elif isinstance(event, AgentRunResultEvent):
                        result = event.result
            if result is None:
                raise WorkbenchLLMError("模型流式响应未正常结束", code="SETTINGS_UPSTREAM_BAD_RESPONSE")
            if not saw_delta and result.output:
                yield LLMChunk(delta={"text": str(result.output)})
            usage = result.usage
            latency = max(1, round((time.monotonic() - started) * 1000))
            cached_input, cache_write = self._cache_tokens(usage)
            reasoning = self._reasoning_tokens(usage)
            log_id = self._write_log(
                context, model, status="ok", error_code=None,
                input_tokens=getattr(usage, "input_tokens", None),
                output_tokens=getattr(usage, "output_tokens", None),
                latency_ms=latency, created_at=iso(), reasoning_tokens=reasoning,
                cached_input_tokens=cached_input, cache_write_tokens=cache_write,
            )
            yield LLMChunk(done=InvocationMeta(
                log_id=log_id, slot=slot, provider_id=model.provider_id, model_id=model.model_id,
                input_tokens=getattr(usage, "input_tokens", None),
                output_tokens=getattr(usage, "output_tokens", None), latency_ms=latency,
                created_at=iso(), cached_input_tokens=cached_input,
                cache_write_tokens=cache_write, reasoning_tokens=reasoning,
            ))
        except Exception as exc:
            latency = max(1, round((time.monotonic() - started) * 1000))
            code = "SETTINGS_UPSTREAM_BAD_RESPONSE"
            try:
                self._write_log(context, model, status="error", error_code=code,
                                input_tokens=None, output_tokens=None,
                                latency_ms=latency, created_at=iso())
            except Exception:
                pass
            if isinstance(exc, DomainError):
                raise
            raise WorkbenchLLMError("模型流式响应失败", code=code) from exc
