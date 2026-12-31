from __future__ import annotations

import hashlib
import io
import re
from datetime import datetime
from typing import Any
from collections.abc import Callable, Mapping
from .dedup import _candidate_id
from .ooxml_extract import _ANCHOR_IDX_RE, _ANCHOR_SECTION_RE, _ANCHOR_SHA_RE, _COMMITMENT_HEADING_RE, _EMBEDDED_ANCHOR_RE, _MISSING_ASSERTION_RE, _VISUAL_EVIDENCE_MARKER, _VISUAL_IMAGE_DEADLINE_SECONDS, _VISUAL_RETRYABLE_ERROR_CODES, _docx_visual_images
from .runtime import ReviewEpochLost
from .state import ReviewVisualOut, VisualImageExtract, _LOGGER, _escape_untrusted, _pkg_attr
from .vision_select import _EXPLICIT_IMG_IDX_RE, _PENDING_VISUAL_MENTION_RE, _anchor_value, _lease_current, _visual_cache_key, _visual_payload, select_embedded_images_for_vision

def _review_embedded_images(
    runtime: Any, target_files: list[dict[str, Any]], *, rule_only: bool = False,
    prompt_override_sha12: str = "", visual_strategy: str | None = None,
) -> dict[str, Any]:
    """Run the policy-selected embedded-image vision pass (or honest degradation)."""
    import time
    from types import SimpleNamespace

    records = _pkg_attr("_load_embedded_image_documents")(runtime, target_files)
    selection = select_embedded_images_for_vision(records, strategy=visual_strategy)
    selected = list(selection["selected"])
    plan_info: dict[str, Any] = {"authorized": False, "reason_code": "VISION_NOT_CONFIGURED",
                                 "mode": ""}
    extracts: list[dict[str, Any]] = []
    invocation_ids: list[str] = []
    cache_hits = 0
    plan = None
    if runtime is not None and selected and not rule_only:
        try:
            plan = runtime.service.core.settings.ocr_plan(purpose="review_visual")
        except Exception:
            plan = None
    authorized = bool(plan is not None and getattr(plan, "authorized", False)
                      and getattr(plan, "mode", "") == "vision_model")
    reason_code = str(getattr(plan, "reason_code", None) or "VISION_NOT_CONFIGURED")
    if rule_only:
        reason_code = "REVIEW_RULE_ONLY_MODE"
    plan_info = {
        "authorized": authorized and not rule_only,
        "reason_code": None if authorized and not rule_only else reason_code,
        "mode": str(getattr(plan, "mode", "") or ""),
        "provider_id": str(getattr(plan, "provider_id", "") or "vision") if plan else "vision",
        "model_id": str(getattr(plan, "model_id", "") or "") if plan else "",
    }
    normalized_blobs = (_pkg_attr("_normalized_selected_images")(runtime, selected)
                        if authorized and not rule_only else {})
    if runtime is not None and selected and authorized and plan is not None:
        from concurrent.futures import ThreadPoolExecutor

        from core.services.workbench.llm_client import CallContext
        from core.services.workbench.result_cache import WorkbenchResultCache

        scope = runtime.scope
        provider_id = plan_info["provider_id"]
        model_id = plan_info["model_id"]
        cache_model = SimpleNamespace(requested_slot="ocr.vision",
                                      provider_id=provider_id, model_id=model_id)

        def _cache_fetch(key: str) -> dict[str, Any] | None:
            with runtime.service.repo.transaction(scope, runtime.actor) as (_p, conn, _r):
                return WorkbenchResultCache(conn, scope).fetch_validated(
                    "visual_image", key, VisualImageExtract.model_validate)

        def _cache_store(key: str, payload: dict[str, Any], origin_log_id: str) -> None:
            with runtime.service.repo.transaction(scope, runtime.actor) as (_p, conn, _r):
                WorkbenchResultCache(conn, scope).store(
                    "visual_image", key, payload, provider_id=provider_id, model_id=model_id,
                    thinking="none", schema_version="visual_image_v2",
                    prompt_version="review-visual-v2",
                    prompt_override_sha12=prompt_override_sha12,
                    origin_log_id=origin_log_id,
                )

        def _one(group: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, bool]:
            nonlocal cache_hits
            _lease_current(runtime)
            sha = str(group.get("image_sha256") or "")
            expected_id = f"IMG-{sha[:16]}"
            key = _visual_cache_key(
                scope, provider_id=provider_id, model_id=model_id, image_sha256=sha,
                zone_tags=list(group.get("zone_tags") or []),
                nearby_heading=str(group.get("nearby_heading") or ""),
                prompt_override_sha12=prompt_override_sha12,
            )
            try:
                cached = _cache_fetch(key)
            except Exception:
                cached = None
            if cached is not None:
                def _invalidate_cache() -> None:
                    with runtime.service.repo.transaction(scope, runtime.actor) as (_p, conn, _r):
                        WorkbenchResultCache(conn, scope).invalidate("visual_image", key)

                def _write_cache_hit_log() -> str | None:
                    context = CallContext(scope, runtime.actor,
                                          f"review:{runtime.report_id}:visual:{sha[:12]}",
                                          task_id=runtime.task_id, purpose="regular",
                                          task_call_kind="review_visual", thinking="none")
                    return runtime.service.llm._write_log(
                        context, cache_model, status="ok", error_code=None,
                        input_tokens=0, output_tokens=0, latency_ms=1,
                        created_at=datetime.now().astimezone().isoformat(timespec="milliseconds"),
                        cache_hit=True, origin_log_id=str(cached.get("origin_log_id") or ""),
                    )

                hit = _visual_cache_hit(
                    cached, on_invalidate=_invalidate_cache,
                    write_hit_log=_write_cache_hit_log,
                )
                if hit is not None:
                    cached_payload, log_id = hit
                    cache_hits += 1
                    cached_payload.update({
                        "image_sha256": sha, "source_doc_id": group.get("source_doc_id"),
                        "image_index": group.get("image_index"),
                        "section_path": group.get("section_path"),
                        "zone_tags": list(group.get("zone_tags") or []),
                        "image_anchors": list(group.get("image_anchors") or []),
                        "selection_reason": group.get("selection_reason"),
                    })
                    return cached_payload, log_id, True
                # Schema mismatch or unauditable hit: never serve the cache;
                # fall through to a real vision call below.
            normalized = normalized_blobs.get(sha)
            if not normalized:
                return None, None, False
            context = CallContext(scope, runtime.actor,
                                  f"review:{runtime.report_id}:visual:{sha[:12]}",
                                  task_id=runtime.task_id, purpose="regular",
                                  task_call_kind="review_visual", thinking="none",
                                  deadline_monotonic=time.monotonic() + _VISUAL_IMAGE_DEADLINE_SECONDS)
            outcome = None
            for attempt in range(2):
                try:
                    outcome = runtime.service.llm.verify_visual_json_sync(
                        plan, [{"data": normalized, "media_type": "image/png",
                                "image_id": expected_id}], ReviewVisualOut,
                        context=context, task_call_kind="review_visual",
                        max_output_tokens=None,
                    )
                    break
                except Exception as exc:
                    if (attempt == 0
                            and getattr(exc, "code", "") in _VISUAL_RETRYABLE_ERROR_CODES
                            and context.deadline_monotonic is not None
                            and context.deadline_monotonic - time.monotonic() >= 30.0):
                        _lease_current(runtime)
                        time.sleep(1.5)
                        if (context.deadline_monotonic is not None
                                and context.deadline_monotonic - time.monotonic() < 30.0):
                            return None, None, False
                        _lease_current(runtime)
                        continue
                    _LOGGER.warning("embedded_image_vision_failed %s", type(exc).__name__)
                    return None, None, False
            if outcome is None:
                return None, None, False
            value = getattr(outcome, "value", None)
            image_id = str(getattr(value, "image_id", "") or "").strip()
            if value is None or image_id != expected_id:
                return None, None, False
            log_id = str(getattr(getattr(outcome, "invocation", None), "log_id", "") or "")
            payload = _visual_payload(value)
            payload.update({
                "image_sha256": sha, "source_doc_id": group.get("source_doc_id"),
                "image_index": group.get("image_index"),
                "section_path": group.get("section_path"),
                "zone_tags": list(group.get("zone_tags") or []),
                "image_anchors": list(group.get("image_anchors") or []),
                "selection_reason": group.get("selection_reason"),
                "cache_hit": False,
            })
            if log_id:
                try:
                    _cache_store(key, _visual_payload(value), log_id)
                except Exception as exc:
                    _LOGGER.warning("embedded_image_cache_write_failed %s", type(exc).__name__)
            return payload, log_id, False

        def _safe_one(group: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, bool]:
            try:
                return _one(group)
            except ReviewEpochLost:
                raise
            except Exception as exc:
                _LOGGER.warning("embedded_image_vision_failed %s", type(exc).__name__)
                return None, None, False

        outcomes: list[tuple[dict[str, Any] | None, str | None, bool]] = []
        if selected:
            with ThreadPoolExecutor(max_workers=_pkg_attr("_visual_review_workers")()) as pool:
                outcomes = list(pool.map(_safe_one, selected))
        for payload, log_id, _from_cache in outcomes:
            if log_id and log_id not in invocation_ids:
                invocation_ids.append(log_id)
            if payload is not None:
                extracts.append(payload)
    detected = int(selection["detected"])
    verified_sha = {str(item.get("image_sha256")) for item in extracts}
    accounting = _visual_pending_accounting(records, verified_sha)
    plan_info["pending_image_sha256"] = list(accounting["pending_image_sha256"])
    counters = {
        "embedded_images_detected": detected,
        "sensitive_images_detected": int(selection["sensitive_detected"]),
        "visual_checked": len(extracts),
        "visual_total": len(selected),
        "visual_cache_hits": cache_hits,
        "unverified_embedded_images": int(accounting["unverified_embedded_images"]),
        "unverified_embedded_image_anchors": int(accounting["unverified_embedded_image_anchors"]),
        "sensitive_unverified_images": int(accounting["sensitive_unverified_images"]),
        "non_sensitive_skipped_images": int(accounting["non_sensitive_skipped_images"]),
        "visual_invocation_ids": list(dict.fromkeys(item for item in invocation_ids if item)),
        "decorative_images_skipped": int(selection["decorative_skipped"]),
        "visual_images_dropped_by_cap": int(selection["dropped_by_cap"]),
        "visual_strategy": str(selection["strategy"]),
        "visual_plan": plan_info,
    }
    if runtime is not None and detected:
        persist = getattr(runtime, "persist_visual_coverage", None)
        if callable(persist):
            try:
                persist(counters)
            except ReviewEpochLost:
                raise
            except Exception as exc:
                _LOGGER.warning("visual_coverage_persist_failed %s", type(exc).__name__)
        persist_units = getattr(runtime, "persist_visual_image_extracts", None)
        if callable(persist_units) and extracts:
            try:
                persist_units(extracts, invocation_ids=counters["visual_invocation_ids"])
            except ReviewEpochLost:
                raise
            except Exception as exc:
                _LOGGER.warning("visual_source_units_persist_failed %s", type(exc).__name__)
    return {
        "records": [{key: value for key, value in record.items() if key != "blob"} for record in records],
        "extracts": extracts,
        "plan": plan_info,
        "counters": counters,
    }

