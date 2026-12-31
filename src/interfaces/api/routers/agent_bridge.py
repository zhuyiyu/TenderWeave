"""V1.6 Agent Bridge routes (Sidecar proxy, AG-UI SSE, redacted turns)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from core.errors import InvalidInputError, ScopeDeniedError, UpstreamUnavailableError
from core.models import ActorContext
from interfaces.api.dependencies import _require_auth, _scope
from interfaces.api.agent_bridge_runtime import (
    STATIC_ENGINES,
    AgentRunBody,
    AgentDecisionBody,
    AgentCancelBody,
    _SIDECAR_VERSION,
    _sidecar_json,
    _sidecar_post,
    open_sidecar_stream,
    iter_stream_lines,
    _offline_health,
    _normalize_engine,
    _screen_payload,
    _model_choice,
    _action_privacy_map,
    _scrub,
    _event_frame,
    _persist_turn,
)

_LOG = logging.getLogger(__name__)
_ERROR_SUMMARY_BY_CODE = {
    "ACTION_HTTP_404": "目标接口或数据不存在，请刷新后重试",
    "SCOPE_DENIED": "当前权限不支持直接执行该操作，请人工确认",
    "ACTION_TIMEOUT": "调用超时，请稍后重试",
}
_DEFAULT_ERROR_SUMMARY_ZH = "操作未完成，请检查当前状态或配置后重试"


def _safe_action_error_summary(code: object) -> str:
    return _ERROR_SUMMARY_BY_CODE.get(str(code or ""), _DEFAULT_ERROR_SUMMARY_ZH)


def _sanitize_error_summary(payload: dict[str, Any], fragments: set[str]) -> str:
    raw = str(payload.get("summary_zh") or payload.get("message_zh") or "").strip()
    upper = raw.upper()
    if not raw or raw[0] in "{[" or "TRACEBACK" in upper or "STACK" in upper and " AT " in upper:
        raw = ""
    cleaned = _scrub(raw, fragments).replace("\n", " ").strip()[:120]
    return cleaned or "操作未完成，请稍后重试"


def _run_owned_by(request: Request, run_id: str, actor: ActorContext, project_id: str, lot_id: str) -> bool:
    meta = getattr(request.app.state, "agent_run_meta", {})
    owned = meta.get(run_id)
    if owned is None:
        # Completed run metadata may already be cleaned; allow only same-scope audit in sessions, reject decision/cancel.
        return False
    org_id, pid, lid = owned
    return str(pid) == project_id and str(lid) == lot_id and str(org_id) == str(actor.org_id or "default")


def register(router: APIRouter, service: Any) -> None:
    @router.get("/api/v1/agent/health")
    async def agent_health(request: Request, actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        del actor
        status, body = await _sidecar_json(request, "/internal/health")
        if status == 200 and body.get("ok") is True:
            return {
                "sidecar_available": True,
                "version": _SIDECAR_VERSION,
                "pi_sdk_ready": True,
                "reason_zh": None,
            }
        return _offline_health()

    @router.get("/api/v1/agent/engines")
    async def agent_engines(request: Request, actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        del actor
        status, body = await _sidecar_json(request, "/internal/engines")
        if status == 200 and isinstance(body.get("engines"), list):
            return {
                "sidecar_available": True,
                "engines": body["engines"],
                "version": body.get("sidecar_version", _SIDECAR_VERSION),
            }
        return {
            "sidecar_available": False,
            "engines": [dict(item) for item in STATIC_ENGINES],
            "version": _SIDECAR_VERSION,
            "reason_zh": "Agent Sidecar 未启动；以上为静态引擎元数据",
        }

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/agent/runs")
    async def agent_run(
        project_id: str, lot_id: str, body: AgentRunBody, request: Request, actor: ActorContext = Depends(_require_auth)
    ):
        scope = _scope(project_id, lot_id)
        service.access.authorize(actor, scope, "lot.read")
        engine = _normalize_engine(body.engine_id)
        screen = _screen_payload(request, body)
        base_url, api_key, model_id, vision_model_id, blind_review_model_id = _model_choice(service, body.model_id)
        run_id = body.run_id or f"RUN-{uuid.uuid4().hex[:20]}"
        session_id = body.session_id or f"SES-{uuid.uuid4().hex[:16]}"
        if len(body.context_chips) > 50:
            raise InvalidInputError("ContextChip 数量超过上限", field="context_chips")
        token = request.app.state.auth.issue_agent_run_token(
            f"agent:sidecar:{run_id}",
            org_id=str(actor.org_id or "default"),
            project_id=project_id,
            lot_id=lot_id,
            delegated_by=actor.operator,
            run_id=run_id,
            ttl=900,
        )
        if not hasattr(request.app.state, "agent_run_tokens"):
            request.app.state.agent_run_tokens = {}
        request.app.state.agent_run_tokens[run_id] = token
        if not hasattr(request.app.state, "agent_run_meta"):
            request.app.state.agent_run_meta = {}
        org_id = str(actor.org_id or "default")
        request.app.state.agent_run_meta[run_id] = (org_id, project_id, lot_id)
        sidecar_request = {
            "run_id": run_id,
            "session_id": session_id,
            "engine_id": engine,
            "org_id": str(actor.org_id or "default"),
            "project_id": project_id,
            "lot_id": lot_id,
            "actor_subject": actor.operator,
            "prompt": body.prompt,
            "context_chips": body.context_chips,
            "gaw_api_base": os.environ.get("GAW_API_BASE_URL", "http://127.0.0.1:8000"),
            "gaw_agent_token": token,
            "gaw_cli_bin_dir": str(Path(sys.executable).parent),
            "model_config": {
                "base_url": base_url,
                "api_key": api_key,
                "model_id": model_id,
                "vision_model_id": vision_model_id,
                "blind_review_model_id": blind_review_model_id,
            },
            "privacy_no_persist": bool(body.privacy_no_persist),
            "skills_dir": os.environ.get("GAW_SKILLS_DIR", str(Path(os.getcwd()) / "skills")),
        }
        if screen is not None:
            sidecar_request["screen_context"] = screen

        async def stream_events():
            current_event: str | None = None
            data_parts: list[str] = []
            assistant_parts: list[str] = []
            events: list[dict[str, Any]] = []
            call_actions: dict[str, str] = {}
            sensitive_actions = _action_privacy_map()
            fragments: set[str] = set()
            had_sensitive_action = False
            finish_status = "failed"
            finished: dict[str, Any] | None = None
            terminal_sent = False
            try:
                status, stream = await open_sidecar_stream(request, "/internal/runs", sidecar_request)
                if status != 200:
                    terminal_sent = True
                    yield _event_frame(
                        "RUN_ERROR",
                        {
                            "run_id": run_id,
                            "code": "SIDECAR_UNAVAILABLE",
                            "message_zh": "Agent Sidecar 当前不可用，请稍后重试",
                            "retryable": True,
                            "action": "请启动或检查 Sidecar 服务",
                        },
                    )
                    _LOG.warning("agent_sidecar_status %s", status)
                    return

                async def _lines_with_flush():
                    async for item in iter_stream_lines(stream):
                        yield item
                    yield ""

                async for line in _lines_with_flush():
                    if line.startswith("event:"):
                        current_event = line[6:].strip()
                    elif line.startswith("data:"):
                        data_parts.append(line[5:].strip())
                    elif line == "" and current_event:
                        payload: dict[str, Any] = {}
                        try:
                            parsed = json.loads("\n".join(data_parts) or "{}")
                            payload = parsed if isinstance(parsed, dict) else {}
                        except ValueError:
                            payload = {}
                        event_type = current_event
                        current_event = None
                        data_parts = []
                        if event_type == "TEXT_DELTA":
                            delta = _scrub(str(payload.get("delta") or ""), fragments)
                            payload = {**payload, "delta": delta}
                            assistant_parts.append(delta)
                        elif event_type == "TOOL_CALL_START":
                            call_actions[str(payload.get("call_id") or "")] = str(payload.get("action_id") or "")
                        elif event_type == "TOOL_CALL_RESULT":
                            action_id = call_actions.get(str(payload.get("call_id") or ""), "")
                            sensitive = (not sensitive_actions.get(action_id, True)) or bool(payload.get("redacted"))
                            is_error = str(payload.get("status") or "ok") == "error"
                            if is_error:
                                error_code = str(payload.get("error_code") or payload.get("code") or "").strip()
                                duration = int(payload.get("duration_ms") or 0)
                                run_id_value = str(payload.get("run_id") or run_id)
                                call_id_value = str(payload.get("call_id") or "")
                                if sensitive:
                                    had_sensitive_action = True
                                    for key in ("summary_zh", "message_zh", "detail", "data", "result"):
                                        value = payload.get(key)
                                        if isinstance(value, str) and len(value) >= 4:
                                            fragments.add(value[:4000])
                                    payload = {
                                        "run_id": run_id_value,
                                        "call_id": call_id_value,
                                        "status": "error",
                                        "duration_ms": duration,
                                        "summary_zh": _safe_action_error_summary(error_code),
                                        "target_ids": [],
                                        "redacted": False,
                                    }
                                else:
                                    raw_targets = payload.get("target_ids")
                                    targets = (
                                        [str(item)[:80] for item in raw_targets[:20]]
                                        if isinstance(raw_targets, list)
                                        else []
                                    )
                                    payload = {
                                        "run_id": run_id_value,
                                        "call_id": call_id_value,
                                        "status": "error",
                                        "duration_ms": duration,
                                        "summary_zh": _sanitize_error_summary(payload, fragments),
                                        "target_ids": targets,
                                        "redacted": False,
                                    }
                                if error_code:
                                    payload["error_code"] = error_code[:80]
                            elif sensitive:
                                had_sensitive_action = True
                                for key in ("summary_zh", "message_zh", "detail", "data", "result"):
                                    value = payload.get(key)
                                    if isinstance(value, str) and len(value) >= 4:
                                        fragments.add(value[:4000])
                                payload = {
                                    "run_id": str(payload.get("run_id") or run_id),
                                    "call_id": str(payload.get("call_id") or ""),
                                    "status": str(payload.get("status") or "ok"),
                                    "duration_ms": int(payload.get("duration_ms") or 0),
                                    "summary_zh": "敏感动作结果已脱敏，不落聊天历史",
                                    "target_ids": [],
                                    "redacted": True,
                                }
                        events.append({"type": event_type, "payload": payload})
                        if event_type == "RUN_FINISHED":
                            terminal_sent = True
                            finish_status = str(payload.get("status") or "completed")
                            finished = payload
                            try:
                                turn_id = await asyncio.to_thread(
                                    _persist_turn,
                                    service,
                                    scope,
                                    actor,
                                    run_id=run_id,
                                    session_id=session_id,
                                    engine_id=engine,
                                    model_id=model_id,
                                    prompt=body.prompt,
                                    assistant_text="".join(assistant_parts),
                                    events=events,
                                    status=finish_status,
                                    fragments=fragments,
                                    suppress_text_persist=bool(body.privacy_no_persist) or had_sensitive_action,
                                )
                            except Exception as exc:
                                _LOG.warning("agent_turn_persist_failed %s", type(exc).__name__)
                                turn_id = ""
                            payload = {**payload, "persisted_turn_id": turn_id}
                            yield _event_frame(event_type, payload)
                        else:
                            if event_type == "RUN_ERROR":
                                terminal_sent = True
                            yield _event_frame(event_type, payload)
                if not terminal_sent:
                    early_error = {
                        "run_id": run_id,
                        "code": "STREAM_CLOSED_EARLY",
                        "message_zh": "助手连接意外中断，本次运行已结束",
                        "retryable": True,
                        "action": "请重新发起对话或稍后重试",
                    }
                    events.append({"type": "RUN_ERROR", "payload": early_error})
                    terminal_sent = True
                    yield _event_frame("RUN_ERROR", early_error)
            except Exception:
                if not terminal_sent:
                    lost_error = {
                        "run_id": run_id,
                        "code": "SIDECAR_UNAVAILABLE",
                        "message_zh": "Agent Sidecar 未启动或不可达；业务画布仍可正常使用",
                        "retryable": True,
                        "action": "请在设置中检查 Sidecar 服务",
                    }
                    events.append({"type": "RUN_ERROR", "payload": lost_error})
                    yield _event_frame("RUN_ERROR", lost_error)
            finally:
                if finished is None and not terminal_sent:
                    try:
                        asyncio.get_running_loop().create_task(
                            _sidecar_post(request, f"/internal/runs/{run_id}/cancel", {})
                        )
                    except Exception:
                        pass
                if finished is None:
                    try:
                        await asyncio.to_thread(
                            _persist_turn,
                            service,
                            scope,
                            actor,
                            run_id=run_id,
                            session_id=session_id,
                            engine_id=engine,
                            model_id=model_id,
                            prompt=body.prompt,
                            assistant_text="".join(assistant_parts),
                            events=events,
                            status="failed",
                            fragments=fragments,
                            suppress_text_persist=bool(body.privacy_no_persist) or had_sensitive_action,
                        )
                    except Exception as exc:
                        _LOG.debug("agent_failed_turn_persist_skip %s", type(exc).__name__)
                token_store = getattr(request.app.state, "agent_run_tokens", {})
                token_store.pop(run_id, None)
                meta_store = getattr(request.app.state, "agent_run_meta", {})
                meta_store.pop(run_id, None)
                try:
                    request.app.state.auth.revoke_agent_run(run_id)
                except Exception:
                    pass

        return StreamingResponse(
            stream_events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
        )

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/agent/runs/{run_id}/decision")
    async def agent_decision(
        project_id: str,
        lot_id: str,
        run_id: str,
        body: AgentDecisionBody,
        request: Request,
        actor: ActorContext = Depends(_require_auth),
    ):
        scope = _scope(project_id, lot_id)
        service.access.authorize(actor, scope, "lot.read")
        if actor.actor_type != "human":
            raise ScopeDeniedError("内联拍板仅限具名自然人", field="actor_type")
        if not _run_owned_by(request, run_id, actor, project_id, lot_id):
            raise ScopeDeniedError("Agent 运行不属于当前标包或组织", field="run_id")
        status = await _sidecar_post(request, f"/internal/runs/{run_id}/decision", body.model_dump(exclude_none=True))
        if status == 0:
            raise UpstreamUnavailableError(
                "Agent Sidecar 不可达，无法提交拍板", details={"reason_code": "SIDECAR_UNAVAILABLE"}
            )
        if status >= 400:
            raise ScopeDeniedError("Sidecar 拒绝拍板或运行已结束", field="run_id")
        return {"ok": True}

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/agent/runs/{run_id}/cancel")
    async def agent_cancel(
        project_id: str,
        lot_id: str,
        run_id: str,
        body: AgentCancelBody,
        request: Request,
        actor: ActorContext = Depends(_require_auth),
    ):
        del body
        scope = _scope(project_id, lot_id)
        service.access.authorize(actor, scope, "lot.read")
        if not _run_owned_by(request, run_id, actor, project_id, lot_id):
            raise ScopeDeniedError("Agent 运行不属于当前标包或组织", field="run_id")
        status = await _sidecar_post(request, f"/internal/runs/{run_id}/cancel", {})
        token = getattr(request.app.state, "agent_run_tokens", {}).pop(run_id, "")
        if token:
            request.app.state.auth.revoke_token(token)
        request.app.state.auth.revoke_agent_run(run_id)
        if status == 0:
            return {"ok": True, "sidecar_available": False, "message_zh": "已吊销 Run Token；Sidecar 不可达"}
        if status >= 400:
            return {"ok": True, "sidecar_available": True, "message_zh": "运行已结束或 Sidecar 拒绝取消"}
        return {"ok": True, "sidecar_available": True}

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/agent/sessions")
    def agent_sessions(
        project_id: str,
        lot_id: str,
        session_id: str | None = None,
        limit: int = 50,
        actor: ActorContext = Depends(_require_auth),
    ):
        scope = _scope(project_id, lot_id)
        service.access.authorize(actor, scope, "lot.read")
        safe_limit = max(1, min(int(limit or 50), 200))
        wb = service.workbench
        with wb.repo.open(scope, actor) as (_paths, conn, _repo):
            params: list[Any] = [str(scope.org_id), project_id, lot_id]
            sql = (
                "SELECT turn_id,session_id,turn_no,run_id,engine_id,status,prompt_text,"
                "assistant_text,events_json,model_id,created_at FROM agent_session_turns "
                "WHERE org_id=? AND project_id=? AND lot_id=?"
            )
            if session_id:
                sql += " AND session_id=?"
                params.append(session_id)
            sql += " ORDER BY created_at DESC LIMIT ?"
            params.append(safe_limit)
            rows = conn.execute(sql, params).fetchall()
        items = []
        for row in rows:
            items.append(
                {
                    "turn_id": row["turn_id"],
                    "session_id": row["session_id"],
                    "turn_no": int(row["turn_no"]),
                    "run_id": row["run_id"],
                    "engine_id": row["engine_id"],
                    "status": row["status"],
                    "prompt_text": row["prompt_text"],
                    "assistant_text": row["assistant_text"],
                    "events": json.loads(row["events_json"] or "[]"),
                    "model_id": row["model_id"],
                    "redacted": True,
                    "created_at": row["created_at"],
                }
            )
        return {"items": items, "sessions": items, "session_id": session_id, "next_cursor": None}
