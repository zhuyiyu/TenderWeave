"""Shared StructuredAgentRunner for synchronous bidding pack structured LLM actions.

Consolidates prompt assembly (`base_security_preamble.md` + task prompt + optional
#D049 session header), #D050 hot-reloading model resolution, zero-LLM precheck
rejection, PydanticAI `Agent` setup, and deterministic `@agent.output_validator`
-> `ModelRetry` self-healing across `annotation_incremental`, `deviation_assist`,
and `paragraph_assist`.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Generic, Sequence, TypeVar

from pydantic import BaseModel

from core.models import Finding

TInput = TypeVar("TInput", bound=BaseModel)
TOutput = TypeVar("TOutput", bound=BaseModel)

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


@lru_cache(maxsize=32)
def read_prompt_file(filename: str) -> str:
    return (PROMPTS_DIR / filename).read_text(encoding="utf-8")


def format_blocker_reasons(blockers: Sequence[Finding], *, include_rule_id: bool = True) -> str:
    if include_rule_id:
        return "; ".join(f"[{b.rule_id}/{b.code}/{b.target_id}] {b.message}" for b in blockers)
    return "; ".join(f"[{b.code}/{b.target_id}] {b.message}" for b in blockers)


def resolve_runtime_model(model: Any) -> Any:
    """Resolve either a concrete PydanticAI model or a #D050 hot-reloadable resolver."""
    if callable(model) and not hasattr(model, "request"):
        return model()
    return model


@dataclass(frozen=True)
class StructuredAgentRunner(Generic[TInput, TOutput]):
    """Reusable runner for strongly-typed deterministic-validated LLM actions."""

    agent_name: str
    prompt_file: str
    input_type: type[TInput]
    output_type: type[TOutput]
    prompt_builder: Callable[[TInput], str]
    output_validator: Callable[[TInput, TOutput], Sequence[Finding]]
    retry_prefix: str
    precheck_validator: Callable[[dict[str, Any] | TInput], Sequence[Finding]] | None = None
    precheck_prefix: str = "前置校验拒绝"
    include_rule_id_in_retry: bool = True

    def build_system_prompt(self, *, session_header: str | None = None) -> str:
        parts = [read_prompt_file("base_security_preamble.md"), read_prompt_file(self.prompt_file)]
        if session_header and session_header.strip():
            parts.append(session_header.strip())
        return "\n\n".join(parts)

    def coerce_input(self, raw_input: dict[str, Any] | TInput) -> TInput:
        if isinstance(raw_input, self.input_type):
            return raw_input
        return self.input_type.model_validate(raw_input)

    def run_sync(
        self,
        raw_input: dict[str, Any] | TInput,
        *,
        model: Any,
        retries: int = 2,
        session_header: str | None = None,
    ) -> TOutput:
        from pydantic_ai import Agent, ModelRetry

        if self.precheck_validator is not None:
            pre_blockers = [f for f in self.precheck_validator(raw_input) if f.blocking]
            if pre_blockers:
                reasons = format_blocker_reasons(pre_blockers, include_rule_id=True)
                raise ValueError(f"{self.precheck_prefix}: {reasons}")

        inp = self.coerce_input(raw_input)
        resolved_model = resolve_runtime_model(model)
        agent: Agent[None, TOutput] = Agent(
            resolved_model,
            output_type=self.output_type,
            retries=retries,
            system_prompt=self.build_system_prompt(session_header=session_header),
            name=self.agent_name,
        )

        @agent.output_validator
        def _validate(output: TOutput) -> TOutput:
            blockers = [f for f in self.output_validator(inp, output) if f.blocking]
            if blockers:
                reasons = format_blocker_reasons(blockers, include_rule_id=self.include_rule_id_in_retry)
                raise ModelRetry(f"{self.retry_prefix}：{reasons}")
            return output

        result = agent.run_sync(self.prompt_builder(inp))
        return result.output
