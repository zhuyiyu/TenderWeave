from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any
from collections.abc import Mapping, Sequence
from .runtime import ReviewRuntime
from .state import _LOGGER, _escape_untrusted, _semantic_norm

def _review_slice_binding() -> tuple[str, str]:
    """Return ``(prompt_version, semantic_rules)`` for the review-slice L2 cache.

    ``prompt_version`` is bound to ``review_rules_sha8`` only: the 4-element
    ``_build_review_context_fp`` fingerprint and the shared L1 prefix stay
    untouched, while editing ``review_semantic_rules.md`` invalidates stale
    slice conclusions automatically.
    """
    from core.services import writing_prompts

    return (f"review-slice-v2+{writing_prompts.review_rules_sha8()}",
            writing_prompts.review_semantic_rules())

def _build_stable_slices(
    raw_documents: Sequence[dict[str, Any]],
    *,
    visual_context: Mapping[str, str] | None = None,
    max_chars: int = 6000,
) -> list[dict[str, Any]]:
    """Deterministic slices over immutable raw text, with per-slice visual appendix."""
    raw_text = "\n".join(str(item.get("text") or "") for item in raw_documents)
    slices: list[dict[str, Any]] = []
    start = 0
    ordinal = 0
    while start < len(raw_text):
        end = min(len(raw_text), start + max(0, int(max_chars)))
        text = raw_text[start:end]
        appendix = ""
        if visual_context:
            anchors = sorted(set(
                match.group(0) for match in re.finditer(r"\[EMBEDDED_IMAGE[^\]]*\]", text)
            ))
            appendix = "\n".join(str(visual_context.get(anchor) or "")
                                 for anchor in anchors if visual_context.get(anchor))
            appendix = _escape_untrusted(appendix) if appendix else ""
        slices.append({"ordinal": ordinal, "start_cp": start, "end_cp": end,
                       "text": text, "visual_appendix": appendix})
        ordinal += 1
        start = end
    return slices

def _open_star_warning_count(runtime: Any, baseline: int | None) -> tuple[int, bool]:
    """Count unresolved ★ warnings; return (count, query_failed)."""
    if runtime is None:
        return 0, False
    try:
        with runtime.service.repo.open(runtime.scope, runtime.actor) as (_p, conn, _repo):
            if isinstance(baseline, int):
                resolved_baseline = int(baseline)
            else:
                state_row = conn.execute(
                    "SELECT baseline_revision FROM lot_workbench_state "
                    "WHERE project_id=? AND lot_id=?",
                    (runtime.scope.project_id, runtime.scope.lot_id),
                ).fetchone()
                resolved_baseline = int(str(state_row["baseline_revision"] or 0)) if state_row else 0
            star_row = conn.execute(
                "SELECT COUNT(*) AS n FROM tender_extraction_warnings "
                "WHERE project_id=? AND lot_id=? AND baseline_revision=? "
                "AND state='open' AND importance_level='star_disqualify'",
                (runtime.scope.project_id, runtime.scope.lot_id, resolved_baseline),
            ).fetchone()
            return (int(str(star_row["n"] or 0)) if star_row is not None else 0), False
    except Exception as exc:
        _LOGGER.warning("review_star_warning_query_failed %s", type(exc).__name__)
        return 0, True

def _strip_quotes_from_candidate(candidate: dict[str, Any]) -> dict[str, Any]:
    """Return a checkpoint-safe candidate; raw excerpts live in runtime memory."""
    item = dict(candidate)
    for key in ("tender_quote", "bid_quote", "source_quote"):
        item.pop(key, None)
    technical = dict(item.get("technical_detail") or {})
    for key in ("tender_quote", "bid_quote", "commitment_quote", "source_quote", "diff"):
        technical.pop(key, None)
    if technical.get("rule") in {"PROBE_C_SUBJECT_PROJECT", "PROBE_D_EMPTY_CHAPTER", "PROBE_E_PEOPLE_FORMAT"}:
        technical = {"rule": technical["rule"]}
    item["technical_detail"] = technical
    for key in ("tender_anchors", "bid_anchors", "evidence_refs"):
        if isinstance(item.get(key), list):
            item[key] = [_strip_quotes_from_anchor(ref) if isinstance(ref, dict) else ref for ref in item[key]]
    return item

