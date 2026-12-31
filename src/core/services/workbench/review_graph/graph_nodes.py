from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any
from core.grounding.anchor_verifier import check_quote
from .dedup import _candidate_id, _consolidate_unverified_images, _merge_semantic_candidates, _open_star_warning_count, _strip_quotes_from_anchor, _strip_quotes_from_candidate, _valid_score
from .forensic import _probe_findings_dispatch
from .ooxml_extract import _anchor, _target_source
from .runtime import ReviewEpochLost, ReviewRuntime, _trace
from .state import ReviewGraphState, _LOGGER, _pkg_attr
from .vision_review import _star_warning_scope_entries

def _graph_documents_for(runtime: ReviewRuntime | None, state: ReviewGraphState) -> list[dict[str, Any]]:
    if runtime is None:
        return list(state.get("target_files") or [])
    return runtime.load_target_documents(
        list(state.get("target_files") or []),
        baseline_revision=state.get("baseline_revision"),
    )

def _graph_forensic_probes(runtime: ReviewRuntime | None, state: ReviewGraphState) -> dict[str, Any]:
    import time
    started = datetime.now().astimezone()
    before = time.monotonic()
    visual_stats: dict[str, Any] = {}
    probe_state = {**state, "target_files": _graph_documents_for(runtime, state)}
    # Vision runs first so deterministic probes can consume verified image
    # OCR instead of judging an image-only commitment letter as missing.
    embedded = _pkg_attr("_review_embedded_images")(
        runtime, probe_state["target_files"],
        rule_only=bool(state.get("allow_rule_fallback")),
        prompt_override_sha12=str(state.get("prompt_override_sha12") or ""),
        visual_strategy=state.get("visual_strategy"),
    )
    counters = dict(embedded.get("counters") or {})
    extracts = list(embedded.get("extracts") or [])
    visual_plan = dict(embedded.get("plan") or {})
    findings, summary, scope, scan = _probe_findings_dispatch(
        probe_state, runtime, visual_stats, extracts)
    visual_plan["verified_image_sha256"] = [str(item.get("image_sha256") or "")
                                            for item in extracts]
    visual_plan["extracts"] = extracts
    if counters:
        visual_stats["visual_checked"] = (int(visual_stats.get("visual_checked", 0))
                                          + int(counters.get("visual_checked", 0)))
        visual_stats["visual_total"] = (int(visual_stats.get("visual_total", 0))
                                        + int(counters.get("visual_total", 0)))
        visual_stats["invocation_ids"] = [
            *(visual_stats.get("invocation_ids") or []),
            *(counters.get("visual_invocation_ids") or []),
        ]
        if runtime is not None:
            merged_coverage = {
                **counters,
                "visual_checked": int(visual_stats.get("visual_checked", 0)),
                "visual_total": int(visual_stats.get("visual_total", 0)),
            }
            try:
                runtime.persist_visual_coverage(merged_coverage)
            except ReviewEpochLost:
                raise
            except Exception as exc:
                _LOGGER.warning("visual_coverage_merge_failed %s", type(exc).__name__)
    verified_sha = {str(item.get("image_sha256")) for item in extracts}
    pending_sha = {str(sha) for sha in visual_plan.get("pending_image_sha256") or []
                   if sha}
    unverified_by_doc: dict[str, list[dict[str, Any]]] = {}
    for record in embedded.get("records") or []:
        sha = str(record.get("image_sha256") or "")
        if sha in verified_sha or sha not in pending_sha:
            continue
        unverified_by_doc.setdefault(str(record.get("source_doc_id") or ""), []).append(record)
    for source_doc_id, records in unverified_by_doc.items():
        anchors = [f"image{record.get('image_index')}" for record in records if record.get("image_index")]
        sensitive_count = sum(
            1 for record in records
            if record.get("is_sensitive_zone") or record.get("zone_tags"))
        scope.append({
            "scope_key": f"embedded-image:{source_doc_id}",
            "label": (f"投标文件检出 {len(records)} 张内嵌图片尚未完成视觉核验"
                      f"（敏感证明区 {sensitive_count} 张），已暂列待视觉/人工核验"),
            "reason_code": str(visual_plan.get("reason_code") or "PENDING_VISUAL_VERIFICATION"),
            "detected_image_count": len(records),
            "image_anchors": anchors[:20],
            "action": ("请前往设置中心开启视觉模型（ocr.mode=vision_model）并完成标书视觉核验授权，"
                       "或人工核对原件后再判定"),
        })
    if runtime is not None:
        try:
            runtime.persist_graph_state({
                "embedded_images": embedded.get("records") or [],
                "embedded_image_extracts": extracts,
                "visual_plan": {
                    "authorized": bool(visual_plan.get("authorized")),
                    "reason_code": visual_plan.get("reason_code"),
                    "mode": visual_plan.get("mode"),
                },
                "visual_checked": visual_stats.get("visual_checked", 0),
                "visual_total": visual_stats.get("visual_total", 0),
                "visual_cache_hits": int(counters.get("visual_cache_hits", 0)),
                "embedded_images_detected": int(counters.get("embedded_images_detected", 0)),
                "sensitive_images_detected": int(counters.get("sensitive_images_detected", 0)),
                "unverified_embedded_images": int(counters.get("unverified_embedded_images", 0)),
                "visual_invocation_ids": list(counters.get("visual_invocation_ids") or []),
            })
        except ReviewEpochLost:
            raise
        except Exception as exc:
            _LOGGER.warning("visual_state_persist_failed %s", type(exc).__name__)
    candidates = []
    for index, finding in enumerate(findings):
        item = dict(finding)
        item["finding_id"] = _candidate_id(str(item.get("technical_detail", {}).get("rule", "")),
                                           str(item.get("title", "")), index)
        if runtime is not None:
            runtime.remember_candidate_quotes(item)
            item = _strip_quotes_from_candidate(item)
        candidates.append(item)
    return {
        "forensic_summary": summary,
        "candidates": candidates,
        "unverified_scope": scope,
        "scan_verdicts": scan,
        "visual_checked": visual_stats.get("visual_checked", 0),
        "visual_total": visual_stats.get("visual_total", 0),
        "invocation_ids": visual_stats.get("invocation_ids", []),
        "embedded_images": embedded.get("records") or [],
        "embedded_image_extracts": extracts,
        "visual_plan": visual_plan,
        "visual_cache_hits": int(counters.get("visual_cache_hits", 0)),
        "embedded_images_detected": int(counters.get("embedded_images_detected", 0)),
        "sensitive_images_detected": int(counters.get("sensitive_images_detected", 0)),
        "unverified_embedded_images": int(counters.get("unverified_embedded_images", 0)),
        "visual_invocation_ids": list(counters.get("visual_invocation_ids") or []),
        "graph_trace": _trace(state, runtime, "forensic_probes", "completed", started,
                              int((time.monotonic() - before) * 1000)),
    }

