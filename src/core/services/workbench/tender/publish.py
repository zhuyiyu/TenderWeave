from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast
from core.errors import InvalidInputError
from core.grounding.anchor_verifier import compact
from core.models import ActorContext, Scope
from core.services.workbench.common import (
    _PARTY_RE,
    _SOFTENERS,
    _delivery_stage,
    _level,
    _naturalize_pipe_text,
    _score,
    LEVELS,
)
from core.services.workbench.repository import json_dump, json_load, new_id
from .chapter_map import _domain_for_requirement, _domain_review_user_message, _hidden_commercial, _page_number
from .cleaning import _detect_separated_tech_spec, _is_noise_table_row, _price_noise_user_message, _price_review_user_message
from .normalize import _detect_bid_conflict, _page_for_quote, _timeline_payload
from .schemas import (
    MATERIAL_KIND_ENUM,
    OWNER_ALLOWED,
    _AIEnvelope,
    _AIRequirement,
    _CLAUSE_CODE_RE,
    _TenderBase,
    _canonical_owner,
    _deterministic_requirement_level,
    _infer_material_kind_fallback,
    _marker_level,
    _original_marker,
    _strip_page_noise,
    _valid_workbench_id,
)


class _TenderPublishMixin(_TenderBase):
    def _prepare_requirements_for_publish(
        self,
        *,
        ai_requirements: Sequence[_AIRequirement],
        parsed: Any,
        analysis_units: Sequence[Any],
        source_doc_id: str,
        is_pdf_doc: bool,
        stage2_preview: dict[str, Any] | None,
        pdf_words: list[Any],
        host_agent_mode: bool = False,
        source_block_lookup: Mapping[int, list[str]] | None = None,
    ) -> tuple[list[dict[str, Any]], float]:
        locator_seconds = 0.0
        prepared_requirements: list[dict[str, Any]] = []
        must_texts = [
            compact(str(getattr(u, "raw_text", "") or ""))
            for u in (analysis_units or [])
            if bool(getattr(u, "must_extract", False)) and str(getattr(u, "raw_text", "") or "").strip()
        ]
        must_uids = {
            str(getattr(u, "unit_id", "") or "")
            for u in (analysis_units or [])
            if bool(getattr(u, "must_extract", False)) and getattr(u, "unit_id", None)
        }
        for count, ai in enumerate(ai_requirements, start=1):
            source_quote_text = (
                str(ai.source_quote or "") if ai.is_word_structured else str(ai.source_quote or "").strip()
            )
            if not source_quote_text.strip():
                continue
            if not host_agent_mode and len(source_quote_text.strip()) < 4:
                continue
            marker_raw = str(getattr(ai, "original_marker", "") or "")
            qc = compact(source_quote_text)
            uids = {str(x) for x in (getattr(ai, "unit_ids", None) or [])}
            must_or_star = (
                str(getattr(ai, "importance_level", "") or "") == "star_disqualify"
                or "★" in marker_raw or "★" in source_quote_text
                or bool(getattr(ai, "must_extract", False))
                or bool(must_uids and uids & must_uids)
                or any(mt and (qc in mt or mt in qc) for mt in must_texts)
            )
            raw_cells = [part.strip() for part in re.split(r"\s*\|\s*|\t+", source_quote_text) if part.strip()]
            price_noise = _is_noise_table_row(source_quote_text, raw_cells, str(ai.section_path or ""))
            if not host_agent_mode and not must_or_star and price_noise:
                continue
            req_id = f"REQ-{count:03d}"
            text_title = _strip_page_noise(ai.title or source_quote_text)[:28]
            ai_level = (
                ai.importance_level
                if ai.importance_level in LEVELS
                else _level(source_quote_text, _score(source_quote_text))
            )
            ai_score = ai.score_weight if ai.score_weight is not None else _score(source_quote_text)
            owner_raw = ai.owner if ai.owner is not None else "bidder"
            ai_owner = _canonical_owner(owner_raw)
            if ai_owner is None:
                raise InvalidInputError(
                    f"第 {count} 条“{text_title or source_quote_text[:20]}”的责任方“{owner_raw}”无法识别，为避免派错负责人本条未发布；请改为投标人、原厂、共同或商务团队后重新提交。",
                    field="owner",
                    details={
                        "index": count, "item": text_title or source_quote_text[:40], "field": "owner", "value": owner_raw, "allowed": list(OWNER_ALLOWED),
                        "user_message": f"第 {count} 条“{text_title or source_quote_text[:20]}”的责任方写法无法识别，本条未发布以避免派错负责人；请改为投标人、原厂、共同或商务团队后重试。",
                    },
                )
            ai_hidden = bool(_hidden_commercial(source_quote_text))
            if ai_hidden and not host_agent_mode:
                ai_owner = "vendor"
            marker_hint = str(getattr(ai, "original_marker", None) or "")
            forced_level = _marker_level(source_quote_text)
            if forced_level:
                ai_level = forced_level
            ai_level = _deterministic_requirement_level(ai_level, source_quote_text, marker_hint)
            stored_marker = _original_marker(source_quote_text)
            if any(sym in marker_hint for sym in ("★", "*", "＊")):
                stored_marker = "★"
            elif stored_marker is None and marker_hint:
                if "▲" in marker_hint:
                    stored_marker = "▲"
                elif "#" in marker_hint or "＃" in marker_hint:
                    stored_marker = "#"
            locate_started = time.monotonic()
            quote_compact = compact(source_quote_text)
            non_synth_segs = [
                seg for seg in (ai.source_segments or ()) if isinstance(seg, dict) and not seg.get("synthetic")
            ]
            item_is_companion = bool(
                ai.is_companion_only
                or (non_synth_segs and all(seg.get("source") == "companion_docx" for seg in non_synth_segs))
            )
            verified_page = ai.verified_source_page if (is_pdf_doc and not item_is_companion) else None
            if verified_page is not None and (
                (ai.source_unit_text and quote_compact not in compact(ai.source_unit_text))
                or not any(
                    _page_number(getattr(unit, "page_or_section", None)) == verified_page
                    and (
                        quote_compact in compact(str(getattr(unit, "raw_text", "") or ""))
                        or quote_compact in compact(_strip_page_noise(str(getattr(unit, "raw_text", "") or "")))
                    )
                    for unit in parsed.units
                )
            ):
                verified_page = None
            has_dispatched_origin = bool(ai.source_unit_id or ai.source_physical_index is not None)
            if item_is_companion:
                page_no = None
                hint = None
                anchor_locator = self._anchor_locator(
                    stage2_preview,
                    [],
                    source_quote_text,
                    None,
                    fallback_quotes=[str(ai.anchor_snippet or ""), text_title],
                    verified_page=None,
                )
            else:
                page_no = (
                    verified_page
                    if (verified_page is not None or (is_pdf_doc and has_dispatched_origin))
                    else _page_for_quote(source_quote_text, list(parsed.units), pdf_words)
                )
                hint = f"第{page_no}页" if page_no else None
                anchor_locator = self._anchor_locator(
                    stage2_preview,
                    pdf_words,
                    source_quote_text,
                    hint,
                    fallback_quotes=[str(ai.anchor_snippet or ""), text_title],
                    verified_page=verified_page,
                )
            physical_page = anchor_locator.get("page") if isinstance(anchor_locator, dict) else None
            if physical_page is None:
                physical_page = page_no
                if isinstance(anchor_locator, dict) and physical_page:
                    anchor_locator["page"] = physical_page
            anchors = []
            if stage2_preview and not item_is_companion and isinstance(physical_page, int) and physical_page >= 1:
                rects = self._scaled_anchor_rects(pdf_words, source_quote_text, physical_page, anchor_locator)
                anchors = [
                    {
                        "preview_id": stage2_preview["preview_id"],
                        "page": physical_page,
                        "method": "l1_text",
                        "rects": rects,
                        "source_quote": source_quote_text,
                        "hint": hint,
                    }
                ]
            locator_seconds += time.monotonic() - locate_started
            clause_label = (ai.section_path or (f"第{physical_page}页" if physical_page else ""))[:64]
            has_sent_provenance = (
                ai.source_chapter_id is not None
                or ai.source_chapter_path is not None
                or ai.requirement_domain is not None
            )
            matched_unit = None
            if not has_sent_provenance:
                matched_unit = next(
                    (
                        unit
                        for unit in analysis_units
                        if source_quote_text
                        and (
                            source_quote_text in str(getattr(unit, "raw_text", ""))
                            or str(getattr(unit, "raw_text", "")) in source_quote_text
                            or (quote_compact and quote_compact in compact(str(getattr(unit, "raw_text", ""))))
                            or (quote_compact and compact(str(getattr(unit, "raw_text", ""))) in quote_compact)
                        )
                    ),
                    None,
                )
                requirement_domain = _domain_for_requirement(ai, matched_unit)
                chapter_id = getattr(matched_unit, "chapter_id", None) if matched_unit is not None else None
                chapter_path = (
                    getattr(matched_unit, "chapter_path", None) if matched_unit is not None else ai.section_path
                )
            else:
                requirement_domain = _domain_for_requirement(ai)
                chapter_id = ai.source_chapter_id
                chapter_path = ai.source_chapter_path or ai.section_path
            product_group = str(ai.product_group)[:120] if ai.product_group else None
            context_unit = matched_unit
            if context_unit is None:
                unit_ordinal = getattr(ai, "source_unit_ordinal", None)
                if unit_ordinal is not None:
                    context_unit = next(
                        (unit for unit in analysis_units if getattr(unit, "ordinal", None) == unit_ordinal), None
                    )
                if context_unit is None:
                    context_unit = next(
                        (
                            unit
                            for unit in analysis_units
                            if source_quote_text
                            and str(getattr(unit, "raw_text", ""))
                            and (
                                source_quote_text in str(getattr(unit, "raw_text", ""))
                                or str(getattr(unit, "raw_text", "")) in source_quote_text
                            )
                        ),
                        None,
                    )
            structured_table_unit = bool(
                getattr(ai, "word_req_cell_mode", False)
                or any(
                    isinstance(span, dict) and str(span.get("role") or "") in {"requirement", "verification_method"}
                    for span in (getattr(ai, "evidence_spans", None) or [])
                )
            )
            if not product_group:
                group_text = f"{text_title} {source_quote_text} {ai.section_path or ''}"
                group_match = re.search(
                    r"([\u4e00-\u9fffA-Za-z0-9·\-]{1,16}(?:交换机|服务器|存储|防火墙|路由器|网关|"
                    r"平台|系统|终端|数据库|中间件|机柜|UPS|电源|模块|设备))",
                    group_text,
                )
                if group_match:
                    product_group = group_match.group(1)[:120]
                elif not structured_table_unit:
                    if text_title.strip():
                        product_group = text_title.strip()[:120]
                    else:
                        product_group = "通用产品"
            vendor_scope = ai.vendor_scope if ai.vendor_scope in {"product", "common_vendor"} else None
            material_kind = str(ai.material_kind or "").strip()
            if material_kind not in MATERIAL_KIND_ENUM or material_kind == "none":
                material_kind = _infer_material_kind_fallback(text_title, source_quote_text, requirement_domain)
            party = _PARTY_RE.search(source_quote_text)
            display_anchor_locator = (
                {
                    **anchor_locator,
                    "anchor_snippet": _naturalize_pipe_text(anchor_locator.get("anchor_snippet")),
                }
                if isinstance(anchor_locator, dict) and anchor_locator.get("anchor_snippet") is not None
                else anchor_locator
            )
            clean_product_group = _naturalize_pipe_text(product_group) if product_group else product_group
            body = {
                "anchors": anchors
                or [
                    {
                        "preview_id": f"PREVIEW-{source_doc_id}",
                        "page": None,
                        "method": "unlocated",
                        "rects": [],
                        "source_quote": _naturalize_pipe_text(source_quote_text),
                        "hint": hint,
                    }
                ],
                "party_role_verbatim": party.group(1) if party else "bidder",
                "softener_terms": [term for term in _SOFTENERS if term in source_quote_text],
                "responsible_party": party.group(1) if party else "投标人",
                "section_path": _naturalize_pipe_text(ai.section_path),
                "owner": ai_owner,
                "delivery_stage": _delivery_stage(ai.delivery_stage),
                "requires_vendor_seal": ai.requires_vendor_seal,
                "hidden_commercial_item": ai_hidden,
                "model_hidden_commercial_item": ai.hidden_commercial_item,
                "anchor_locator": display_anchor_locator,
                "evidence_spans": list(ai.evidence_spans),
            }
            review_warnings: list[dict[str, Any]] = []
            host_trace = next(
                (seg for seg in (getattr(ai, "source_segments", None) or [])
                 if isinstance(seg, dict) and seg.get("host_trace")),
                None,
            )
            if host_agent_mode:
                if price_noise and not must_or_star:
                    review_warnings.append({
                        "code": "PRICE_LIMIT_REVIEW",
                        "severity": "warning",
                        "user_message": _price_noise_user_message(source_quote_text, raw_cells, str(ai.section_path or "")),
                    })
                else:
                    price_msg = _price_review_user_message(source_quote_text)
                    if price_msg:
                        review_warnings.append({"code": "PRICE_LIMIT_REVIEW", "severity": "warning", "user_message": price_msg})
                if (ai_hidden or bool(ai.hidden_commercial_item)) and ai_owner != "vendor":
                    review_warnings.append({
                        "code": "HIDDEN_COMMERCIAL_OWNER_REVIEW",
                        "severity": "warning",
                        "user_message": "该条含有续费、质保期后、备件或原厂等商务字样，但责任人按你提交的内容保留、没有自动改派给原厂；请核对是否应由原厂承担。",
                    })
            else:
                price_msg = _price_review_user_message(source_quote_text)
                if price_msg:
                    review_warnings.append({"code": "PRICE_LIMIT_REVIEW", "severity": "warning", "user_message": price_msg})
            domain_msg = _domain_review_user_message(ai, matched_unit, requirement_domain)
            if domain_msg:
                review_warnings.append({"code": "DOMAIN_SECTION_HINT_CONFLICT", "severity": "warning", "user_message": domain_msg})
            if review_warnings:
                body["review_warnings"] = review_warnings
            prepared_requirements.append(
                {
                    "source_order": count,
                    "req_id": req_id,
                    "ai_level": ai_level,
                    "original_marker": stored_marker,
                    "clause_label": _naturalize_pipe_text(clause_label),
                    "text_title": _naturalize_pipe_text(text_title),
                    "source_quote_text": _naturalize_pipe_text(source_quote_text),
                    "ai_score": ai_score,
                    "has_title": 0 if ai.title else 1,
                    "body": body,
                    "anchor_locator": display_anchor_locator,
                    "chapter_id": chapter_id,
                    "chapter_path": chapter_path,
                    "requirement_domain": requirement_domain,
                    "product_group": clean_product_group,
                    "vendor_scope": vendor_scope,
                    "material_kind": material_kind,
                    "ai_owner": ai_owner,
                    "is_companion": item_is_companion,
                    "domain_needs_review": (
                        0 if (host_trace or {}).get("host_domain_provided") else 1
                    ) if host_agent_mode else (0 if (has_sent_provenance or matched_unit is not None) else 1),
                    "warnings": review_warnings,
                    "source_block_ids": list((source_block_lookup or {}).get(id(ai), [])),
                    "source_unit_ids": list(ai.unit_ids or []),
                }
            )
        return prepared_requirements, locator_seconds

    def _publish_addendum_tx(
        self,
        conn: Any,
        paths: Any,
        scope: Scope,
        actor: ActorContext,
        *,
        source_doc_id: str,
        source_version: int,
        parsed: Any,
        state: Any,
        analysis_units: list[Any],
        addendum_units: list[Any],
        ai_result: Any,
        dispatched_items: Sequence[Any],
        cleaning_stats: dict[str, Any],
        chapter_log_ids: list[str],
        body_log_ids: list[str],
        timeline_log_ids: list[str],
        operation_key: str,
        request: dict[str, Any],
        now: str,
        preview_pdf_artifact_ids: list[str],
        source_work_names: list[str],
        complete_publication: Callable[[dict[str, Any]], None],
        on_inline_rag: Callable[[bool], None] | None = None,
        inline_chunk_target: int,
        inline_overlap: int,
        publication_committed: Callable[[], bool],
        filename: str = "addendum",
        source_key_value: str = "",
        telemetry: Mapping[str, Any] | None = None,
        manage_transaction: bool = True,
    ) -> tuple[dict[str, Any], float]:
        row_publish_started = time.monotonic()
        addendum_id = new_id("ADD")
        eff_units = addendum_units or list(analysis_units)
        if not eff_units:
            from types import SimpleNamespace

            eff_units = [SimpleNamespace(raw_text="扫描件未提取到文字，待人工补充", page_or_section="扫描页")]
        inserted = 0
        for index, unit in enumerate(eff_units, start=1):
            text = unit.raw_text.strip()
            if len(text) < 6:
                continue
            inserted += 1
            existing = conn.execute(
                "SELECT req_id,revision FROM v11_requirements WHERE project_id=? AND lot_id=? "
                "AND source_quote=? AND is_current=1 LIMIT 1",
                (scope.project_id, scope.lot_id, text[:500]),
            ).fetchone()
            conn.execute(
                """INSERT INTO addendum_changes(
                       project_id,lot_id,addendum_id,change_id,source_doc_id,baseline_revision,
                       req_id,old_revision,change_kind,match_state,new_quote,state,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    addendum_id,
                    f"CHG-{index:03d}",
                    source_doc_id,
                    int(state["baseline_revision"]),
                    existing["req_id"] if existing else None,
                    int(existing["revision"]) if existing else None,
                    "modified" if existing else "added",
                    "unique" if existing else "unmatched",
                    text[:500],
                    "candidate",
                    actor.operator,
                    now,
                ),
            )
        if inserted == 0:
            conn.execute(
                """INSERT INTO addendum_changes(
                       project_id,lot_id,addendum_id,change_id,source_doc_id,baseline_revision,
                       req_id,old_revision,change_kind,match_state,new_quote,state,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    addendum_id,
                    "CHG-SCAN",
                    source_doc_id,
                    int(state["baseline_revision"]),
                    None,
                    None,
                    "clarified",
                    "unmatched",
                    "扫描件未提取到可读文字，请人工补充或开启 OCR",
                    "candidate",
                    actor.operator,
                    now,
                ),
            )
            inserted = 1
        if ai_result is not None:
            ai_value = cast(_AIEnvelope, ai_result.value)
            diffs = self._validate_addendum_diffs(ai_value.addendum_diffs, dispatched_items or eff_units)
            source_ref = {"source_doc_id": source_doc_id, "version": source_version, "sha256": parsed.sha256}
            timeline_payload = _timeline_payload(ai_value.timeline, source_ref)
            current_timeline = self._timeline(conn, scope, int(state["baseline_revision"]))
            for field_name in (
                "clarification_deadline",
                "bid_deadline",
                "submission_mode",
                "presentation_required",
                "bid_validity_days",
            ):
                if timeline_payload.get(field_name) is None:
                    timeline_payload[field_name] = current_timeline.get(field_name)
            conflict, conflict_diff = _detect_bid_conflict(
                "\n".join(unit.raw_text for unit in analysis_units),
                current_timeline.get("bid_deadline"),
                source_ref,
            )
            if conflict is not None:
                timeline_payload.setdefault("conflicts", []).append(conflict)
            present = {str(item.get("change_type")) for item in diffs if isinstance(item, dict)}
            if conflict_diff is not None and "conflict" not in present:
                canonical_conflict, _, _ = self._canonicalize_addendum_diff(conflict_diff)
                diffs.append(canonical_conflict)
            clean_diffs: list[Any] = []
            resolved_rows: list[dict[str, Any]] = []
            for offset, diff in enumerate(diffs, start=1):
                if not isinstance(diff, dict) or str(diff.get("diff_type") or "") == "note":
                    clean_diffs.append(diff)
                    continue
                change_type = str(diff.get("change_type") or "clarify")
                original_quote = diff.get("original_quote")
                addendum_quote = diff.get("addendum_quote")
                section_path = diff.get("target_section_path")
                detail_id = _valid_workbench_id(diff.get("change_id")) or f"AIC-{offset:03d}"
                affected = diff.get("affected_surfaces") or []
                target_req = _valid_workbench_id(diff.get("target_req_id"))
                if diff.get("target_kind") == "timeline" or change_type == "add":
                    target_req = None
                elif target_req is not None:
                    exists = conn.execute(
                        "SELECT 1 FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=? AND is_current=1",
                        (scope.project_id, scope.lot_id, target_req),
                    ).fetchone()
                    if exists is None:
                        target_req = None
                clean_diff = {
                    key: value for key, value in diff.items() if key not in {"req_id", "matched_requirement_id"}
                }
                clean_diff["change_id"] = detail_id
                if target_req is not None:
                    clean_diff["target_req_id"] = target_req
                else:
                    clean_diff.pop("target_req_id", None)
                change_kind = {
                    "add": "added",
                    "modify": "modified",
                    "revoke": "withdrawn",
                    "clarify": "clarified",
                    "conflict": "clarified",
                }.get(change_type, "clarified")
                allow_retry = diff.get("target_kind") != "timeline" and change_type != "add"
                if allow_retry and not target_req and diff.get("target_clause_no"):
                    code_match = _CLAUSE_CODE_RE.search(str(diff["target_clause_no"]))
                    if code_match:
                        found = conn.execute(
                            "SELECT req_id FROM v11_requirements WHERE project_id=? AND lot_id=? "
                            "AND is_current=1 AND instr(lower(source_quote), lower(?)) > 0 ORDER BY req_id LIMIT 1",
                            (scope.project_id, scope.lot_id, code_match.group(1)),
                        ).fetchone()
                        target_req = found["req_id"] if found else None
                if allow_retry and not target_req and original_quote:
                    quote_sub = str(original_quote)[:60]
                    found = conn.execute(
                        "SELECT req_id FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 "
                        "AND (instr(lower(source_quote), lower(?)) > 0 OR instr(lower(title), lower(?)) > 0) ORDER BY req_id LIMIT 1",
                        (scope.project_id, scope.lot_id, quote_sub, quote_sub),
                    ).fetchone()
                    target_req = found["req_id"] if found else None
                if allow_retry and not target_req and section_path:
                    sec_sub = str(section_path)[:30]
                    found = conn.execute(
                        "SELECT req_id FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 "
                        "AND (instr(lower(clause_label), lower(?)) > 0 OR instr(lower(title), lower(?)) > 0 OR instr(lower(source_quote), lower(?)) > 0) ORDER BY req_id LIMIT 1",
                        (scope.project_id, scope.lot_id, sec_sub, sec_sub, sec_sub),
                    ).fetchone()
                    target_req = found["req_id"] if found else None
                if allow_retry and not target_req:
                    needle_text = str(section_path or "") + str(original_quote or "")
                    best_req, best_score = None, 0
                    for candidate in conn.execute(
                        "SELECT req_id,title,source_quote FROM v11_requirements "
                        "WHERE project_id=? AND lot_id=? AND is_current=1",
                        (scope.project_id, scope.lot_id),
                    ):
                        score = len(set(needle_text) & set(candidate["title"] + (candidate["source_quote"] or "")))
                        if score > best_score:
                            best_req, best_score = candidate["req_id"], score
                    if best_req and best_score >= 3:
                        target_req = best_req
                if target_req is not None:
                    clean_diff["target_req_id"] = target_req
                else:
                    clean_diff.pop("target_req_id", None)
                old_revision = None
                if target_req:
                    old = conn.execute(
                        "SELECT revision FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=? "
                        "ORDER BY revision DESC LIMIT 1",
                        (scope.project_id, scope.lot_id, target_req),
                    ).fetchone()
                    old_revision = int(old["revision"]) if old else None
                clean_diffs.append(clean_diff)
                resolved_rows.append(
                    {
                        "change_id": detail_id,
                        "change_type": change_type,
                        "target_section_path": section_path,
                        "original_quote": original_quote,
                        "addendum_quote": addendum_quote,
                        "impact_summary": diff.get("impact_summary"),
                        "affected": affected,
                        "clean_diff": clean_diff,
                        "change_kind": change_kind,
                        "target_req": target_req,
                        "old_revision": old_revision,
                        "change_row_id": f"CHG-{offset:03d}",
                    }
                )
            conn.execute(
                """INSERT INTO tender_addenda_v12(
                       project_id,lot_id,addendum_id,revision,source_ref_json,baseline_revision,
                       changes_json,timeline_json,state,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(project_id,lot_id,addendum_id,revision) DO UPDATE SET
                       source_ref_json=excluded.source_ref_json,
                       baseline_revision=excluded.baseline_revision,
                       changes_json=excluded.changes_json,
                       timeline_json=excluded.timeline_json,
                       state=excluded.state, operator=excluded.operator,
                       created_at=excluded.created_at""",
                (
                    scope.project_id,
                    scope.lot_id,
                    addendum_id,
                    1,
                    json_dump(source_ref),
                    int(state["baseline_revision"]),
                    json_dump(clean_diffs),
                    json_dump(timeline_payload),
                    "candidate",
                    actor.operator,
                    now,
                ),
            )
            for resolved in resolved_rows:
                conn.execute(
                    """INSERT INTO tender_addendum_change_details(
                           project_id,lot_id,addendum_id,revision,change_id,change_type,
                           target_section_path,original_quote,addendum_quote,impact_summary,
                           affected_surfaces_json,details_json,state)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(project_id,lot_id,addendum_id,revision,change_id) DO UPDATE SET
                           change_type=excluded.change_type,
                           target_section_path=excluded.target_section_path,
                           original_quote=excluded.original_quote,
                           addendum_quote=excluded.addendum_quote,
                           impact_summary=excluded.impact_summary,
                           affected_surfaces_json=excluded.affected_surfaces_json,
                           details_json=excluded.details_json, state=excluded.state""",
                    (
                        scope.project_id,
                        scope.lot_id,
                        addendum_id,
                        1,
                        resolved["change_id"],
                        resolved["change_type"],
                        resolved["target_section_path"],
                        resolved["original_quote"],
                        resolved["addendum_quote"],
                        resolved["impact_summary"],
                        json_dump(resolved["affected"]),
                        json_dump(resolved["clean_diff"]),
                        "candidate",
                    ),
                )
                updated = conn.execute(
                    "UPDATE addendum_changes SET change_kind=?,req_id=?,old_revision=?,"
                    "match_state=?,new_quote=? WHERE project_id=? AND lot_id=? AND addendum_id=? AND change_id=?",
                    (
                        resolved["change_kind"],
                        resolved["target_req"],
                        resolved["old_revision"],
                        "unique" if resolved["target_req"] else "unmatched",
                        str(resolved["addendum_quote"] or "")[:500],
                        scope.project_id,
                        scope.lot_id,
                        addendum_id,
                        resolved["change_row_id"],
                    ),
                )
                if updated.rowcount == 0:
                    conn.execute(
                        """INSERT INTO addendum_changes(
                               project_id,lot_id,addendum_id,change_id,source_doc_id,baseline_revision,
                               req_id,old_revision,change_kind,match_state,new_quote,state,operator,created_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            scope.project_id,
                            scope.lot_id,
                            addendum_id,
                            resolved["change_row_id"],
                            source_doc_id,
                            int(state["baseline_revision"]),
                            resolved["target_req"],
                            resolved["old_revision"],
                            resolved["change_kind"],
                            "unique" if resolved["target_req"] else "unmatched",
                            str(resolved["addendum_quote"] or "")[:500],
                            "candidate",
                            actor.operator,
                            now,
                        ),
                    )
        self._persist_ocr_entries_tx(conn, scope, source_doc_id, cleaning_stats.get("ocr_entries") or [], now)
        ocr_log_ids = list(cleaning_stats.pop("tender_ocr_log_ids", []) or [])
        source_row = conn.execute(
            "SELECT ext_json FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=? AND version=?",
            (scope.project_id, scope.lot_id, source_doc_id, source_version),
        ).fetchone()
        if source_row is None:
            conn.execute(
                """INSERT INTO sources(project_id,lot_id,source_doc_id,source_key,version,version_label,
                       source_kind,relative_path,origin_label,sha256,ingest_state,ext_json,
                       supersedes_source_doc_id,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(project_id,lot_id,source_doc_id,version) DO NOTHING""",
                (
                    scope.project_id,
                    scope.lot_id,
                    source_doc_id,
                    source_key_value or f"tender:{source_doc_id}",
                    source_version,
                    "V1.1",
                    "addendum",
                    "",
                    filename,
                    parsed.sha256,
                    "indexed",
                    json_dump({"cleaning": cleaning_stats, "tender_ocr": cleaning_stats.get("tender_ocr") or {}}),
                    None,
                    actor.operator,
                    now,
                ),
            )
            source_row = conn.execute(
                "SELECT ext_json FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=? AND version=?",
                (scope.project_id, scope.lot_id, source_doc_id, source_version),
            ).fetchone()
        if source_row is not None:
            ext = json_load(source_row["ext_json"], {}) if hasattr(source_row, "keys") else {}
            if isinstance(ext, dict):
                ext["cleaning"] = cleaning_stats
                ext["tender_ocr"] = cleaning_stats.get("tender_ocr") or {}
                conn.execute(
                    "UPDATE sources SET ext_json=? WHERE project_id=? AND lot_id=? AND source_doc_id=? AND version=?",
                    (json_dump(ext), scope.project_id, scope.lot_id, source_doc_id, source_version),
                )
        receipt = self.repo.create_task(
            conn,
            scope,
            actor,
            kind="tender_ingest",
            zone_id="tender:ingest",
            operation_key=operation_key,
            subject=("addendum", addendum_id),
            result={
                "addendum_id": addendum_id,
                "addendum_changes": inserted,
                "revision": 1,
                "source_doc_id": source_doc_id,
                "source_ref": {"source_doc_id": source_doc_id, "version": source_version, "sha256": parsed.sha256},
                "cleaning": cleaning_stats,
                "invocation_log_ids": (
                    (chapter_log_ids + body_log_ids + timeline_log_ids) if ai_result is not None else []
                )
                + ocr_log_ids,
            },
        )
        self.repo.remember(conn, scope, actor, "tender.ingest", operation_key, request, receipt, receipt["task_id"])
        from core.services.workbench.rag_sync import sync_workbench_rag_index_inline

        inline_ok = sync_workbench_rag_index_inline(
            conn,
            scope,
            chunk_target_chars=inline_chunk_target,
            chunk_overlap_percent=inline_overlap,
            operation_id=f"tender:{operation_key}:rag",
        )
        if on_inline_rag is not None:
            on_inline_rag(inline_ok)
        if not manage_transaction:
            return receipt, row_publish_started
        self._commit_with_preview_cleanup(
            conn,
            paths,
            scope,
            preview_pdf_artifact_ids,
            source_work_names,
            precondition=lambda: complete_publication(receipt),
            committed_check=publication_committed,
        )
        return receipt, row_publish_started

    def _merge_plan(
        self,
        conn: Any,
        scope: Scope,
        source_doc_id: str,
        prepared_requirements: Sequence[dict[str, Any]],
        *,
        preserve_cross_source: bool = False,
    ) -> dict[str, Any]:
        """Plan merge-mode publication: keep other-source current rows, replace same-source rows, dedupe quotes."""
        src_key_row = conn.execute(
            "SELECT source_key FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=? "
            "ORDER BY version DESC LIMIT 1",
            (scope.project_id, scope.lot_id, source_doc_id),
        ).fetchone()
        current_key = str(src_key_row["source_key"] or "") if src_key_row is not None else ""
        rows = conn.execute(
            "SELECT r.req_id,r.revision,r.source_quote,r.source_doc_id,r.source_version,r.product_group,"
            "COALESCE(s.source_key,'') AS source_key "
            "FROM v11_requirements r LEFT JOIN sources s ON s.project_id=r.project_id "
            "AND s.lot_id=r.lot_id AND s.source_doc_id=r.source_doc_id AND s.version=r.source_version "
            "WHERE r.project_id=? AND r.lot_id=? AND r.is_current=1 ORDER BY r.req_id",
            (scope.project_id, scope.lot_id),
        ).fetchall()
        same = [
            r
            for r in rows
            if str(r["source_doc_id"]) == source_doc_id
            or (current_key and str(r["source_key"] or "") == current_key)
        ]
        same_ids = {str(r["req_id"]) for r in same}
        other = [r for r in rows if str(r["req_id"]) not in same_ids]

        def group_key(obj: Any) -> str:
            val = obj.get("product_group") or obj.get("system_context") if isinstance(obj, Mapping) else (
                obj["product_group"]
            )
            return compact(str(val or ""))

        def skip_other(q: str, g: str) -> bool:
            groups = other_groups.get(q)
            return groups is not None and (not g or g in groups or "" in groups)

        other_groups: dict[str, set[str]] = {}
        for r in other:
            other_groups.setdefault(compact(str(r["source_quote"] or "")), set()).add(group_key(r))
        same_by_quote: dict[str, list[str]] = {}
        for r in same:
            same_by_quote.setdefault(compact(str(r["source_quote"] or "")), []).append(str(r["req_id"]))
        all_ids = {
            str(r["req_id"])
            for r in conn.execute(
                "SELECT DISTINCT req_id FROM v11_requirements WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id),
            ).fetchall()
        }
        max_num = max(
            [int(m.group(1)) for rid in all_ids if (m := re.fullmatch(r"REQ-(\d+)", rid))] or [0]
        )
        items: list[dict[str, Any]] = []
        added: list[str] = []
        updated: list[str] = []
        seen_keys: set[tuple[str, str]] = set()
        used_same_ids: set[str] = set()
        used_new_ids: set[str] = set()
        for raw in prepared_requirements:
            item = dict(raw)
            q = compact(str(item.get("source_quote_text") or ""))
            g = group_key(item)
            # 去重纳入产品/系统与来源块上下文：同句跨章/跨来源仅聚类提示，不吞来源。
            src_ctx = (
                tuple(item.get("source_block_ids") or ()),
                str(item.get("chapter_path") or ""),
            ) if preserve_cross_source else ()
            dedup_key = (q, g, *src_ctx)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            if not preserve_cross_source and skip_other(q, g):
                continue
            existing_id = next((rid for rid in same_by_quote.get(q, []) if rid not in used_same_ids), None)
            if existing_id is not None:
                item["req_id"] = existing_id
                used_same_ids.add(existing_id)
                item["_merge_change_kind"] = "modified"
                if item["req_id"] not in updated:
                    updated.append(item["req_id"])
            else:
                candidate = str(item.get("req_id") or "")
                if not candidate or candidate in all_ids or candidate in used_new_ids:
                    while True:
                        max_num += 1
                        candidate = f"REQ-{max_num:03d}"
                        if candidate not in all_ids and candidate not in used_new_ids:
                            break
                item["req_id"] = candidate
                item["_merge_change_kind"] = "added"
                if candidate not in added:
                    added.append(candidate)
                all_ids.add(candidate)
                used_new_ids.add(candidate)
            items.append(item)
        new_quotes = {
            compact(str(it.get("source_quote_text") or ""))
            for it in prepared_requirements
            if not skip_other(compact(str(it.get("source_quote_text") or "")), group_key(it))
        }
        removed = [str(r["req_id"]) for r in same if compact(str(r["source_quote"] or "")) not in new_quotes]
        kept = [str(r["req_id"]) for r in other]
        return {
            "items": items,
            "added_req_ids": added,
            "updated_req_ids": updated,
            "kept_req_ids": kept,
            "removed_req_ids": removed,
            "same_req_ids": sorted(same_ids),
        }

    def _publish_procurement_tx(
        self,
        conn: Any,
        paths: Any,
        scope: Scope,
        actor: ActorContext,
        *,
        task_id: str | None,
        source_doc_id: str,
        source_version: int,
        parsed: Any,
        kind: str,
        companion: tuple[str, bytes] | None,
        staged: list[dict[str, Any]],
        precomputed_companion_warnings: list[dict[str, Any]],
        pending_warnings: Sequence[dict[str, Any]],
        prepared_requirements: Sequence[dict[str, Any]],
        chapters: Sequence[dict[str, Any]] | None = None,
        timeline_payload: dict[str, Any] | None = None,
        cleaning_stats: dict[str, Any],
        chapter_log_ids: list[str],
        body_log_ids: list[str],
        timeline_log_ids: list[str],
        ai_result: Any,
        operation_key: str,
        request: dict[str, Any],
        now: str,
        preview_pdf_artifact_ids: list[str],
        source_work_names: list[str],
        complete_publication: Callable[[dict[str, Any]], None],
        on_inline_rag: Callable[[bool], None] | None = None,
        inline_chunk_target: int,
        inline_overlap: int,
        publication_committed: Callable[[], bool],
        telemetry: Mapping[str, Any] | None = None,
        manage_transaction: bool = True,
        merge_mode: str = "replace",
        merge_summary: dict[str, Any] | None = None,
        host_agent_mode: bool = False,
    ) -> tuple[dict[str, Any], float]:
        pending_warnings = list(pending_warnings)
        merge_mode = str(merge_mode or "replace").strip().lower()
        if merge_mode not in {"replace", "merge"}:
            raise InvalidInputError("merge_mode 仅支持 replace / merge", field="merge_mode")
        merge_plan = (
            self._merge_plan(
                conn, scope, source_doc_id, prepared_requirements,
                preserve_cross_source=host_agent_mode,
            )
            if merge_mode == "merge"
            else None
        )
        old_current_ids = [
            str(r["req_id"])
            for r in conn.execute(
                "SELECT req_id FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 ORDER BY req_id",
                (scope.project_id, scope.lot_id),
            ).fetchall()
        ]
        insert_items = list(merge_plan["items"]) if merge_plan is not None else list(prepared_requirements)
        detected_anomaly = _detect_separated_tech_spec(list(chapters or []), prepared_requirements, parsed.units)
        anomaly_views: list[dict[str, Any]] = []
        if detected_anomaly:
            anomaly_id = new_id("ANM")
            detected_anomaly["anomaly_id"] = anomaly_id
            anomaly_views.append(detected_anomaly)
            pending_warnings.append(
                {
                    "warning_kind": "uncovered_unit",
                    "importance_level": "star_disqualify",
                    "unit_ref": "",
                    "chapter_path": str((detected_anomaly.get("evidence") or {}).get("chapter_path") or ""),
                    "page_or_section": "",
                    "source_quote": str(
                        (detected_anomaly.get("evidence") or {}).get("matched_phrase")
                        or detected_anomaly.get("summary")
                        or ""
                    )[:500],
                    "reason_code": "EXTERNAL_TECH_SPEC_ATTACHMENT_REQUIRED",
                    "detail_message": str(detected_anomaly.get("summary") or ""),
                    "cell_coords": {},
                }
            )
        companion_warnings: list[dict[str, Any]] | None = None
        companion_ref: dict[str, Any] | None = None
        companion_sha = hashlib.sha256(companion[1]).hexdigest() if companion is not None else ""
        companion_id = f"COMP-{source_doc_id}"
        if companion is not None:
            companion_warnings = self._persist_companion(
                paths,
                conn,
                scope,
                actor,
                task_id or "",
                source_doc_id,
                source_version,
                companion,
                "\n".join(unit.raw_text for unit in parsed.units),
                staged=staged,
                precomputed_warnings=precomputed_companion_warnings,
            )
            companion_ref = {
                "source_doc_id": companion_id,
                "version": 1,
                "sha256": companion_sha,
            }

        if merge_plan is not None:
            same_ids = list(merge_plan.get("same_req_ids") or [])
            if same_ids:
                placeholders = ",".join("?" for _ in same_ids)
                conn.execute(
                    f"UPDATE v11_requirements SET is_current=0 WHERE project_id=? AND lot_id=? "
                    f"AND is_current=1 AND req_id IN ({placeholders})",
                    (scope.project_id, scope.lot_id, *same_ids),
                )
        else:
            conn.execute(
                "UPDATE v11_requirements SET is_current=0 WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id),
            )
        row_publish_started = time.monotonic()
        inserted_req_ids: list[str] = []
        for item in insert_items:
            is_comp_item = bool(item.get("is_companion") and companion is not None)
            item_src_doc_id = companion_id if is_comp_item else source_doc_id
            item_src_ver = 1 if is_comp_item else source_version
            item_src_sha = companion_sha if is_comp_item else parsed.sha256
            anchor_locator = item["anchor_locator"]
            if isinstance(anchor_locator, dict) and isinstance(anchor_locator.get("source_ref"), dict):
                anchor_locator["source_ref"] = {
                    "source_doc_id": item_src_doc_id,
                    "version": item_src_ver,
                    "sha256": item_src_sha,
                }
            req_id = item["req_id"]
            prior = conn.execute(
                "SELECT COALESCE(MAX(revision),0) FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=?",
                (scope.project_id, scope.lot_id, req_id),
            ).fetchone()[0]
            revision = int(prior) + 1
            conn.execute(
                """INSERT INTO v11_requirements(
                       project_id,lot_id,req_id,revision,requirement_level,original_marker,
                       clause_label,title,source_doc_id,source_version,source_sha256,source_quote,
                       score_points,level_needs_review,change_kind,is_current,body_json,operator,created_at,
                       chapter_id,chapter_path,requirement_domain,product_group,vendor_scope,
                       material_kind,source_order,domain_needs_review)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    req_id,
                    revision,
                    item["ai_level"],
                    item["original_marker"],
                    item["clause_label"],
                    item["text_title"],
                    item_src_doc_id,
                    item_src_ver,
                    item_src_sha,
                    item["source_quote_text"],
                    str(item["ai_score"]) if item["ai_score"] is not None else None,
                    item["has_title"],
                    str(item.get("_merge_change_kind")) if merge_plan is not None and item.get("_merge_change_kind")
                    else ("unchanged" if kind == "procurement" else "modified"),
                    1,
                    json_dump(item["body"]),
                    actor.operator,
                    now,
                    item["chapter_id"],
                    item["chapter_path"],
                    item["requirement_domain"],
                    item["product_group"],
                    item["vendor_scope"],
                    item["material_kind"],
                    item["source_order"],
                    item["domain_needs_review"],
                ),
            )
            inserted_req_ids.append(req_id)
            conn.execute(
                """INSERT INTO tender_requirement_locators(
                       project_id,lot_id,req_id,revision,locator_json)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(project_id,lot_id,req_id,revision) DO UPDATE SET
                       locator_json=excluded.locator_json""",
                (scope.project_id, scope.lot_id, req_id, revision, json_dump(anchor_locator)),
            )
            conn.execute(
                """INSERT INTO vendor_assignments_v11(
                       project_id,lot_id,req_id,requirement_revision,owner,vendor_id,
                       material_kind,state,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(project_id,lot_id,req_id) DO UPDATE SET
                       requirement_revision=excluded.requirement_revision,
                       updated_at=excluded.updated_at""",
                (
                    scope.project_id,
                    scope.lot_id,
                    req_id,
                    revision,
                    item["ai_owner"],
                    None,
                    item["material_kind"] if item["ai_owner"] == "vendor" else None,
                    "proposed",
                    now,
                ),
            )
        if merge_plan is not None:
            summary_payload = {
                "merge_mode": "merge",
                "added_req_ids": list(merge_plan.get("added_req_ids") or []),
                "updated_req_ids": list(merge_plan.get("updated_req_ids") or []),
                "kept_req_ids": list(merge_plan.get("kept_req_ids") or []),
                "removed_req_ids": list(merge_plan.get("removed_req_ids") or []),
            }
        else:
            summary_payload = {
                "merge_mode": "replace",
                "added_req_ids": list(dict.fromkeys(inserted_req_ids)),
                "updated_req_ids": [],
                "kept_req_ids": [],
                "removed_req_ids": [rid for rid in old_current_ids if rid not in set(inserted_req_ids)],
            }
        if merge_summary is not None:
            merge_summary.clear()
            merge_summary.update(summary_payload)
        self._sync_vendor_assignments(conn, scope)
        self._sync_deviation_requirements(conn, scope, actor)
        self._seed_modules(conn, scope, actor)
        baseline = self.repo.bump(conn, scope, "baseline_revision")
        warning_views: list[dict[str, Any]] = []
        for warning in pending_warnings:
            warning_id = str(warning.get("warning_id") or new_id("WARN"))
            conn.execute(
                """INSERT INTO tender_extraction_warnings(
                       project_id,lot_id,warning_id,baseline_revision,source_doc_id,source_version,
                       source_sha256,warning_kind,importance_level,unit_ref,chapter_path,page_or_section,
                       cell_coords_json,source_quote,reason_code,detail_message,state,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    warning_id,
                    baseline,
                    source_doc_id,
                    source_version,
                    parsed.sha256,
                    str(warning.get("warning_kind") or "uncovered_unit"),
                    str(warning.get("importance_level") or "normal"),
                    warning.get("unit_ref"),
                    str(warning.get("chapter_path") or ""),
                    str(warning.get("page_or_section") or ""),
                    json_dump(warning.get("cell_coords") or {}),
                    str(warning.get("source_quote") or "")[:2000],
                    str(warning.get("reason_code") or ""),
                    str(warning.get("detail_message") or ""),
                    "open",
                    now,
                ),
            )
            warning_views.append(
                {
                    "warning_id": warning_id,
                    "warning_kind": str(warning.get("warning_kind") or "uncovered_unit"),
                    "importance_level": str(warning.get("importance_level") or "normal"),
                    "state": "open",
                    "user_message": str(
                        warning.get("user_message") or warning.get("detail_message")
                        or "该部分内容需要人工核对，暂不影响已确认条款；请查看提示位置并确认是否需要补充或调整。"
                    ),
                }
            )
        for anomaly in anomaly_views:
            conn.execute(
                """INSERT INTO tender_intake_anomalies(
                       project_id,lot_id,anomaly_id,baseline_revision,source_doc_id,anomaly_code,
                       severity,summary,evidence_json,recommended_action_json,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    anomaly["anomaly_id"],
                    int(baseline),
                    source_doc_id,
                    anomaly["anomaly_code"],
                    anomaly["severity"],
                    anomaly["summary"],
                    json_dump(anomaly.get("evidence") or {}),
                    json_dump(anomaly.get("recommended_action") or {}),
                    now,
                ),
            )
        if timeline_payload and timeline_payload.get("bid_deadline"):
            conn.execute(
                """INSERT INTO project_bidder_profiles(project_id,lot_id,bid_deadline_iso,updated_at)
                   VALUES(?,?,?,?)
                   ON CONFLICT(project_id,lot_id) DO UPDATE SET
                       bid_deadline_iso=excluded.bid_deadline_iso,updated_at=excluded.updated_at""",
                (scope.project_id, scope.lot_id, str(timeline_payload.get("bid_deadline")), now),
            )
        self._mark_deviation_stale(conn, scope)
        self._inherit_timeline(conn, scope, actor, baseline - 1, baseline)
        if timeline_payload is not None:
            t = timeline_payload
            conn.execute(
                """INSERT INTO tender_timelines(project_id,lot_id,baseline_revision,
                       extracted_clarification_deadline,extracted_bid_deadline,extracted_submission_mode,
                       extracted_presentation_required,extracted_bid_validity_days,manual_json,
                       source_quotes_json,conflicts_json,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,'{}',?,?,?,?)
                   ON CONFLICT(project_id,lot_id,baseline_revision) DO UPDATE SET
                       extracted_clarification_deadline=excluded.extracted_clarification_deadline,
                       extracted_bid_deadline=excluded.extracted_bid_deadline,
                       extracted_submission_mode=excluded.extracted_submission_mode,
                       extracted_presentation_required=excluded.extracted_presentation_required,
                       extracted_bid_validity_days=excluded.extracted_bid_validity_days,
                       source_quotes_json=excluded.source_quotes_json,
                       conflicts_json=excluded.conflicts_json,
                       operator=excluded.operator, created_at=excluded.created_at""",
                (
                    scope.project_id,
                    scope.lot_id,
                    baseline,
                    t["clarification_deadline"],
                    t["bid_deadline"],
                    t["submission_mode"],
                    None if t["presentation_required"] is None else int(t["presentation_required"]),
                    t["bid_validity_days"],
                    json_dump(t["source_quotes"]),
                    json_dump(t["conflicts"]),
                    actor.operator,
                    now,
                ),
            )
        ocr_log_ids = list(cleaning_stats.pop("tender_ocr_log_ids", []) or [])
        task_result: dict[str, Any] = {
            "source_doc_id": source_doc_id,
            "revision": baseline,
            "source_ref": {"source_doc_id": source_doc_id, "version": source_version, "sha256": parsed.sha256},
            "cleaning": cleaning_stats,
            "invocation_log_ids": ((chapter_log_ids + body_log_ids + timeline_log_ids) if ai_result is not None else [])
            + ocr_log_ids,
        }
        if warning_views:
            task_result["warnings"] = warning_views
            task_result["publish_status"] = "completed_with_warnings"
        if companion_ref is not None:
            task_result["warnings"] = companion_warnings or []
            task_result["companion_source_ref"] = companion_ref
        if anomaly_views:
            task_result["anomalies"] = list(anomaly_views)
        if merge_mode == "merge":
            task_result["merge"] = dict(summary_payload)
        receipt = self.repo.create_task(
            conn,
            scope,
            actor,
            kind="tender_ingest",
            zone_id="tender:ingest",
            operation_key=operation_key,
            subject=("source", source_doc_id),
            result=task_result,
        )
        if companion_ref is not None:
            receipt["warnings"] = companion_warnings or []
            receipt["companion_source_ref"] = companion_ref
        if anomaly_views:
            receipt["anomalies"] = list(anomaly_views)
        self.repo.remember(conn, scope, actor, "tender.ingest", operation_key, request, receipt, receipt["task_id"])
        from core.services.workbench.rag_sync import sync_workbench_rag_index_inline

        inline_ok = sync_workbench_rag_index_inline(
            conn,
            scope,
            chunk_target_chars=inline_chunk_target,
            chunk_overlap_percent=inline_overlap,
            operation_id=f"tender:{operation_key}:rag",
        )
        if on_inline_rag is not None:
            on_inline_rag(inline_ok)
        if not manage_transaction:
            return receipt, row_publish_started
        self._commit_with_preview_cleanup(
            conn,
            paths,
            scope,
            preview_pdf_artifact_ids,
            source_work_names,
            precondition=lambda: complete_publication(receipt),
            committed_check=publication_committed,
        )
        return receipt, row_publish_started