def _strip_quotes_from_anchor(anchor: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(anchor, dict):
        return None
    result = dict(anchor)
    result.pop("source_quote", None)
    return result

def _candidate_topic_key(kind: str, title: str, reason: str, quote: str | None = None) -> tuple[str, str]:
    value = unicodedata.normalize("NFKC", f"{title} {reason}")
    value = re.sub(r"[\d\s\W_]+", "", value, flags=re.UNICODE).casefold()
    return kind, value[:64]

def _valid_score(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if 0 < number <= 100 else None

def _bigram_jaccard(left: str, right: str) -> float:
    a = {left[i:i + 2] for i in range(max(0, len(left) - 1))}
    b = {right[i:i + 2] for i in range(max(0, len(right) - 1))}
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)

def _semantic_duplicate(left: dict[str, Any], right: dict[str, Any],
                         runtime: ReviewRuntime | None = None) -> bool:
    def quote(item: dict[str, Any], side: str) -> str:
        if runtime is not None:
            tender, bid = runtime.candidate_quotes(item)
            return tender if side == "tender" else bid
        technical = item.get("technical_detail") or {}
        return str(item.get(f"{side}_quote") or technical.get(f"{side}_quote")
                   or technical.get("commitment_quote") or "")

    def anchors(item: dict[str, Any], side: str) -> set[tuple[str, int | None]]:
        return {(str(anchor.get("preview_id") or ""), anchor.get("page"))
                for anchor in item.get(f"{side}_anchors") or [] if isinstance(anchor, dict)}

    def positions(item: dict[str, Any]) -> set[str]:
        values = {str(location).strip()
                  for location in (item.get("bid_location"),
                                   (item.get("technical_detail") or {}).get("bid_location"))
                  if str(location or "").strip()}
        values |= {f"{preview}|{page}" for preview, page in anchors(item, "bid")}
        return values

    if anchors(left, "bid") and anchors(right, "bid") and anchors(left, "bid").isdisjoint(anchors(right, "bid")):
        return False
    left_positions, right_positions = positions(left), positions(right)
    if left_positions and right_positions and left_positions.isdisjoint(right_positions):
        return False
    left_tender, right_tender = _semantic_norm(quote(left, "tender")), _semantic_norm(quote(right, "tender"))
    both_tender = len(left_tender) >= 6 and len(right_tender) >= 6
    if both_tender:
        # Distinct tender clauses are different scoring dimensions even when
        # the bid document happens to share one generic missing-evidence line.
        return left_tender in right_tender or right_tender in left_tender
    title_left = _semantic_norm(str(left.get("title") or "") + str(left.get("reason") or ""))
    title_right = _semantic_norm(str(right.get("title") or "") + str(right.get("reason") or ""))
    overlap = _bigram_jaccard(title_left, title_right)
    if overlap >= 0.35:
        return True
    same_tender = anchors(left, "tender") and anchors(left, "tender") == anchors(right, "tender")
    same_bid = anchors(left, "bid") and anchors(left, "bid") == anchors(right, "bid")
    # A shared bid excerpt is not enough by itself; it only lowers the text
    # threshold when there is no independent tender clause on either side.
    same_bid_without_tender = bool(same_bid and not left_tender and not right_tender)
    return bool((same_tender or same_bid_without_tender) and overlap >= 0.25)

def _merge_evidence_refs(existing: Any, incoming: Any) -> list[Any]:
    merged: list[Any] = []
    seen: set[str] = set()
    for source in (existing, incoming):
        for ref in source or []:
            if ref is None:
                continue
            key = json.dumps(ref, ensure_ascii=False, sort_keys=True, default=str) if isinstance(ref, (dict, list)) else str(ref)
            if key in seen:
                continue
            seen.add(key)
            merged.append(ref)
    return merged

def _clause_anchor_of(item: dict[str, Any]) -> str:
    technical = item.get("technical_detail") or {}
    for key in ("clause_anchor", "req_id", "clause_id", "requirement_id"):
        value = str(item.get(key) or technical.get(key) or "").strip()
        if value:
            return re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", value)).casefold()
    for value in (item.get("tender_quote"), technical.get("tender_quote"),
                  item.get("source_quote"), item.get("title"), item.get("reason")):
        text = str(value or "")
        if not text:
            continue
        match = re.search(r"(?:★|▲|#)\s*[^\s，。；;]{0,30}|REQ-[A-Za-z0-9-]+", text)
        if match:
            return re.sub(r"[\s\W_]+", "", match.group(0)).casefold()
    text = str(item.get("title") or item.get("reason") or "")
    noun = re.search(r"[\u4e00-\u9fffA-Za-z0-9]{2,16}(?:交换机|服务器|存储|防火墙|路由器|平台|系统|质保期|授权|检测报告|承诺函)", text)
    return re.sub(r"[\s\W_]+", "", noun.group(0)).casefold() if noun else ""

def _cross_slice_candidate(item: dict[str, Any]) -> bool:
    if item.get("slice_id") or item.get("source_slice_id"):
        return True
    for ref in item.get("evidence_refs") or []:
        if isinstance(ref, dict) and (ref.get("slice_id") or ref.get("slice_ordinal")):
            return True
    technical = item.get("technical_detail") or {}
    return bool(isinstance(technical, dict) and (technical.get("slice_id") or technical.get("slice_ordinal")))

def _gap_topic_norm(item: dict[str, Any]) -> str:
    raw = f"{item.get('title') or ''} {item.get('reason') or ''}"
    raw = re.sub(r"第\s*\d+\s*页|切片\s*\d+|第[一二三四五六七八九十\d]+[章节]|\bpage\s*\d+\b", " ", raw, flags=re.I)
    raw = re.sub(r"[（(][^）)]{0,20}[）)]", " ", raw)
    raw = re.sub(r"^[\s\d.、:：\-—]+", "", raw)
    return re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", raw)).casefold()[:120]

def _severity_rank(value: Any) -> int:
    return {"critical": 4, "blocker": 4, "high": 3, "medium": 2, "low": 1, "info": 1}.get(
        str(value or "").casefold(), 1)

def _merge_pair(existing: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    left_text = f"{existing.get('title') or ''}{existing.get('reason') or ''}{existing.get('next_step') or ''}"
    right_text = f"{item.get('title') or ''}{item.get('reason') or ''}{item.get('next_step') or ''}"
    winner = {**item} if len(right_text) > len(left_text) else {**existing}
    for key in ("tender_anchors", "bid_anchors", "evidence_refs"):
        combined = _merge_evidence_refs(existing.get(key), item.get(key))
        if combined:
            winner[key] = combined
    technical = {**(existing.get("technical_detail") or {}), **(item.get("technical_detail") or {})}
    if winner.get("technical_detail"):
        technical = {**winner["technical_detail"], **technical}
    if technical:
        winner["technical_detail"] = technical
    left_score = _valid_score(existing.get("estimated_score_loss"))
    right_score = _valid_score(item.get("estimated_score_loss"))
    winner["estimated_score_loss"] = max(
        [score for score in (left_score, right_score) if score is not None], default=None)
    severity = (existing.get("severity")
                if _severity_rank(existing.get("severity")) >= _severity_rank(item.get("severity"))
                else item.get("severity"))
    if severity is not None:
        winner["severity"] = severity
    winner["verification_state"] = (
        "verified" if "verified" in {existing.get("verification_state"), item.get("verification_state")}
        and winner.get("kind") == "verified" else "needs_verification")
    winner["merged_occurrence_count"] = (
        int(existing.get("merged_occurrence_count") or 1) + int(item.get("merged_occurrence_count") or 1))
    ordinals = [value for value in (existing.get("source_ordinal"), item.get("source_ordinal"))
                if isinstance(value, int)]
    if ordinals:
        winner["source_ordinal"] = min(ordinals)
    return winner

def _merge_semantic_candidates(candidates: list[dict[str, Any]],
                               runtime: ReviewRuntime | None = None) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    for candidate in candidates:
        item = dict(candidate)
        if runtime is not None:
            try:
                tender, bid = runtime.candidate_quotes(item)
                if tender and not item.get("tender_quote"):
                    item["tender_quote"] = tender
                if bid and not item.get("bid_quote"):
                    item["bid_quote"] = bid
            except Exception:
                pass
        item_anchor = _clause_anchor_of(item)
        item_topic = _gap_topic_norm(item)
        item_probe = str(item.get("probe_code") or "")
        replaced = False
        for index, existing in enumerate(merged):
            both_semantic = (
                (existing.get("technical_detail") or {}).get("rule") == "SEMANTIC_REVIEW"
                and (item.get("technical_detail") or {}).get("rule") == "SEMANTIC_REVIEW")
            if both_semantic:
                if existing.get("kind") != item.get("kind") or not _semantic_duplicate(existing, item, runtime):
                    continue
            else:
                if not (_cross_slice_candidate(existing) and _cross_slice_candidate(item)):
                    continue
                existing_anchor = _clause_anchor_of(existing)
                existing_topic = _gap_topic_norm(existing)
                existing_probe = str(existing.get("probe_code") or "")
                same_probe = bool(item_probe and existing_probe and item_probe == existing_probe)
                same_anchor = bool(item_anchor and existing_anchor and item_anchor == existing_anchor)
                topic_overlap = _bigram_jaccard(item_topic, existing_topic) if item_topic and existing_topic else 0.0
                topic_same = bool(item_topic and existing_topic and (
                    item_topic == existing_topic or topic_overlap >= 0.72))
                if not same_probe and not same_anchor:
                    continue
                if same_anchor and not (topic_same or same_probe):
                    continue
                if not same_anchor and not topic_same and not same_probe:
                    continue
                if (not both_semantic and existing.get("kind") != item.get("kind")
                        and item_probe and existing_probe and not same_probe and not same_anchor):
                    continue
            merged[index] = _merge_pair(existing, item)
            replaced = True
            break
        if not replaced:
            merged.append(item)
    return merged

def _consolidate_unverified_images(findings: list[dict[str, Any]],
                                   state: Mapping[str, Any]) -> list[dict[str, Any]]:
    """When vision is disabled, collapse per-image score risks into one pending visual review item."""
    plan: Mapping[str, Any] = {}
    raw_plan = state.get("visual_plan")
    if isinstance(raw_plan, Mapping):
        plan = raw_plan
    reason_code = str(plan.get("reason_code") or "")
    authorized = bool(plan.get("authorized"))
    unverified = int(state.get("unverified_embedded_images") or 0)
    records = [item for item in (state.get("embedded_images") or []) if isinstance(item, dict)]
    if unverified <= 0 and records:
        verified = {str(item.get("image_sha256") or "") for item in state.get("embedded_image_extracts") or []
                    if isinstance(item, dict)}
        unverified = sum(1 for item in records if str(item.get("image_sha256") or "") not in verified)
    vision_disabled = (not authorized and unverified > 0) or (
        unverified > 0 and reason_code in {
            "VISION_DISABLED", "VISION_NOT_CONFIGURED", "VISION_CONSENT_REQUIRED", "VISION_TARGET_CHANGED"})
    if not vision_disabled:
        return findings
    kept: list[dict[str, Any]] = []
    visual_keywords = re.compile(r"视觉|内嵌图片|图内|图片|图像|图件|含图|待视觉|PENDING_VISUAL|image|visual", re.I)
    for finding in findings or []:
        if not isinstance(finding, dict):
            kept.append(finding)
            continue
        if str(finding.get("report_group") or "") == "pending_visual_review":
            continue
        if str(finding.get("kind") or "") == "visual_unverified_summary":
            continue
        joined = " ".join(str(finding.get(key) or "") for key in ("title", "reason", "next_step"))
        if str(finding.get("kind") or "") == "score_risk" and (
                visual_keywords.search(joined)
                or str((finding.get("technical_detail") or {}).get("probe") or "") == "PENDING_VISUAL_VERIFICATION"
                or str(finding.get("probe_code") or "") == "PENDING_VISUAL_VERIFICATION"):
            continue
        kept.append(finding)
    sensitive = int(state.get("sensitive_images_detected") or 0) > 0 or any(
        item.get("is_sensitive_zone") or item.get("zone_tags") for item in records)
    refs: list[dict[str, Any]] = []
    for item in records:
        refs.append({
            "image_sha256": str(item.get("image_sha256") or ""),
            "page_no": item.get("page_hint") or item.get("page_no") or item.get("page"),
            "chapter_path": str(item.get("section_path") or item.get("chapter_path") or ""),
            "source_doc_id": str(item.get("source_doc_id") or ""),
            "excerpt": str(item.get("nearby_heading") or item.get("nearby_caption") or "")[:200],
        })
    summary = {
        "finding_id": _candidate_id("VISUAL_UNVERIFIED_SUMMARY", "pending_visual_review", 0),
        "kind": "visual_unverified_summary",
        "report_group": "pending_visual_review",
        "probe_code": "PENDING_VISUAL_VERIFICATION",
        "severity": "medium" if sensitive else "info",
        "title": f"待视觉/人工核验（{unverified} 张内嵌图片）",
        "reason": ("本轮体检显式关闭视觉识别，"
                   f"{unverified} 张内嵌图片尚未读取图内文字，已统一收口为待视觉/人工核验，不逐条扣分。"),
        "next_step": "请开启视觉模型并完成授权后复检，或人工核对原件中的图片内容与页码锚点。",
        "tender_anchors": [], "bid_anchors": [], "evidence_refs": refs,
        "estimated_score_loss": None, "verification_state": "needs_verification",
        "technical_detail": {
            "reason_code": reason_code or "VISION_NOT_CONFIGURED",
            "detected_image_count": unverified,
            "sensitive_images_detected": sensitive,
            "pending_images": refs,
        },
        "merged_occurrence_count": unverified,
    }
    kept.append(summary)
    return kept

def _candidate_id(rule: str, title: str, index: int) -> str:
    raw = f"{rule}|{title}|{index}".encode()
    return "FND-" + hashlib.sha256(raw).hexdigest()[:20].upper()

def _semantic_candidate_id(category: str, title: str, evidence: str) -> str:
    raw = f"SEMANTIC|{category}|{title}|{evidence}".encode()
    return "FND-" + hashlib.sha256(raw).hexdigest()[:20].upper()