def _graph_anchor_verify(runtime: ReviewRuntime | None, state: ReviewGraphState) -> dict[str, Any]:
    import time
    started = datetime.now().astimezone()
    before = time.monotonic()
    unresolved: list[str] = []
    candidates = []
    target_files = state.get("target_files") or []
    tender_targets = [item for item in target_files if item.get("role") == "tender"]
    bid_targets = [item for item in target_files if item.get("role") != "tender"]
    tender_ids = [sid for item in tender_targets if (_target_source(item)[0] and (sid := _target_source(item)[0]))]
    if not tender_ids and runtime is not None:
        tender_ids = runtime.baseline_source_ids()
    bid_ids = [sid for item in bid_targets if (sid := _target_source(item)[0])]
    preview_by_doc: dict[str, str] = {}
    for item in target_files:
        source_doc_id, preview_id, _name = _target_source(item)
        if source_doc_id and preview_id:
            preview_by_doc[source_doc_id] = preview_id
    rule_anchor_codes = {"NEGATIVE_COMMITMENT_BREACH", "CROSS_DOC_NUMERIC_CONFLICT",
                         "PURE_SERVICE_TEMPLATE_RESIDUE"}
    rule_candidates = [
        item for item in state.get("candidates") or []
        if isinstance(item, dict)
        and str((item.get("technical_detail") or {}).get("rule") or "") in rule_anchor_codes
    ]
    needs_rule_quotes = any(
        not ((runtime.quote_cache.get(str(item.get("finding_id") or "")) or {}).get("tender_quote")
             or (runtime.quote_cache.get(str(item.get("finding_id") or "")) or {}).get("bid_quote"))
        for item in rule_candidates
    ) if runtime is not None else False
    if runtime is not None and needs_rule_quotes:
        # The checkpoint intentionally contains no raw excerpts.  On a
        # resumed run, re-derive deterministic rule excerpts from the
        # scoped source documents instead of treating absent quotes as
        # verified evidence.
        try:
            documents = runtime.load_target_documents(
                target_files, baseline_revision=state.get("baseline_revision"))
            regenerated, _summary, _scope, _scan = _pkg_attr("_forensic_probe_findings")(
                {**state, "target_files": documents},
                visual_extracts=state.get("embedded_image_extracts") or [],
            )
            for index, finding in enumerate(regenerated):
                finding["finding_id"] = _candidate_id(
                    str((finding.get("technical_detail") or {}).get("rule") or ""),
                    str(finding.get("title") or ""), index)
                runtime.remember_candidate_quotes(finding)
        except Exception:
            pass

    def locate(quote: str, doc_ids: list[str]) -> dict[str, Any] | None:
        if runtime is None or not quote or not doc_ids:
            return None
        for doc_id in doc_ids:
            units = runtime.units(doc_id)
            best_page = None
            best = None
            for page, text in units:
                check = check_quote(quote, text)
                if best is None or check.coverage > best.coverage:
                    best, best_page = check, page
            if best is not None and best.passed:
                preview_id = runtime.preview(doc_id) or preview_by_doc.get(doc_id)
                page_match = re.search(r"(\d+)", str(best_page or ""))
                page_no = int(page_match.group(1)) if page_match else (1 if preview_id else None)
                anchor = _anchor(preview_id, page_no, quote, "l1_text")
                if anchor is not None:
                    try:
                        from core.grounding.pdf_bbox import locate_in_layout
                        words = runtime.preview_layout(preview_id) if preview_id else []
                        hits = locate_in_layout(words, quote, page_hint=page_no)
                        if not hits:
                            hits = locate_in_layout(words, quote, page_hint=None)
                            if hits:
                                page_no = int(hits[0].get("page", 0) or 0) or page_no
                                anchor["page"] = page_no
                        anchor["rects"] = [
                            {key: hit.get(key) for key in ("page", "x1", "y1", "x2", "y2", "width", "height")}
                            for hit in hits[:8]
                            if int(hit.get("page", 0)) == page_no
                            and float(hit.get("x2", 0)) > float(hit.get("x1", 0))
                            and float(hit.get("y2", 0)) > float(hit.get("y1", 0))
                        ]
                    except Exception:
                        anchor["rects"] = []
                    return anchor
        return None

    for candidate in state.get("candidates") or []:
        item = dict(candidate)
        technical = item.get("technical_detail") or {}
        if runtime is not None:
            tender_quote, bid_quote = runtime.candidate_quotes(item)
        else:
            tender_quote = str(item.get("tender_quote") or technical.get("tender_quote")
                                or item.get("source_quote") or "")
            bid_quote = str(item.get("bid_quote") or technical.get("bid_quote")
                            or technical.get("commitment_quote") or "")
        if not bid_quote and item.get("bid_source_doc_id") and item.get("source_quote"):
            bid_quote = str(item.get("source_quote"))
        tender_doc_ids = list(dict.fromkeys(
            ([str(item["tender_source_doc_id"])] if item.get("tender_source_doc_id") else []) + tender_ids))
        bid_doc_ids = list(dict.fromkeys(
            ([str(item["bid_source_doc_id"])] if item.get("bid_source_doc_id") else []) + bid_ids))
        tender_anchor = locate(tender_quote, tender_doc_ids)
        bid_anchor = locate(bid_quote, bid_doc_ids)
        if tender_anchor is not None:
            item["tender_anchors"] = [tender_anchor]
        if bid_anchor is not None:
            item["bid_anchors"] = [bid_anchor]
        existing_refs = item.get("evidence_refs") or []
        if isinstance(existing_refs, list) and existing_refs:
            cached_refs = ((runtime.quote_cache.get(str(item.get("finding_id") or "")) or {})
                           .get("evidence_quotes") or []) if runtime is not None else []
            resolved_refs = []
            for index, ref in enumerate(existing_refs):
                if not isinstance(ref, dict):
                    resolved_refs.append(ref)
                    continue
                candidate_ref = dict(ref)
                cached_ref = cached_refs[index] if index < len(cached_refs) else None
                ref_quote = (str(cached_ref.get("source_quote") or "")
                             if isinstance(cached_ref, dict) else str(ref.get("source_quote") or ""))
                for anchor, side_quote in ((tender_anchor, tender_quote), (bid_anchor, bid_quote)):
                    if (anchor is not None and ref_quote and ref_quote == side_quote
                            and candidate_ref.get("preview_id") == anchor.get("preview_id")
                            and candidate_ref.get("page") in {None, anchor.get("page")}):
                        candidate_ref = {**candidate_ref, **anchor}
                        break
                resolved_refs.append(_strip_quotes_from_anchor(candidate_ref))
            item["evidence_refs"] = resolved_refs
        missing_tender = bool(tender_quote and len(tender_quote.strip()) >= 6
                              and tender_doc_ids and tender_anchor is None)
        missing_bid = bool(bid_quote and len(bid_quote.strip()) >= 6
                           and bid_doc_ids and bid_anchor is None)
        if item.get("kind") == "verified":
            # A verified card is evidence, not an assertion.  Require a
            # real bid anchor and, whenever a tender baseline/input exists,
            # a real tender anchor as well.
            needs_both = bool(tender_ids)
            has_bid = bid_anchor is not None
            has_tender = tender_anchor is not None
            if not has_bid or (needs_both and not has_tender):
                item["kind"] = "consistency_gap"
                item["verification_state"] = "needs_verification"
                unresolved.append(str(item.get("finding_id")))
            else:
                item["verification_state"] = "verified"
        elif missing_tender or missing_bid:
            item["verification_state"] = "needs_verification"
            unresolved.append(str(item.get("finding_id")))
        else:
            has_anchor = bool(item.get("tender_anchors") or item.get("bid_anchors"))
            rule_code = str((item.get("technical_detail") or {}).get("rule") or "")
            if ((tender_quote or bid_quote) and not has_anchor) or (
                    rule_code in rule_anchor_codes and not has_anchor):
                item["verification_state"] = "needs_verification"
                unresolved.append(str(item.get("finding_id")))
            else:
                item.setdefault("verification_state", "verified")
        if runtime is not None and (item.get("tender_anchors") or item.get("bid_anchors")):
            finding_id = str(item.get("finding_id") or "")
            cached = runtime.quote_cache.setdefault(finding_id, {})
            if item.get("tender_anchors"):
                cached["tender_quote"] = (item["tender_anchors"][0] or {}).get("source_quote")
            if item.get("bid_anchors"):
                cached["bid_quote"] = (item["bid_anchors"][0] or {}).get("source_quote")
        item["tender_anchors"] = [_strip_quotes_from_anchor(anchor)
                                  for anchor in item.get("tender_anchors") or []]
        item["bid_anchors"] = [_strip_quotes_from_anchor(anchor)
                               for anchor in item.get("bid_anchors") or []]
        if not item.get("evidence_refs"):
            item["evidence_refs"] = [*item["tender_anchors"], *item["bid_anchors"]]
        candidates.append(item)
    retry_count = int(state.get("retry_count", 0))
    if unresolved and retry_count == 0:
        retry_count = 1
    return {
        "candidates": candidates,
        "unresolved_ids": unresolved,
        "retry_count": retry_count,
        "graph_trace": _trace(state, runtime, "anchor_verify", "completed", started,
                              int((time.monotonic() - before) * 1000)),
    }

