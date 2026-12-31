"""Workbench model slot gates, fallback receipts and status policy (S2.03)."""

from __future__ import annotations

from typing import Any, cast

from core.errors import DomainError, InvalidInputError
from core.models import ActorContext, Scope


class ModelPolicyMixin:
    core: Any
    repo: Any
    llm: Any

    def _require_model(self, slot: str, purpose: str = "regular") -> None:
        """Resolve-only preflight; the business call itself performs the real LLM request."""
        from core.services.workbench.llm_client import WorkbenchLLMClient

        injected = (
            getattr(getattr(self.llm, "chat_text_sync", None), "__func__", None)
            is not WorkbenchLLMClient.chat_text_sync
            or getattr(getattr(self.llm, "chat_json_sync", None), "__func__", None)
            is not WorkbenchLLMClient.chat_json_sync
        )
        if injected:
            return
        try:
            self.core.settings.resolve_workbench_model(slot, purpose=purpose)
        except Exception as exc:
            from core.errors import InvalidModelConfigError

            reason = (getattr(exc, "details", None) or {}).get("reason", "unassigned")
            raise InvalidModelConfigError(
                "当前功能尚未分配可用大模型",
                code="MODEL_NOT_CONFIGURED",
                details={
                    "slot": slot,
                    "purpose": purpose,
                    "reason": reason,
                    "fallback_action": {
                        "type": "explicit_rule_fallback",
                        "label": "使用基础规则兜底（非 AI 生成）",
                        "requires_confirmation": True,
                    },
                },
            ) from exc

    def _ai_gate(self, slot: str, scope: Scope, actor: ActorContext, purpose: str = "regular") -> None:
        from core.services.workbench.llm_client import CallContext, ChatMessage, WorkbenchLLMClient

        # Caller-injected test clients are authoritative.  Do not force them
        # through a real settings probe or a second live request.
        injected = (
            getattr(getattr(self.llm, "chat_text_sync", None), "__func__", None)
            is not WorkbenchLLMClient.chat_text_sync
            or getattr(getattr(self.llm, "chat_json_sync", None), "__func__", None)
            is not WorkbenchLLMClient.chat_json_sync
        )
        if injected:
            return
        try:
            self.core.settings.resolve_workbench_model(slot, purpose=purpose)
        except Exception as exc:
            from core.errors import InvalidModelConfigError

            reason = (getattr(exc, "details", None) or {}).get("reason", "unassigned")
            raise InvalidModelConfigError(
                "当前功能尚未分配可用大模型",
                code="MODEL_NOT_CONFIGURED",
                details={
                    "slot": slot,
                    "purpose": purpose,
                    "reason": reason,
                    "fallback_action": {
                        "type": "explicit_rule_fallback",
                        "label": "使用基础规则兜底（非 AI 生成）",
                        "requires_confirmation": True,
                    },
                },
            ) from exc
        try:
            self.llm.chat_text_sync(
                slot,
                [
                    ChatMessage(
                        "system", "你是织标工作台（TenderWeave）结构化业务助手。请只返回简短确认，不编造事实。"
                    ),
                    ChatMessage("user", f"确认开始 {slot} 任务。"),
                ],
                context=CallContext(scope, actor, f"workbench:{slot}", purpose=cast(Any, purpose), thinking="none"),
                max_output_tokens=None,
            )
        except Exception as exc:
            fallback = {
                "type": "explicit_rule_fallback",
                "label": "使用基础规则兜底（非 AI 生成）",
                "requires_confirmation": True,
            }
            if isinstance(exc, DomainError):
                details = dict(getattr(exc, "details", None) or {})
                details.setdefault("fallback_action", fallback)
                exc.details = details
                raise
            from core.errors import UpstreamUnavailableError
            from core.storage.settings import SettingsError

            if isinstance(exc, SettingsError):
                raise UpstreamUnavailableError(
                    "模型网关调用失败，未生成伪造结果",
                    code=exc.code,
                    details={**(exc.details or {}), "slot": slot, "purpose": purpose, "fallback_action": fallback},
                ) from exc
            raise UpstreamUnavailableError(
                "模型网关调用失败，未生成伪造结果",
                code="SETTINGS_UPSTREAM_UNREACHABLE",
                details={
                    "slot": slot,
                    "purpose": purpose,
                    "reason": "upstream_unreachable",
                    "fallback_action": fallback,
                },
            ) from exc

    def _fallback_receipt(
        self, scope: Scope, actor: ActorContext, slot: str, receipt: dict[str, Any]
    ) -> dict[str, Any]:
        from core.errors import InvalidInputError
        from uuid import uuid4

        if self.repo.state_mode_if_exists(scope, actor) != "v11":
            raise InvalidInputError("规则兜底仅适用于 V1.1 工作台", field="allow_rule_fallback")
        with self.repo.open(scope, actor) as (_paths, conn, _repo):
            from core.services.workbench.repository import json_dump, json_load, normalize_task_result

            task_id = receipt.get("task_id")
            if task_id:
                row = conn.execute(
                    "SELECT result_json FROM workbench_tasks WHERE project_id=? AND lot_id=? AND task_id=?",
                    (scope.project_id, scope.lot_id, task_id),
                ).fetchone()
                result = json_load(row["result_json"] if row else None, {})
                result.update({"fallback_mode": "rule_only", "fallback_label": "基础规则兜底模式（非 AI 生成）"})
                result = normalize_task_result(result)
                conn.execute(
                    "UPDATE workbench_tasks SET result_json=?,updated_at=? WHERE project_id=? AND lot_id=? AND task_id=?",
                    (
                        json_dump(result),
                        __import__("core.services.workbench.repository", fromlist=["iso"]).iso(),
                        scope.project_id,
                        scope.lot_id,
                        task_id,
                    ),
                )
            conn.execute(
                """INSERT INTO llm_invocation_logs(
                       log_id,project_id,lot_id,slot,provider_id,model_id,status,error_code,
                       input_tokens,output_tokens,latency_ms,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    f"LOG-{uuid4().hex[:20]}",
                    scope.project_id,
                    scope.lot_id,
                    slot,
                    None,
                    None,
                    "fallback_explicit",
                    "EXPLICIT_RULE_FALLBACK",
                    None,
                    None,
                    None,
                    __import__("core.services.workbench.repository", fromlist=["iso"]).iso(),
                ),
            )
        return {**receipt, "fallback_mode": "rule_only", "fallback_label": "基础规则兜底模式（非 AI 生成）"}

    @staticmethod
    def _is_model_unavailable(exc: Exception) -> bool:
        from core.errors import InvalidModelConfigError, UpstreamUnavailableError
        from core.storage.settings import SettingsError
        from core.services.workbench.llm_client import WorkbenchLLMError

        code = str(getattr(exc, "code", "") or "")
        return isinstance(
            exc, (WorkbenchLLMError, SettingsError, InvalidModelConfigError, UpstreamUnavailableError)
        ) or (
            code.startswith("MODEL_")
            or code.startswith("SETTINGS_UPSTREAM")
            or code
            in {
                "UPSTREAM_RATE_LIMITED",
                "UPSTREAM_TIMEOUT",
                "OUTPUT_TOKEN_LIMIT_EXCEEDED",
                "PROMPT_CONTEXT_LIMIT",
            }
        )

    def model_status(self, scope: Scope, actor: ActorContext, slot: str) -> dict[str, Any]:
        self.core.access.authorize(actor, scope, "lot.read")
        from core.errors import DomainError

        allowed = {"tender_parse", "vendor_verify", "deviation", "draft_rewrite", "bid_review", "copilot"}
        if slot not in allowed:
            raise InvalidInputError("不支持的模型状态槽位", field="slot")
        try:
            resolved = self.core.settings.resolve_workbench_model(slot)
            return {
                "slot": slot,
                "effective_slot": resolved.effective_slot,
                "effective_model_name": resolved.model_id,
                "status": "ready",
                "settings_revision": resolved.config_revision,
            }
        except Exception as exc:
            details = getattr(exc, "details", None) or {}
            reason = str(details.get("reason") or "")
            status = "unassigned" if reason in {"unassigned", "model_disabled", "no_model"} else "unavailable"
            revision = 0
            try:
                revision = int(self.core.settings._read().revision)
            except Exception:
                pass
            if isinstance(exc, DomainError) and getattr(exc, "status", None) not in {None, 422, 503}:
                raise
            return {
                "slot": slot,
                "effective_slot": None,
                "effective_model_name": None,
                "status": status,
                "settings_revision": revision,
            }