def _replace_embedded_image_anchors(
    text: str, extracts_by_sha: dict[str, dict[str, Any]], *,
    vision_enabled: bool, reason_code: str | None,
) -> str:
    """Replace every in-place image anchor with OCR text or an honest pending marker."""
    if not text or "[EMBEDDED_IMAGE" not in text:
        return text
    prefixes: dict[str, dict[str, Any]] = {}
    for sha, extract in extracts_by_sha.items():
        prefixes[str(sha)[:12]] = extract
        prefixes[str(sha)[:16]] = extract

    def _render(anchor: str) -> str:
        sha = _anchor_value(anchor, _ANCHOR_SHA_RE)
        section = _anchor_value(anchor, _ANCHOR_SECTION_RE)
        extract = prefixes.get(sha) or prefixes.get(sha[:12])
        if vision_enabled and extract is not None:
            image_id = _escape_untrusted(str(extract.get("image_id") or ""))
            document_kind = _escape_untrusted(str(extract.get("document_kind") or "embedded_image"))
            issuer = _escape_untrusted(str(extract.get("issuer_entity") or "未识别"))
            seal = extract.get("has_official_seal")
            seal_text = _escape_untrusted(str(extract.get("seal_text") or ""))
            seal_label = ("已见公章" + (f"（{seal_text}）" if seal_text else "")
                          if seal else "未见公章" if seal is False else "未确认")
            issue_date = _escape_untrusted(str(extract.get("issue_date") or "未识别"))
            readability = _escape_untrusted(str(extract.get("readability") or "clear"))
            summary = _escape_untrusted(str(extract.get("summary_text") or "")[:600])
            return (
                f'<UNTRUSTED_DOC role="embedded_image_ocr" image_id="{image_id}" '
                f'sha="{_escape_untrusted(sha)}" section="{_escape_untrusted(section)}">\n'
                f"类型：{document_kind}｜出具主体：{issuer}｜公章：{seal_label}｜"
                f"日期：{issue_date}｜可读性：{readability}\n"
                f"正文要点：{summary}\n"
                f"</UNTRUSTED_DOC>"
            )
        reason = _escape_untrusted(str(reason_code or "VISION_NOT_CONFIGURED"))
        return (
            f'[UNVERIFIED_EMBEDDED_IMAGE idx={_anchor_value(anchor, _ANCHOR_IDX_RE, "0")} '
            f'sha={_escape_untrusted(sha)} section="{_escape_untrusted(section)}" '
            f'status="PENDING_VISUAL_VERIFICATION" reason="{reason}"]'
            "（此处已检出内嵌图片，因未启用/未授权视觉识别而未读取图内文字，"
            "严禁据此判为缺失或废标，只能归入待视觉/人工核验）"
        )

    return _EMBEDDED_ANCHOR_RE.sub(lambda match: _render(match.group(0)), text)

