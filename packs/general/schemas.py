"""General free-mode output schema & Phase 2a multi-turn history window budget DTOs (S4)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class GeneralAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: str = Field(..., min_length=1)
    used_skills: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class GeneralHistoryMessage(BaseModel):
    """Single persisted general-mode turn message strictly bound to subject + session."""

    model_config = ConfigDict(extra="forbid")

    turn_index: int = Field(..., ge=1)
    role: Literal["user", "assistant"]
    content: str = Field(..., min_length=1, max_length=20000)
    revision: int = Field(..., ge=1)
    created_at: datetime


class GeneralHistoryWindowBudget(BaseModel):
    """S4: Bounded multi-turn history window budget for general free mode.

    Enforces subject/session isolation and explicitly forbids inheriting or
    injecting any bidding project ledger context into free-mode history.
    """

    model_config = ConfigDict(extra="forbid")

    subject_id: str = Field(..., min_length=1, max_length=128)
    session_id: str = Field(..., min_length=1, max_length=128)
    session_revision: int = Field(..., ge=0)
    max_turns: int = Field(default=8, ge=1, le=50)
    max_chars: int = Field(default=16000, ge=500, le=120000)
    max_tokens: int | None = Field(default=4096, ge=256, le=32768)
    truncate_strategy: Literal["drop_oldest_pairs"] = "drop_oldest_pairs"
    allow_project_ledger_injection: Literal[False] = False

    def trim_history(
        self, messages: list[GeneralHistoryMessage]
    ) -> tuple[list[GeneralHistoryMessage], int]:
        """Deterministically trim messages to fit max_turns & max_chars, keeping newest."""
        ordered = sorted(messages, key=lambda m: (m.turn_index, m.revision))
        max_msgs = self.max_turns * 2
        if len(ordered) > max_msgs:
            dropped = len(ordered) - max_msgs
            ordered = ordered[-max_msgs:]
        else:
            dropped = 0
        total_chars = sum(len(m.content) for m in ordered)
        while len(ordered) > 1 and total_chars > self.max_chars:
            removed = ordered.pop(0)
            total_chars -= len(removed.content)
            dropped += 1
        return ordered, dropped


class GeneralTurnEnvelope(BaseModel):
    """Input envelope combining current user prompt with bounded session history."""

    model_config = ConfigDict(extra="forbid")

    budget: GeneralHistoryWindowBudget
    history: list[GeneralHistoryMessage] = Field(default_factory=list)
    current_message: str = Field(..., min_length=1, max_length=20000)
    requested_skills: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_history_within_budget(self) -> "GeneralTurnEnvelope":
        if len(self.history) > self.budget.max_turns * 2:
            raise ValueError("注入历史消息条数超过 max_turns * 2 预算上限")
        if sum(len(m.content) for m in self.history) > self.budget.max_chars:
            raise ValueError("注入历史字符总量超过 max_chars 预算上限")
        return self
