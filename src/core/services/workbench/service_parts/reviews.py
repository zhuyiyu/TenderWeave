"""Workbench reviews methods."""

from __future__ import annotations

from typing import Any
from core.models import ActorContext, Scope


class ReviewsMixin:
    _ai_gate: Any
    _fallback_receipt: Any
    overrides: Any
    repo: Any
    review: Any

    def create_review(
        self, scope: Scope, actor: ActorContext, body, *, allow_rule_fallback: bool = True
    ) -> dict[str, Any]:
        self.review._validate_body(scope, body)
        if not allow_rule_fallback:
            self._ai_gate("bid_review", scope, actor)
        with self.repo.heavy():
            result = self.review.create_run(scope, actor, body)
        return self._fallback_receipt(scope, actor, "bid_review", result) if allow_rule_fallback else result

    def reviews(self, scope: Scope, actor: ActorContext, **kwargs) -> dict[str, Any]:
        return self.review.list_runs(scope, actor, **kwargs)

    def create_review_v12(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        return self.review.create_run_v12(scope, actor, body)

    def resume_review_v12(self, scope: Scope, actor: ActorContext, report_id: str, body) -> dict[str, Any]:
        return self.review.resume_run_v12(scope, actor, report_id, body)

    def review_v12(
        self,
        scope: Scope,
        actor: ActorContext,
        report_id: str,
        cursor: str | None = None,
        limit: int = 50,
        group: str | None = None,
    ) -> dict[str, Any]:
        return self.review.get_run_v12(scope, actor, report_id, cursor=cursor, limit=limit, group=group)

    def export_review_checklist(self, scope: Scope, actor: ActorContext, report_id: str, body) -> dict[str, Any]:
        return self.review.export_review_checklist(scope, actor, report_id, body)

    def sanitize_review_docx(self, scope: Scope, actor: ActorContext, report_id: str, body) -> dict[str, Any]:
        return self.review.sanitize_review_docx(scope, actor, report_id, body)

    def review_view(
        self, scope: Scope, actor: ActorContext, report_id: str, cursor: str | None = None, limit: int = 50
    ) -> dict[str, Any]:
        return self.review.get_run(scope, actor, report_id, cursor=cursor, limit=limit)

    def review_disposition(
        self, scope: Scope, actor: ActorContext, report_id: str, finding_id: str, body
    ) -> dict[str, Any]:
        return self.review.disposition(scope, actor, report_id, finding_id, body)

    def export_review(self, scope: Scope, actor: ActorContext, report_id: str, body) -> dict[str, Any]:
        return self.review.export(scope, actor, report_id, body)

    def audit(self, scope: Scope, actor: ActorContext, **kwargs) -> dict[str, Any]:
        return self.overrides.audit(scope, actor, **kwargs)