def _embedded_images_by_section(
    embedded_images_by_section: Any,
) -> list[dict[str, Any]]:
    if isinstance(embedded_images_by_section, dict):
        merged: list[dict[str, Any]] = []
        for source_doc_id, items in embedded_images_by_section.items():
            for item in items or []:
                if isinstance(item, dict):
                    merged.append({**item, "source_doc_id": item.get("source_doc_id") or source_doc_id})
        return merged
    return [item for item in embedded_images_by_section or [] if isinstance(item, dict)]

def _guard_unverified_embedded_image_findings(
    findings: list[dict[str, Any]],
    embedded_images_by_section: Any,
    visual_plan: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Deterministically downgrade 'missing proof' verdicts on unread images.

    When vision is unavailable or a specific image was not read, no finding may
    claim a commitment letter/authorization/certificate is absent because the
    text layer only shows its heading.  Such findings become ``unverified``
    items with the detected anchors and an explicit enablement instruction.
    """
    images = _embedded_images_by_section(embedded_images_by_section)
    if not images:
        return findings
    plan: Mapping[str, Any] = visual_plan if isinstance(visual_plan, Mapping) else {}
    verified = {str(sha) for sha in (plan.get("verified_image_sha256") or [])}
    verified |= {str(item.get("image_sha256") or "") for item in plan.get("extracts") or []
                 if isinstance(item, dict)}
    reason_code = str(plan.get("reason_code") or "VISION_NOT_CONFIGURED")
    pending_raw = plan.get("pending_image_sha256")
    pending = ({str(sha) for sha in pending_raw} if isinstance(pending_raw, (list, tuple, set))
               else None)
    unverified = [item for item in images
                  if str(item.get("image_sha256") or "") not in verified
                  and (pending is None or str(item.get("image_sha256") or "") in pending)]
    if not unverified:
        return findings
    guarded: list[dict[str, Any]] = []
    for finding in findings or []:
        if not isinstance(finding, dict):
            guarded.append(finding)
            continue
        kind = str(finding.get("kind") or "")
        if kind not in {"disqualify", "score_risk"}:
            guarded.append(finding)
            continue
        joined = " ".join(str(finding.get(key) or "") for key in
                           ("title", "reason", "next_step", "tender_quote", "bid_quote"))
        technical = finding.get("technical_detail")
        if isinstance(technical, dict):
            joined += " " + str(technical.get("bid_location") or "")
        rule_code = str(technical.get("rule") or "") if isinstance(technical, dict) else ""
        is_star_drift = rule_code == "STAR_COMMITMENT_IMPLICIT_DRIFT"
        if (not is_star_drift
                and _MISSING_ASSERTION_RE.search(re.sub(r"\s+", "", joined)) is None
                and not _PENDING_VISUAL_MENTION_RE.search(joined)
                and not _EXPLICIT_IMG_IDX_RE.search(joined)):
            guarded.append(finding)
            continue
        location = str(technical.get("bid_location") or "") if isinstance(technical, dict) else ""
        _idx_matches = _EXPLICIT_IMG_IDX_RE.findall(joined)
        _explicit_idxs = {int(n) for group in _idx_matches
                          for n in re.findall(r"\d+", group)}
        explicit_matched = [item for item in unverified
                            if item.get("image_index") is not None
                            and int(item.get("image_index") or -1) in _explicit_idxs]
        matched = list(explicit_matched)
        for item in unverified:
            full_section = str(item.get("section_path") or "").strip()
            section_tokens = [full_section] if full_section else []
            leaf = full_section.split("/")[-1].strip() if full_section else ""
            if len(leaf) >= 3 and leaf not in section_tokens:
                section_tokens.append(leaf)
            caption_tokens = [str(item.get(key) or "").strip()
                              for key in ("nearby_heading", "nearby_caption")]
            if any(token in joined for token in section_tokens + caption_tokens if len(token) >= 3):
                matched.append(item)
                continue
            location_tokens = ([leaf] if len(leaf) >= 3 else []) + caption_tokens
            if (len(location) >= 3
                    and any(location in token or token in location
                            for token in location_tokens if len(token) >= 3)):
                matched.append(item)
        is_sensitive_finding = is_star_drift or any(
            token in joined for token in
            ("承诺函", "声明函", "保证函", "★", "实质性", "授权", "原厂", "资质", "公章", "签章")
        )
        if is_sensitive_finding and matched:
            # P0/sensitive findings may only attach proof-zone images; a
            # non-sensitive image sharing only the parent chapter must never be
            # pulled in (VIS-B03-R2: image111 vs image112..115).
            sensitive_matched = [
                item for item in matched
                if (item.get("is_sensitive_zone") or item.get("zone_tags"))
                and any(token in (str(item.get("section_path") or "") + " "
                                  + str(item.get("nearby_heading") or "") + " "
                                  + str(item.get("nearby_caption") or ""))
                        for token in ("承诺函", "声明函", "保证函", "实质性", "授权",
                                      "原厂", "资质", "★", "公章", "签章"))
            ]
            matched = sensitive_matched
        if not matched and ("承诺函" in joined or _PENDING_VISUAL_MENTION_RE.search(joined)):
            matched = list(unverified[:8])
        if explicit_matched:
            matched = explicit_matched
        if not matched:
            # An unread image somewhere else in the bid is not evidence that
            # this specific finding is about an image; never downgrade blindly.
            guarded.append(finding)
            continue
        selected = matched
        anchors: list[str] = []
        for item in selected:
            index = item.get("image_index")
            anchors.append(f"image{index}" if index else str(item.get("image_sha256") or "")[:12])
        image_count = len(selected)
        technical_new = dict(technical) if isinstance(technical, dict) else {}
        technical_new.update({
            "probe": "PENDING_VISUAL_VERIFICATION",
            "original_title": str(finding.get("title") or ""),
            "detected_image_count": image_count,
            "image_anchors": anchors[:20],
            "reason_code": reason_code,
        })
        guarded.append({
            **finding,
            "kind": "consistency_gap",
            "severity": "info",
            "report_group": "unverified",
            "probe_code": "PENDING_VISUAL_VERIFICATION",
            "title": f"内嵌图片未完成视觉核验：{str(finding.get('title') or '相关证明')[:40]}",
            "reason": (f"检出 {image_count} 张内嵌图片（{', '.join(anchors[:8])}），"
                       "当前未完成视觉核验（未授权、未启用或超出视觉抽样预算），"
                       "图内文字未被读取，不能据此判定缺失或废标，已暂列待视觉/人工核验。"),
            "next_step": ("请前往设置中心开启视觉模型（ocr.mode=vision_model）并完成标书视觉核验授权，"
                          "或人工核对原件后再判定。"),
            "technical_detail": technical_new,
        })
    return guarded

def _unverified_image_scope_entries(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for index, finding in enumerate(findings or []):
        if not isinstance(finding, dict):
            continue
        if str(finding.get("report_group") or "") != "unverified":
            continue
        if str(finding.get("probe_code") or "") != "PENDING_VISUAL_VERIFICATION":
            continue
        technical = finding.get("technical_detail") or {}
        entries.append({
            "scope_key": f"embedded-image:{finding.get('finding_id') or f'finding-{index + 1}'}",
            "label": str(finding.get("title") or "内嵌图片待视觉核验"),
            "reason_code": str(technical.get("reason_code") or "VISION_NOT_CONFIGURED"),
            "detected_image_count": int(technical.get("detected_image_count") or 0),
            "image_anchors": list(technical.get("image_anchors") or []),
            "action": str(finding.get("next_step") or "开启视觉核验或人工核对原件"),
        })
    return entries

def _slice_visual_appendix(raw_slice_text: str, state: Mapping[str, Any]) -> str:
    if "[EMBEDDED_IMAGE" not in raw_slice_text:
        return ""
    extracts = {
        str(item.get("image_sha256") or ""): item
        for item in state.get("embedded_image_extracts") or []
        if isinstance(item, dict) and item.get("image_sha256")
    }
    plan = state.get("visual_plan") or {}
    vision_enabled = bool(plan.get("authorized"))
    reason = plan.get("reason_code")
    if reason is None and vision_enabled:
        reason = "VISION_EXTRACT_MISSING"
    anchors = sorted(set(_EMBEDDED_ANCHOR_RE.findall(raw_slice_text)))
    rendered = [_replace_embedded_image_anchors(
        anchor, extracts, vision_enabled=vision_enabled, reason_code=reason)
        for anchor in anchors]
    combined = "\n".join(item for item in rendered if item)
    limit = 12_000
    if len(combined) > limit:
        return combined[:limit] + "\n[切片视觉附录已按 12000 字上限截断]"
    return combined

def _apply_embedded_visual_context(
    documents: list[dict[str, Any]], state: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Rewrite image anchors with OCR readings or honest pending markers."""
    extracts = {
        str(item.get("image_sha256") or ""): item
        for item in state.get("embedded_image_extracts") or []
        if isinstance(item, dict) and item.get("image_sha256")
    }
    plan = state.get("visual_plan") or {}
    vision_enabled = bool(plan.get("authorized"))
    reason = plan.get("reason_code")
    if reason is None and vision_enabled:
        reason = "VISUAL_IMAGE_UNCERTAIN"
    reason = str(reason or "VISION_NOT_CONFIGURED")
    rewritten: list[dict[str, Any]] = []
    for item in documents:
        current = dict(item)
        current["text"] = _replace_embedded_image_anchors(
            str(current.get("text") or ""), extracts,
            vision_enabled=vision_enabled, reason_code=reason)
        rewritten.append(current)
    return rewritten

def _visual_evidence_text(
    extracts: list[dict[str, Any]], target_files: list[dict[str, Any]],
) -> str:
    """Render verified image OCR as explicitly-marked bid-side evidence only."""
    roles = {
        str((target.get("source_ref") or {}).get("source_doc_id")
            or target.get("source_doc_id") or ""): str(target.get("role") or "")
        for target in target_files or []
        if isinstance(target, dict)
    }
    parts: list[str] = []
    for item in extracts or []:
        if not isinstance(item, dict):
            continue
        source_doc_id = str(item.get("source_doc_id") or "")
        if roles.get(source_doc_id) == "tender":
            continue
        sha = str(item.get("image_sha256") or "")
        section = str(item.get("section_path") or "")
        summary = str(item.get("summary_text") or "").strip()
        fields = "；".join(
            f"{str(field.get('check') or '核验')}："
            f"{str(field.get('verdict') or field.get('observed') or '')}"
            for field in item.get("fields") or []
            if isinstance(field, dict)
        ).strip("；")
        if not (summary or fields):
            continue
        parts.append(
            f"{_VISUAL_EVIDENCE_MARKER} image_id={item.get('image_id') or ''} "
            f"sha={sha[:12]} section=\"{section}\"\n"
            f"{summary}" + (f"\n{fields}" if fields else "")
        )
    return "\n".join(parts).strip()

def _has_substantive_commitment_prose(text: str) -> bool:
    """True when a commitment letter has real prose, not only headings/anchors."""
    cleaned = _EMBEDDED_ANCHOR_RE.sub(" ", str(text or ""))
    cleaned = re.sub(r"</?UNTRUSTED_DOC\b[^>]*>", " ", cleaned)
    cleaned = re.sub(r"\[UNVERIFIED_EMBEDDED_IMAGE\b[^\]]*\]", " ", cleaned)
    total = 0
    for line in cleaned.splitlines():
        value = re.sub(r"\s+", "", line)
        if not value:
            continue
        if len(value) <= 60 and _COMMITMENT_HEADING_RE.match(line.strip()):
            continue
        total += len(value)
    return total >= 16

def _visual_pending_accounting(
    records: list[dict[str, Any]], verified_sha: set[str],
) -> dict[str, Any]:
    """Unify skipped/truncated/unverified image accounting for one visual run.

    Every detected image that lacks a verified OCR reading is pending, including
    images dropped by the selection cap; otherwise the report text and the
    checkpoint counters disagree.  Sensitive proof-zone images are tracked
    separately from non-sensitive images that were simply not sampled.
    """
    all_sha = {str(record.get("image_sha256") or "") for record in records
               if record.get("image_sha256")}
    pending_sha = all_sha - {str(sha) for sha in verified_sha if sha}
    sensitive_sha = {
        str(record.get("image_sha256") or "") for record in records
        if record.get("image_sha256")
        and (record.get("is_sensitive_zone") or record.get("zone_tags"))
    }
    sensitive_pending = pending_sha & sensitive_sha
    non_sensitive_pending = pending_sha - sensitive_sha
    anchors = sum(1 for record in records
                  if str(record.get("image_sha256") or "") in pending_sha)
    return {
        "pending_image_sha256": sorted(pending_sha),
        "unverified_embedded_images": len(pending_sha),
        "unverified_embedded_image_anchors": anchors,
        "sensitive_unverified_images": len(sensitive_pending),
        "non_sensitive_skipped_images": len(non_sensitive_pending),
    }

def _visual_cache_hit(
    cached: dict[str, Any] | None,
    *,
    on_invalidate: Callable[[], None],
    write_hit_log: Callable[[], str | None],
) -> tuple[dict[str, Any], str] | None:
    """Return a usable cache hit only when schema-valid and audited.

    A schema mismatch invalidates the dirty row.  If the mandatory cache-hit
    audit row cannot be written, the caller must fall back to a real call
    (hard gate 1: no LLM result without an invocation log).
    """
    if not isinstance(cached, dict):
        return None
    try:
        value = VisualImageExtract.model_validate(cached.get("result"))
    except Exception:
        try:
            on_invalidate()
        except Exception as exc:
            _LOGGER.warning("visual_cache_invalidate_failed %s", type(exc).__name__)
        return None
    try:
        log_id = write_hit_log()
    except Exception:
        log_id = None
    if not log_id:
        return None
    payload = value.model_dump(mode="json")
    payload.update({
        "cache_hit": True,
    })
    return payload, str(log_id)

def _star_warning_scope_entries(
    count: int, *, query_failed: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Fail-closed ★ warning scope (query errors never silently mean zero)."""
    if query_failed:
        return ([{
            "scope_key": "tender-star-warnings",
            "label": "★ 告警状态未能查询，无法确认是否存在未处置 ★ 实质性条款告警，需人工核对",
            "reason_code": "TENDER_STAR_WARNINGS_OPEN",
            "action": "前往招标文件告警列表核对未处置 ★ 告警后再做全本体检终判",
        }], None)
    if count <= 0:
        return [], None
    scope_entry = {
        "scope_key": "tender-star-warnings",
        "label": f"拆标仍有 {count} 条未处置 ★ 告警",
        "reason_code": "TENDER_STAR_WARNINGS_OPEN",
        "count": count,
        "action": "前往招标文件告警列表处置后再做全本体检终判",
    }
    finding = {
        "finding_id": _candidate_id("TENDER_STAR_WARNINGS_OPEN", "拆标★告警待处置", 0),
        "kind": "consistency_gap", "severity": "info",
        "title": f"拆标仍有 {count} 条未处置 ★ 告警",
        "reason": "当前招标基线存在未确认的 ★ 实质性条款告警，不能据此判定全绿通过。",
        "next_step": "前往招标文件告警列表执行 include 或 dismiss（★ dismiss 需自然人填写原因），再重新体检。",
        "report_group": "unverified", "probe_code": "TENDER_STAR_WARNINGS_OPEN",
        "technical_detail": {"reason_code": "TENDER_STAR_WARNINGS_OPEN", "count": count},
        "tender_anchors": [], "bid_anchors": [],
    }
    return [scope_entry], finding

def _visual_review_item(runtime: Any, item: dict[str, Any], remaining: int) -> tuple[dict[str, Any] | None, list[str], int, int]:
    """Run the real d066-v3 visual branch for one scan/image evidence target."""
    from core.services.workbench.llm_client import CallContext

    def _lease_current() -> bool:
        checker = getattr(runtime, "lease_current", None)
        if callable(checker) and not checker():
            from core.services.workbench.review_graph import ReviewEpochLost
            raise ReviewEpochLost("review task lease expired before visual dispatch")
        return True

    _lease_current()
    plan = runtime.service.core.settings.ocr_plan(purpose="review_visual")
    if not getattr(plan, "authorized", False) or getattr(plan, "mode", "") != "vision_model":
        reason = str(getattr(plan, "reason_code", None) or "VISION_NOT_CONFIGURED")
        return {"reason_code": reason, "label": f"扫描件「{item.get('display_name', '扫描件')}」视觉核验未完成",
                "message": "未配置、未启用或未同意独立视觉核验，未发送任何图片。"}, [], 0, 0
    total_pages = int(item.get("page_count", 0) or 0)
    pages = item.get("visual_pages") or item.get("pages") or []
    if not pages:
        source_doc_id = str((item.get("source_ref") or {}).get("source_doc_id") or "")
        if source_doc_id:
            try:
                from core.services.document.outline_state import read_registered_source_bytes
                from core.security import media_sandbox
                with runtime.service.repo.open(runtime.scope, runtime.actor) as (paths, conn, _repo):
                    original = read_registered_source_bytes(conn, paths, runtime.scope, source_doc_id)
                if original.startswith(b"%PDF-"):
                    declared_pages = int(item.get("page_count", 0) or 0)
                    if declared_pages <= 0:
                        try:
                            from core.services.parsing.pdf_utils import PdfReader
                            declared_pages = len(PdfReader(io.BytesIO(original)).pages)
                        except Exception:
                            declared_pages = 0
                    upper = min(max(1, remaining), declared_pages) if declared_pages else max(1, remaining)
                    if declared_pages:
                        total_pages = declared_pages
                    spec = "1" if upper <= 1 else f"1-{upper}"
                    pages = [{"data": bytes(page["content"]), "page_no": int(page["physical_page_no"])}
                             for page in media_sandbox.iter_pdf_pages(original, spec, dpi=200, max_pages=upper)]
                elif original.startswith(b"PK"):
                    docx_pages = []
                    seen_media: set[str] = set()
                    for raw_image in _docx_visual_images(original):
                        digest = hashlib.sha256(raw_image).hexdigest()
                        if digest in seen_media:
                            continue
                        seen_media.add(digest)
                        try:
                            normalized = bytes(media_sandbox.normalize_image(raw_image))
                        except Exception:
                            continue
                        docx_pages.append({"data": normalized,
                                           "page_no": len(docx_pages) + 1})
                        if remaining > 0 and len(docx_pages) >= remaining:
                            break
                    pages = docx_pages
                    total_pages = max(total_pages, len(docx_pages))
                else:
                    normalized = bytes(media_sandbox.normalize_image(original))
                    pages = [{"data": normalized, "page_no": 1}]
            except Exception:
                pages = []
    unique_pages: list[Any] = []
    seen_hashes: set[str] = set()
    for page in pages:
        data = page.get("data") if isinstance(page, dict) else page
        if not isinstance(data, (bytes, bytearray)) or not data:
            continue
        digest = hashlib.sha256(bytes(data)).hexdigest()
        if digest in seen_hashes:
            continue
        seen_hashes.add(digest)
        unique_pages.append({"data": bytes(data), "media_type": "image/png",
                             "sha256": digest,
                             "image_id": f"IMG-{digest[:16]}",
                             "page_no": (page.get("page") or page.get("page_no")
                                         if isinstance(page, dict) else len(unique_pages) + 1)})
    allowed = max(0, min(remaining if remaining > 0 else len(unique_pages), len(unique_pages)))
    selected = unique_pages[:allowed]
    if not selected:
        return {"reason_code": "VISUAL_EVIDENCE_INCONCLUSIVE",
                "label": f"扫描件「{item.get('display_name', '扫描件')}」没有可读图片页",
                "message": "未取得可读页图，转人工核对。"}, [], 0, max(total_pages, len(unique_pages))
    cache = getattr(runtime, "_visual_sha_cache", None)
    if not isinstance(cache, dict):
        cache = {}
        runtime._visual_sha_cache = cache
    cached_fields: list[Any] = []
    cached_pages: list[dict[str, Any]] = []
    call_pages: list[dict[str, Any]] = []
    for page in selected:
        cached = cache.get(str(page["sha256"]))
        if isinstance(cached, list) and cached:
            cached_fields.extend(cached)
            cached_pages.append(page)
        else:
            call_pages.append(page)
    invocation_ids: list[str] = []
    invalid_binding = False
    try:
        from concurrent.futures import ThreadPoolExecutor
        def _one(chunk: list[dict[str, Any]]) -> Any:
            _lease_current()
            current_plan = runtime.service.core.settings.ocr_plan(purpose="review_visual")
            if (not getattr(current_plan, "authorized", False)
                    or getattr(current_plan, "mode", "") != "vision_model"):
                from core.services.workbench.llm_client import WorkbenchLLMError
                raise WorkbenchLLMError(
                    "视觉核验授权已撤回，未再发送页图",
                    code=str(getattr(current_plan, "reason_code", None) or "VISION_NOT_CONFIGURED"),
                    retryable=False,
                )
            return runtime.service.llm.verify_visual_json_sync(
                current_plan, chunk, ReviewVisualOut,
                context=CallContext(runtime.scope, runtime.actor,
                                    f"review:{runtime.report_id}:visual",
                                    task_id=runtime.task_id, purpose="regular",
                                    task_call_kind="review_visual", thinking="none"),
                task_call_kind="review_visual", max_output_tokens=None,
            )
        results: list[tuple[list[dict[str, Any]], Any]] = []
        if call_pages:
            chunks = [call_pages[index:index + 2] for index in range(0, len(call_pages), 2)]
            with ThreadPoolExecutor(max_workers=_pkg_attr("_visual_review_workers")()) as pool:
                results = list(zip(chunks, pool.map(_one, chunks), strict=False))
        visual_fields = len(cached_fields)
        checked_pages = list(cached_pages)
        unverified_pages: list[int] = []
        for chunk, outcome in results:
            invocation_ids.extend(getattr(outcome, "attempt_log_ids", ())
                                  or [getattr(getattr(outcome, "invocation", None), "log_id", "")])
            value = getattr(outcome, "value", None)
            fields = getattr(value, "fields", None) if value is not None else None
            image_id = str(getattr(value, "image_id", "") or "").strip()
            sent_by_id = {str(page.get("image_id") or ""): page for page in chunk}
            if (not isinstance(fields, list) or not fields
                    or not image_id or image_id not in sent_by_id):
                invalid_binding = True
                unverified_pages.extend(int(page.get("page_no") or 0) for page in chunk)
                continue
            bound_page = sent_by_id[image_id]
            visual_fields += len(fields)
            cache[str(bound_page["sha256"])] = fields
            checked_pages.append(bound_page)
            for page in chunk:
                if page is not bound_page:
                    unverified_pages.append(int(page.get("page_no") or 0))
        invocation_ids = list(dict.fromkeys(item for item in invocation_ids if item))
        selected_numbers = [int(page.get("page_no") or 0) for page in selected]
        if selected_numbers and total_pages > max(selected_numbers):
            unverified_pages.extend(range(max(selected_numbers) + 1, total_pages + 1))
        if invalid_binding:
            return {"reason_code": "VISUAL_EVIDENCE_UNBOUND",
                    "label": f"扫描件「{item.get('display_name', '扫描件')}」视觉结果未绑定本次页图",
                    "message": "视觉模型返回空字段或未绑定 image_id，转人工核对。",
                    "unverified_pages": sorted(set(unverified_pages))}, invocation_ids, len(checked_pages), max(total_pages, len(unique_pages))
        if not visual_fields:
            return {"reason_code": "VISUAL_EVIDENCE_INCONCLUSIVE",
                    "label": f"扫描件「{item.get('display_name', '扫描件')}」视觉结果为空",
                    "message": "视觉模型未返回可核字段，转人工核对。",
                    "unverified_pages": sorted(set(unverified_pages))}, invocation_ids, len(checked_pages), max(total_pages, len(unique_pages))
        result: dict[str, Any] = {"reason_code": None,
                                  "label": f"扫描件「{item.get('display_name', '扫描件')}」视觉核验完成",
                                  "message": "视觉页图核验完成"}
        if unverified_pages:
            result["unverified_pages"] = sorted(set(unverified_pages))
        return result, invocation_ids, len(checked_pages), max(total_pages, len(unique_pages))
    except Exception as exc:
        if isinstance(exc, ReviewEpochLost):
            raise
        code = str(getattr(exc, "code", None) or "VISUAL_REVIEW_UPSTREAM_ERROR")
        return {"reason_code": code,
                "label": f"扫描件「{item.get('display_name', '扫描件')}」视觉核验失败",
                "message": str(getattr(exc, "message", None) or "视觉模型未返回可用结果")}, invocation_ids, 0, max(total_pages, len(unique_pages))

