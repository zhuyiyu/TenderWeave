"""V1.6 Agent Bridge: FastAPI proxy to TS Sidecar + AG-UI SSE + redacted turns."""

from __future__ import annotations

import asyncio
import codecs
import json
import logging
import os
import re
import uuid
from typing import Any, Literal

import time
from ipaddress import ip_network
from urllib.parse import urlsplit
from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from core.actions import global_registry
from core.errors import InvalidInputError
from core.models import ActorContext, Scope
from core.services import outbound_http
from interfaces.api.dependencies import parse_screen_context
from core.services.workbench.repository import iso, json_dump

_LOG = logging.getLogger(__name__)
_BANNED_MODEL_RE = re.compile(r"(?:deepseek[-\s]?v4[-\s]?pro|glm[-\s]?5\.3|gemini[-\s]?3\.8)", re.IGNORECASE)
_SECRET_TEXT_RE = re.compile(r"(?:Bearer\s+\S+|ghp_\w+|AKIA\w+)")
_MAX_SCREEN_CONTEXT_BYTES = 4096
_SIDECAR_VERSION = "1.6.0"

STATIC_ENGINES: list[dict[str, Any]] = [
    {
        "engine_id": "builtin",
        "display_name": "内置引擎",
        "protocol": "builtin-sdk",
        "command": [],
        "default_positioning": "默认内置：工具调用、流式对话与拍板暂停恢复",
        "connected": False,
    },
    {
        "engine_id": "acp",
        "display_name": "ACP 兼容引擎",
        "protocol": "acp-stdio",
        "command": ["acp-agent"],
        "default_positioning": "通过 ACP 协议接入外部智能体",
        "connected": False,
    },
]
_ENGINE_IDS = {item["engine_id"] for item in STATIC_ENGINES}


class AgentRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str | None = Field(default=None, min_length=1, max_length=80)
    session_id: str | None = Field(default=None, min_length=1, max_length=80)
    engine_id: str = Field(default="builtin", max_length=40)
    prompt: str = Field(min_length=1, max_length=40_000)
    screen_context: dict[str, Any] | None = None
    context_chips: list[dict[str, Any]] = Field(default_factory=list, max_length=50)
    model_id: str | None = Field(default=None, max_length=200)
    privacy_no_persist: bool = True


class AgentDecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    card_id: str = Field(min_length=1, max_length=80)
    choice: str | None = Field(default=None, max_length=300)
    value: Any = None
    custom_text: str | None = Field(default=None, max_length=4000)
    action: Literal["confirm", "cancel", "retry", "undo"] | None = None


class AgentCancelBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _normalize_engine(value: str) -> str:
    engine = str(value or "").strip()
    if engine not in _ENGINE_IDS:
        raise InvalidInputError("未知引擎", field="engine_id", details={"reason_code": "UNKNOWN_ENGINE"})
    return engine


def _sidecar_base(request: Request) -> str:
    return str(request.app.state.config.agent_sidecar_url).rstrip("/")


def _sidecar_headers(request: Request, *, accept: str = "application/json") -> dict[str, str]:
    return {
        "X-GAW-Sidecar-Secret": str(request.app.state.config.agent_sidecar_secret),
        "Accept": accept,
    }


