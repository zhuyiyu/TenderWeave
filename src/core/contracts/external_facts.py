"""Strict contracts for host-supplied external fact packs (GAW never fetches URLs)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

EVIDENCE_LOCAL_REGISTERED = "registered_local_source"
EVIDENCE_WEB_EXCERPT_PENDING = "web_excerpt_pending_verify"
Comparator = Literal[">=", "<=", ">", "<", "==", "=", "≥", "≤", "＞", "＜", "＝"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ExternalFactItem(_Strict):
    field: str = Field(min_length=1, max_length=80, pattern=r"^[a-z][a-z0-9_]*$")
    value: str = Field(min_length=1, max_length=500)
    locator: str = Field(min_length=1, max_length=200)
    quote: str = Field(min_length=6, max_length=500)
    lot_id: str | None = Field(default=None, max_length=120)
    device_key: str | None = Field(default=None, max_length=120)
    clause_id: str | None = Field(default=None, max_length=120)
    unit: str | None = Field(default=None, max_length=40)
    comparator: Comparator | None = None


class ExternalFactsPack(_Strict):
    """Structured findings returned by the host agent's own online search ability."""

    baseline_revision: str = Field(min_length=1, max_length=120)
    publisher: str = Field(min_length=1, max_length=200)
    url: str = Field(min_length=8, max_length=2000)
    published_at: datetime
    retrieved_at: datetime
    source_doc_id: str | None = Field(default=None, pattern=r"^DOC-[A-Z0-9_-]+$")
    apply_to_baseline: bool = False
    facts: list[ExternalFactItem] = Field(min_length=1, max_length=200)

    @field_validator("url")
    @classmethod
    def _http_url_only(cls, value: str) -> str:
        if any(ch.isspace() for ch in value):
            raise ValueError("url 不允许包含空白字符")
        try:
            parsed = urlparse(value)
            port = parsed.port
            hostname = parsed.hostname
        except ValueError as exc:
            raise ValueError("url 仅允许合法的 http/https 地址") from exc
        if parsed.scheme.lower() not in {"http", "https"} or not hostname:
            raise ValueError("url 仅允许合法的 http/https 地址")
        if port is not None and not 1 <= port <= 65535:
            raise ValueError("url 仅允许合法的 http/https 地址")
        return value

    @field_validator("published_at", "retrieved_at")
    @classmethod
    def _aware_tz(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("时间必须为带时区的 ISO8601 格式")
        return value

    @model_validator(mode="after")
    def _timeline_order(self) -> ExternalFactsPack:
        if self.published_at > self.retrieved_at:
            raise ValueError("published_at 不得晚于 retrieved_at")
        return self

    def evidence_status(self, registered_source_doc_ids: Iterable[str] | None = None) -> str:
        """Only a locally registered source document may enter verified comparison."""
        if self.source_doc_id and self.source_doc_id in set(registered_source_doc_ids or ()):
            return EVIDENCE_LOCAL_REGISTERED
        return EVIDENCE_WEB_EXCERPT_PENDING
