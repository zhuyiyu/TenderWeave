"""Vendor scanned-page and visual model review."""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import Any

from core.models import ActorContext, Scope
from core.services.core import CoreService


class VendorVisualReviewMixin:
    core: CoreService

    def _vendor_visual_review(
        self,
        scope: Scope,
        actor: ActorContext,
        row,
        data: bytes,
        *,
        text: str,
        page_count: int,
        scanned_pages: list[int] | None = None,
        operation_key: str,
        task_id: str | None,
        visual_budget: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Read visible facts from scanned/image material under a consent plan.

        The only network-capable path is the explicitly authorized vision
        branch.  Every other outcome is retained as a visible reason and a
        manual-review requirement instead of silently passing the material.
        """
        from core.contracts.workbench_documents import VisualObservation
        from core.services.workbench.llm_client import CallContext
        from core.security import media_sandbox

        visual_deadline = time.monotonic() + 90.0

        filename = str(row["display_name"] or "")
        is_pdf = data.startswith(b"%PDF-")
        is_image = Path(filename).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
        text_len = len(re.sub(r"\s+", "", text or ""))
        if scanned_pages is None:
            scanned = is_image or bool(is_pdf and (text_len == 0 or (page_count and text_len < 40 * page_count)))
            required_scanned = ([1] if is_image else list(range(1, max(1, page_count or 1) + 1))) if scanned else []
        else:
            required_scanned = list(dict.fromkeys(int(p) for p in scanned_pages if int(p) >= 1))
        if not required_scanned:
            return None
        plan = self.core.settings.ocr_plan(purpose="vendor_visual")
        visual: dict[str, Any] = {
            "mode": plan.mode,
            "authorized": bool(plan.authorized),
            "reason_code": plan.reason_code,
            "state": "manual_review",
            "page_refs": [],
            "scanned_pages": required_scanned,
            "missing_scanned_pages": required_scanned,
            "observations": [],
            "uncertain": [],
            "pages_checked": 0,
            "pages_needed": len(required_scanned),
            "reviewed_pages": 0,
            "attempted_pages": 0,
            "failed_pages": [],
            "verified_facts": [],
        }
        if not plan.authorized or plan.mode != "vision_model":
            visual["message"] = "扫描件/图片存在，视觉核验未授权或未启用，已保留原因并转人工核对。"
            return {
                "needs_manual_review": True,
                "reason_code": plan.reason_code or "VISION_NOT_CONFIGURED",
                "message": visual["message"],
                "visual": visual,
                "verified_facts": [],
                "invocation_log_ids": [],
            }
        budget = visual_budget if visual_budget is not None else {}
        lock = budget.get("lock") or threading.Lock()
        with lock:
            remaining = int(budget.get("remaining", 10_000_000))
            allowance = max(
                0,
                min(
                    len(required_scanned),
                    int(getattr(plan, "max_pages", len(required_scanned)) or len(required_scanned)),
                    remaining,
                ),
            )
            if allowance:
                budget["remaining"] = remaining - allowance
        if allowance <= 0:
            visual["reason_code"] = "VISUAL_PAGE_BUDGET"
            visual["message"] = "本批扫描件页数超出视觉核验预算，已转人工核对。"
            return {
                "needs_manual_review": True,
                "reason_code": "VISUAL_PAGE_BUDGET",
                "message": visual["message"],
                "visual": visual,
                "verified_facts": [],
                "invocation_log_ids": [],
            }
        page_items: list[dict[str, Any]] = []
        try:
            if is_pdf:
                candidates: list[int] = []
                n_scan = len(required_scanned)
                for pos in (0, n_scan - 1, 1, n_scan - 2, 2, n_scan - 3):
                    if 0 <= pos < n_scan:
                        page = required_scanned[pos]
                        if page not in candidates:
                            candidates.append(page)
                for page in required_scanned:
                    if len(candidates) >= allowance:
                        break
                    if page not in candidates:
                        candidates.append(page)
                selected = sorted(candidates[:allowance])
                spec = ",".join(str(page) for page in selected)
                page_iter = media_sandbox.iter_pdf_pages(data, spec, dpi=200, max_pages=allowance)
                try:
                    for page in page_iter:
                        page_items.append(
                            {
                                "data": bytes(page["content"]),
                                "media_type": "image/png",
                                "page_no": int(page["physical_page_no"]),
                            }
                        )
                finally:
                    close_page_iter = getattr(page_iter, "close", None)
                    if callable(close_page_iter):
                        close_page_iter()
            else:
                png = media_sandbox.normalize_image(data)
                page_items.append({"data": bytes(png), "media_type": "image/png", "page_no": 1})
        except Exception:
            visual["reason_code"] = "VISUAL_IMAGE_UNREADABLE"
            visual["message"] = "扫描件或图片无法安全渲染，已转人工核对。"
            return {
                "needs_manual_review": True,
                "reason_code": "VISUAL_IMAGE_UNREADABLE",
                "message": visual["message"],
                "visual": visual,
                "verified_facts": [],
                "invocation_log_ids": [],
            }
        observations: list[dict[str, Any]] = []
        facts: list[dict[str, Any]] = []
        uncertain: list[str] = []
        log_ids: list[str] = []
        pages_checked = 0
        attempted_pages = 0
        failed_pages: list[int] = []
        page_refs_checked: list[int] = []
        current_chunk: list[dict[str, Any]] = []
        try:
            for start in range(0, len(page_items), 2):
                chunk = page_items[start : start + 2]
                current_chunk = chunk
                attempted_pages += len(chunk)
                result = self.core.workbench.llm.verify_visual_json_sync(
                    plan,
                    chunk,
                    VisualObservation,
                    context=CallContext(
                        scope,
                        actor,
                        operation_key,
                        task_id=task_id,
                        purpose="regular",
                        task_call_kind="vendor_visual",
                        thinking="none",
                        file_id=str(row["file_id"]),
                        deadline_monotonic=visual_deadline,
                    ),
                    task_call_kind="vendor_visual",
                    max_output_tokens=None,
                )
                log_ids.extend(getattr(result, "attempt_log_ids", ()) or [result.invocation.log_id])
                pages_checked += len(chunk)
                page_refs_checked.extend(int(page["page_no"]) for page in chunk)
                payload = (
                    result.value.model_dump(mode="json")
                    if hasattr(result.value, "model_dump")
                    else dict(result.value or {})
                )
                observations.append(payload)
                chunk_pages = {int(page["page_no"]) for page in chunk}

                def verified_page(item: dict[str, Any], pages: set[int] = chunk_pages) -> int | None:
                    value = next(
                        (item[key] for key in ("page_ref", "page_no", "page") if item.get(key) is not None), None
                    )
                    if value is None and len(pages) == 1:
                        return next(iter(pages))
                    if type(value) is int and value in pages:
                        return value
                    if isinstance(value, str) and value.isdigit() and int(value) in pages:
                        return int(value)
                    return None

                page_observations = payload.get("observations") or payload.get("pages") or []
                if not page_observations and payload.get("field"):
                    page_observations = [payload]
                for observation in page_observations:
                    if not isinstance(observation, dict):
                        continue
                    observed_page = verified_page(observation)
                    if observed_page is None:
                        uncertain.append("视觉模型页码不明确或未发送，已拒作证据")
                        continue
                    if observation.get("state") == "observed" and str(observation.get("visible_text") or "").strip():
                        facts.append(
                            {
                                "parameter": observation.get("field"),
                                "observed_value": str(observation.get("visible_text") or "").strip(),
                                "source_excerpt": str(observation.get("visible_text") or "").strip(),
                                "page_ref": observed_page,
                                "anchor": {"page": observed_page},
                            }
                        )
                for fact in payload.get("facts") or payload.get("verified_facts") or []:
                    if not isinstance(fact, dict):
                        continue
                    fact_page = verified_page(fact)
                    if fact_page is None:
                        uncertain.append("视觉模型页码不明确或未发送，已拒作证据")
                        continue
                    if fact.get("state") in {"absent", "uncertain"}:
                        uncertain.append(str(fact.get("field") or "视觉内容不确定"))
                        continue
                    excerpt = str(
                        fact.get("source_excerpt") or fact.get("observed_value") or fact.get("visible_text") or ""
                    ).strip()
                    if excerpt:
                        facts.append(
                            {**fact, "page_ref": fact_page, "source_excerpt": excerpt, "observed_value": excerpt}
                        )
                uncertain.extend(str(item) for item in (payload.get("uncertain") or []))
                uncertain.extend(
                    str(item.get("field"))
                    for item in page_observations
                    if isinstance(item, dict) and item.get("state") == "uncertain"
                )
        except Exception as exc:
            log_ids.extend((getattr(exc, "details", None) or {}).get("invocation_log_ids") or [])
            failed_pages = [int(page["page_no"]) for page in current_chunk]
            visual.update(
                {
                    "reason_code": "VISUAL_REVIEW_UPSTREAM_ERROR",
                    "message": "视觉模型本次没有返回可用结果，已转人工核对。",
                    "pages_checked": pages_checked,
                    "reviewed_pages": pages_checked,
                    "attempted_pages": attempted_pages,
                    "failed_pages": failed_pages,
                    "page_refs": page_refs_checked,
                    "observations": observations,
                    "uncertain": uncertain,
                    "verified_facts": facts,
                    "invocation_log_ids": log_ids,
                }
            )
            return {
                "needs_manual_review": True,
                "reason_code": "VISUAL_REVIEW_UPSTREAM_ERROR",
                "message": visual["message"],
                "visual": visual,
                "verified_facts": facts,
                "invocation_log_ids": log_ids,
            }
        page_refs = [int(item["page_no"]) for item in page_items]
        sent_pages = set(page_refs)
        hallucinated_pages = [
            int(fact["page_ref"])
            for fact in facts
            if isinstance(fact, dict)
            and isinstance(fact.get("page_ref"), int)
            and int(fact["page_ref"]) not in sent_pages
        ]
        if hallucinated_pages:
            facts = [
                fact
                for fact in facts
                if isinstance(fact, dict)
                and (not isinstance(fact.get("page_ref"), int) or int(fact["page_ref"]) in sent_pages)
            ]
            uncertain.append("视觉模型返回了未发送页，已拒作证据")
        over_budget = len(required_scanned) > len(page_items)
        covered_pages = {
            int(fact["page_ref"])
            for fact in facts
            if isinstance(fact, dict)
            and isinstance(fact.get("page_ref"), int)
            and str(fact.get("source_excerpt") or fact.get("observed_value") or "").strip()
        }
        missing_scanned_pages = [page for page in required_scanned if page not in covered_pages]
        if missing_scanned_pages:
            uncertain.append("部分扫描页缺少本页可用的视觉文字证据，请人工核对原件")
        visual.update(
            {
                "page_refs": page_refs,
                "scanned_pages": required_scanned,
                "missing_scanned_pages": missing_scanned_pages,
                "observations": observations,
                "uncertain": uncertain,
                "pages_checked": pages_checked,
                "reviewed_pages": pages_checked,
                "attempted_pages": attempted_pages,
                "failed_pages": [],
                "invocation_log_ids": log_ids,
                "verified_facts": facts,
            }
        )
        needs_manual = over_budget or bool(uncertain) or not facts or bool(missing_scanned_pages)
        reason = "VISUAL_PAGE_BUDGET" if over_budget else "VISUAL_EVIDENCE_INCONCLUSIVE" if needs_manual else None
        visual["state"] = "manual_review" if needs_manual else "checked"
        visual["reason_code"] = reason
        if needs_manual:
            visual["message"] = (
                "部分扫描页超出本次视觉核验预算，请人工核对剩余页。"
                if over_budget
                else "视觉核验未能形成充分可回查事实，请人工核对原件。"
            )
        return {
            "needs_manual_review": needs_manual,
            "reason_code": reason,
            "message": visual.get("message"),
            "visual": visual,
            "verified_facts": facts,
            "invocation_log_ids": log_ids,
        }