def _sidecar_policy(base_url: str):
    parts = urlsplit(base_url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    origin = (parts.scheme, parts.hostname or "", port)
    return outbound_http.OutboundPolicy(
        rules={origin: (ip_network("127.0.0.1/32"), ip_network("::1/128"))},
        allow_public=False,
        allow_private=True,
    )


async def _sidecar_json(request: Request, path: str) -> tuple[int, dict[str, Any]]:
    base = _sidecar_base(request)
    timeout = float(request.app.state.config.agent_sidecar_timeout_seconds)
    if path == "/internal/engines":
        timeout = max(timeout, 4.5)
    try:
        status, body = await asyncio.to_thread(
            outbound_http.request_json,
            _sidecar_policy(base),
            base,
            path,
            kind="model",
            method="GET",
            headers=_sidecar_headers(request),
            deadline=time.monotonic() + timeout,
            limit=outbound_http.PROBE_LIMIT,
        )
        return status, body if isinstance(body, dict) else {}
    except Exception:
        return 0, {}


async def _sidecar_post(request: Request, path: str, payload: dict[str, Any]) -> int:
    base = _sidecar_base(request)
    timeout = float(request.app.state.config.agent_sidecar_timeout_seconds)
    try:
        status, _body = await asyncio.to_thread(
            outbound_http.request_json,
            _sidecar_policy(base),
            base,
            path,
            kind="model",
            method="POST",
            payload=payload,
            headers=_sidecar_headers(request),
            deadline=time.monotonic() + timeout,
            limit=outbound_http.PROBE_LIMIT,
        )
        return int(status)
    except Exception:
        return 0


async def iter_stream_lines(stream):
    decoder = codecs.getincrementaldecoder("utf-8")()
    pending = ""
    async for chunk in stream:
        pending += decoder.decode(chunk)
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            yield line.rstrip("\r")
    pending += decoder.decode(b"", final=True)
    if pending:
        yield pending


async def open_sidecar_stream(request: Request, path: str, payload: dict[str, Any]):
    base = _sidecar_base(request)
    headers = _sidecar_headers(request, accept="text/event-stream")
    status, _response_headers, stream = await outbound_http.request_stream(
        _sidecar_policy(base),
        base,
        path,
        method="POST",
        payload=payload,
        headers=headers,
        deadline=time.monotonic() + 660,
        limit=outbound_http.MODEL_LIMIT,
    )
    return status, stream


def _offline_health() -> dict[str, Any]:
    return {
        "sidecar_available": False,
        "version": _SIDECAR_VERSION,
        "pi_sdk_ready": False,
        "reason_zh": "Agent Sidecar 未启动或不可达；左侧五大业务画布仍可正常使用",
    }


def _slot_model_id(service: Any, slot: str, fallback: str) -> str:
    try:
        resolved = service.settings.resolve_workbench_model(slot)
        value = str(getattr(resolved, "model_id", "") or "").strip()
        if value:
            return value
    except Exception:
        pass
    try:
        snapshot = service.settings._read()
        values = service.settings._resolved(snapshot)
        for key in (f"models.{slot}", "ocr.vision" if slot == "vision" else f"models.{slot}"):
            if key in values.values:
                selection = values.value(key)
                if isinstance(selection, dict) and selection.get("mode") == "selected" and selection.get("model_id"):
                    return str(selection["model_id"])
    except Exception:
        pass
    return fallback


def _model_choice(service: Any, requested: str | None) -> tuple[str, str, str, str, str]:
    env_base = os.environ.get("GAW_MODEL_BASE_URL", "http://127.0.0.1:3425/v1")
    env_key = os.environ.get("GAW_MODEL_API_KEY", "local")
    env_model = os.environ.get("GAW_MODEL_ID", "deepseek-v4.1-flash")
    resolved = None
    try:
        resolved = service.settings.resolve_workbench_model("main")
    except Exception:
        resolved = None
    if resolved is not None:
        base = str(resolved.base_url or env_base)
        credential = getattr(resolved, "credential", "")
        key = credential.get_secret_value() if isinstance(credential, SecretStr) else str(credential or "")
        model_id = str(getattr(resolved, "model_id", "") or env_model)
    else:
        base, key, model_id = env_base, env_key, env_model
    selected = requested or model_id or env_model
    vision_id = _slot_model_id(service, "vision", selected)
    blind_id = _slot_model_id(service, "fresh_review_full", selected)
    for model in (selected, vision_id, blind_id):
        if _BANNED_MODEL_RE.search(model):
            raise InvalidInputError("已拦截禁用模型，请切换到允许的业务模型", code="BANNED_MODEL", field="model_id")
    return base, key or "local", selected, vision_id, blind_id


def _screen_payload(request: Request, body: AgentRunBody) -> dict[str, Any] | None:
    from core.actions.registry import ScreenContext

    if body.screen_context is not None:
        try:
            screen = ScreenContext.model_validate(body.screen_context)
        except Exception as exc:
            raise InvalidInputError("screen_context 内容不合法", field="screen_context") from exc
        payload = screen.model_dump(exclude_none=True)
        if len(json.dumps(payload, ensure_ascii=False).encode()) > _MAX_SCREEN_CONTEXT_BYTES:
            raise InvalidInputError("screen_context 超过 4096 字节上限", field="screen_context")
        return payload
    header_screen = parse_screen_context(request)
    return header_screen.model_dump(exclude_none=True) if header_screen is not None else None


def _action_privacy_map() -> dict[str, bool]:
    return {spec.action_id: spec.persist_in_chat_history for spec in global_registry().list_specs()}


def _scrub(text: str, fragments: set[str]) -> str:
    cleaned = _SECRET_TEXT_RE.sub("[redacted]", str(text or ""))
    for fragment in sorted(fragments, key=len, reverse=True):
        if fragment and len(fragment) >= 4:
            cleaned = cleaned.replace(fragment, "[redacted]")
    return cleaned[:30_000]


def _event_frame(event_type: str, payload: dict[str, Any]) -> str:
    return f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _persist_turn(
    service: Any,
    scope: Scope,
    actor: ActorContext,
    *,
    run_id: str,
    session_id: str,
    engine_id: str,
    model_id: str,
    prompt: str,
    assistant_text: str,
    events: list[dict[str, Any]],
    status: str,
    fragments: set[str],
    suppress_text_persist: bool = True,
) -> str:
    wb = service.workbench
    turn_id = f"TURN-{uuid.uuid4().hex[:20]}"
    safe_prompt = _scrub(prompt, fragments)
    safe_events: list[dict[str, Any]] = []
    if suppress_text_persist:
        safe_assistant = "[隐私保护已开启：本轮含敏感内容或未允许落盘，已实时展示但不写入聊天历史]"
        text_delta_count = 0
        for item in events:
            event_type = item.get("type")
            if event_type == "TEXT_DELTA":
                text_delta_count += 1
                continue
            payload = dict(item.get("payload") or {})
            for key in ("detail", "data", "result", "raw", "api_key", "authorization"):
                payload.pop(key, None)
            safe_events.append({"type": event_type, "payload": payload})
        safe_events.append(
            {
                "type": "TEXT_DELTA_REDACTED",
                "payload": {"run_id": run_id, "redacted": True, "chunk_count": text_delta_count},
            }
        )
    else:
        safe_assistant = _scrub(assistant_text, fragments)
        for item in events:
            payload = dict(item.get("payload") or {})
            payload.pop("api_key", None)
            payload.pop("authorization", None)
            safe_events.append({"type": item.get("type"), "payload": payload})
    with wb.repo.transaction(scope, actor) as (_paths, conn, _repo):
        row = conn.execute(
            "SELECT COALESCE(MAX(turn_no),0)+1 AS next_turn FROM agent_session_turns "
            "WHERE org_id=? AND project_id=? AND lot_id=? AND session_id=?",
            (scope.org_id, scope.project_id, scope.lot_id, session_id),
        ).fetchone()
        turn_no = int(row["next_turn"] if row is not None else 1)
        conn.execute(
            """INSERT INTO agent_session_turns(
                   org_id, project_id, lot_id, session_id, turn_no, turn_id, run_id,
                   actor_subject, delegated_by, engine_id, status, prompt_text, assistant_text,
                   events_json, model_id, redacted, created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                scope.org_id,
                scope.project_id,
                scope.lot_id,
                session_id,
                turn_no,
                turn_id,
                run_id,
                actor.operator,
                actor.delegated_by,
                engine_id,
                status,
                safe_prompt,
                safe_assistant,
                json_dump(safe_events),
                model_id,
                1,
                iso(),
            ),
        )
    return turn_id