def _graph_synthesize_report(runtime: ReviewRuntime | None, state: ReviewGraphState) -> dict[str, Any]:
    import time
    started = datetime.now().astimezone()
    before = time.monotonic()
    findings = []
    merged_candidates = _merge_semantic_candidates(list(state.get("candidates") or []), runtime)
    for item in merged_candidates:
        kind = item.get("kind", "consistency_gap")
        needs_tender = bool(state.get("target_files") and any(
            target.get("role") == "tender" for target in state.get("target_files") or []
        )) or state.get("baseline_revision") is not None
        if kind == "verified" and (
                not item.get("bid_anchors") or (needs_tender and not item.get("tender_anchors"))):
            kind = "consistency_gap"
        finding = {
            "finding_id": item.get("finding_id") or _candidate_id("SEMANTIC_REVIEW", str(item.get("title", "")), len(findings)),
            "kind": kind,
            "title": item.get("title", "体检查出待核对项"),
            "reason": item.get("reason", ""),
            "next_step": item.get("next_step", "核对原件并整改。"),
            "tender_anchors": item.get("tender_anchors") or [],
            "bid_anchors": item.get("bid_anchors") or [],
            "severity": item.get("severity"),
            "estimated_score_loss": _valid_score(item.get("estimated_score_loss")),
            "verification_state": ("verified" if kind == "verified" and item.get("verification_state") == "verified"
                                    else item.get("verification_state", "needs_verification")),
            "bid_source_doc_id": item.get("bid_source_doc_id"),
            "bid_quote": item.get("bid_quote"),
            "tender_source_doc_id": item.get("tender_source_doc_id"),
            "tender_quote": item.get("tender_quote"),
            "technical_detail": item.get("technical_detail") or {},
            "report_group": item.get("report_group"),
            "probe_code": item.get("probe_code"),
            "evidence_refs": item.get("evidence_refs") or [],
            "merged_occurrence_count": item.get("merged_occurrence_count"),
            "source_ordinal": item.get("source_ordinal"),
        }
        findings.append(finding)
    findings = _consolidate_unverified_images(findings, dict(state))
    score_items = [item for item in findings if item["kind"] == "score_risk"]
    score_points = sum(score for item in score_items
                       if (score := _valid_score(item.get("estimated_score_loss"))) is not None)
    cards = [
        {"kind": "disqualify", "count": sum(1 for item in findings if item["kind"] == "disqualify"),
         "total": None, "estimated_points": None},
        {"kind": "score_risk", "count": len(score_items),
         "total": None, "estimated_points": score_points or None},
        {"kind": "consistency_gap", "count": sum(1 for item in findings if item["kind"] == "consistency_gap"),
         "total": None, "estimated_points": None},
        {"kind": "verified", "count": sum(1 for item in findings if item["kind"] == "verified"),
         "total": None, "estimated_points": None},
    ]
    star_scope: list[dict[str, Any]] = []
    star_finding: dict[str, Any] | None = None
    if runtime is not None:
        raw_baseline = state.get("baseline_revision")
        baseline = int(raw_baseline) if isinstance(raw_baseline, int) else None
        star_count, star_query_failed = _open_star_warning_count(runtime, baseline)
    else:
        star_count, star_query_failed = 0, False
    star_scope, star_finding = _star_warning_scope_entries(
        star_count, query_failed=star_query_failed)
    if star_finding is not None:
        findings.insert(0, star_finding)
    resolved_scope: list[dict[str, Any]] = []
    seen_scope: set[str] = set()
    for entry in [*(state.get("unverified_scope") or []), *star_scope]:
        key = str(entry.get("scope_key") or "") if isinstance(entry, dict) else ""
        if key and key in seen_scope:
            continue
        if key:
            seen_scope.add(key)
        resolved_scope.append(entry)
    report = {"findings": findings, "cards": cards,
              "unverified_scope": resolved_scope,
              "scanned_contract_verdicts": state.get("scan_verdicts") or [],
              "forensic_summary": state.get("forensic_summary") or [],
              "graph_trace": _trace(state, runtime, "synthesize_report", "completed", started,
                                    int((time.monotonic() - before) * 1000)),
              "invocation_ids": list(state.get("invocation_ids") or []),
              "visual_checked": int(state.get("visual_checked") or 0),
              "visual_total": int(state.get("visual_total") or 0),
              "embedded_images_detected": int(state.get("embedded_images_detected") or 0),
              "sensitive_images_detected": int(state.get("sensitive_images_detected") or 0),
              "visual_cache_hits": int(state.get("visual_cache_hits") or 0),
              "visual_log_ids": list(state.get("visual_invocation_ids") or []),
              "unverified_embedded_images": int(state.get("unverified_embedded_images") or 0),
              "resumed_from_node": state.get("resumed_from_node"),
              "task_id": state.get("task_id"),
              "bilateral_required": bool(
                  state.get("baseline_revision") is not None
                  or any(target.get("role") == "tender" for target in state.get("target_files") or [])
              ),
              "fallback_mode": state.get("fallback_mode")}
    if runtime is not None:
        report["report_id"] = runtime.report_id
        report["revision"] = runtime.report_revision
        try:
            with runtime.service.repo.transaction(runtime.scope, runtime.actor) as (_p, conn, _r):
                conn.execute(
                    "UPDATE compliance_runs SET unverified_scope_json=?,updated_at=? "
                    "WHERE project_id=? AND lot_id=? AND report_id=? AND revision=?",
                    (json.dumps(resolved_scope, ensure_ascii=False),
                     datetime.now().astimezone().isoformat(timespec="milliseconds"),
                     runtime.scope.project_id, runtime.scope.lot_id,
                     runtime.report_id, runtime.report_revision),
                )
        except Exception as exc:
            _LOGGER.warning("review_scope_persist_failed %s", type(exc).__name__)
    return {"report": report, "graph_trace": report["graph_trace"]}

def _graph_after_semantic(state: ReviewGraphState) -> str:
    return "synthesize_report" if state.get("error_code") else "anchor_verify"

def _graph_after_anchor(state: ReviewGraphState) -> str:
    if state.get("unresolved_ids") and int(state.get("retry_count", 0)) == 1 and not state.get("_retried"):
        return "semantic_review"
    return "synthesize_report"

