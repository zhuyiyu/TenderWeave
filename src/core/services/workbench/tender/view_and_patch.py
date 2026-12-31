from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from core.errors import (
    InvalidInputError,
    InvalidStateError,
    NotFoundError,
    ScopeDeniedError,
    TenderDeadlineExceededError,
)
from core.models import ActorContext, Scope
from core.services.workbench.common import _levels, _requirement, LEVELS
from core.services.workbench.repository import StaleRevisionError, iso, json_dump, json_load, new_id
from .normalize import _clean_timeline_data, _valid_scaled_rect
from .schemas import _TIMELINE_FIELDS, _TenderBase
from .warnings_and_resume import _rollover_open_warnings


REQUIREMENT_PATCH_FIELDS = frozenset(
    {"domain", "requirement_domain", "classification", "scope_excluded", "parent_title", "lot_id", "requirement_level"}
)
_DOMAIN_PATCH_FIELDS = frozenset({"domain", "requirement_domain", "classification"})
_SUBSTANTIVE_REQUIREMENT_PATCH_FIELDS = frozenset({"requirement_level", "lot_id"})
_QUOTE_KEY = "source_quote_preserved"


def normalize_requirement_patch(field: Any, value: Any, reason: Any) -> tuple[str, Any, str]:
    """校验人工纠正字段与值；招标原文不可覆盖。"""
    if not isinstance(field, str) or field not in REQUIREMENT_PATCH_FIELDS:
        raise InvalidInputError(
            f"不允许修改字段 {field!r}；招标原文不可覆盖",
            field="field",
            details={"allowed_fields": sorted(REQUIREMENT_PATCH_FIELDS)},
        )
    if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 500:
        raise InvalidInputError("人工纠正原因 reason 不能为空且不超过 500 字", field="reason")
    clean_reason, val = reason.strip(), (value.strip() if isinstance(value, str) else value)
    if field in {"domain", "requirement_domain", "classification"}:
        low = val.lower() if isinstance(val, str) else ""
        mapping = {
            "technical": "technical",
            "technical_core": "technical",
            "commercial": "commercial",
            "commercial_core": "commercial",
        }
        allowed = {"technical", "commercial"} if field != "classification" else mapping
        if low not in allowed:
            raise InvalidInputError(f"{field} 取值仅支持 technical / commercial", field="value")
        return field, low if field != "classification" else mapping[low], clean_reason
    if field == "scope_excluded":
        if isinstance(value, bool):
            return field, value, clean_reason
        token = val.lower() if isinstance(val, str) else ""
        if token in {"true", "1", "yes", "是"} or (
            isinstance(value, int) and not isinstance(value, bool) and value == 1
        ):
            return field, True, clean_reason
        if token in {"false", "0", "no", "否"} or (isinstance(value, int) and value == 0):
            return field, False, clean_reason
        raise InvalidInputError("scope_excluded 仅支持 true/false", field="value")
    if field == "parent_title":
        if not isinstance(val, str) or not val or len(val) > 200:
            raise InvalidInputError("parent_title 不能为空且不超过 200 字", field="value")
    elif field == "lot_id":
        if not isinstance(val, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", val):
            raise InvalidInputError("lot_id 格式不合法", field="value")
    elif val not in LEVELS:
        raise InvalidInputError("requirement_level 不合法", field="value")
    return field, val, clean_reason


def requirement_patch_warnings(field: str, value: Any, *, level: str, marker: Any, quote: Any) -> list[dict[str, Any]]:
    """排除强制/星标条款时给出明确废标风险告警（不自动写应答）。"""
    mandatory = level == "star_disqualify" or "★" in str(marker or "") or "mandatory" in str(marker or "").lower()
    mandatory = mandatory or str(quote or "").lstrip().startswith("★")
    excluded = (field == "scope_excluded" and value is True) or (
        field == "requirement_level" and value != "star_disqualify"
    )
    if mandatory and excluded:
        return [
            {
                "code": "MANDATORY_EXCLUSION_RISK",
                "severity": "warning",
                "message": "排除强制/星标（★/mandatory）条款存在废标风险，请人工核对招标原文后再确认范围；招标原文保持不变",
            }
        ]
    return []


_UNREAD_PAGE_CODE_RE = re.compile(r"(?:UNREAD_PAGE|SCANNED.*(?:UNOCR|OCR)|OCR_PAGE)", re.I)
_PAGE_NO_RE = re.compile(r"(?:第\s*(\d+)\s*页)|(?:\bpage\b|\bp)[\s:._=#-]*(\d+)", re.I)


def _page_numbers(value: Any) -> list[int]:
    if isinstance(value, bool) or value is None:
        return []
    if isinstance(value, int):
        return [value] if value > 0 else []
    if isinstance(value, float) and value.is_integer():
        return [int(value)] if value > 0 else []
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return [int(text)] if int(text) > 0 else []
        found = [int(m.group(1) or m.group(2)) for m in _PAGE_NO_RE.finditer(text)]
        return list(dict.fromkeys(n for n in found if n > 0))
    if isinstance(value, (list, tuple, set)):
        out: list[int] = []
        for part in value:
            for num in _page_numbers(part):
                if num not in out:
                    out.append(num)
        return out
    return []


def _evidence_mapping(item: Mapping[str, Any]) -> dict[str, Any]:
    raw = item.get("evidence")
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        loaded = json_load(raw, {})
        return loaded if isinstance(loaded, dict) else {"text": raw}
    raw_json = item.get("evidence_json")
    if isinstance(raw_json, str) and raw_json.strip():
        loaded = json_load(raw_json, {})
        return loaded if isinstance(loaded, dict) else {}
    return {}


def _explicit_pages(mapping: Mapping[str, Any]) -> list[int]:
    pages: list[int] = []
    for key in ("pages", "page_numbers", "page_refs", "page", "page_no", "physical_page_no", "page_or_section"):
        for num in _page_numbers(mapping.get(key)):
            if num not in pages:
                pages.append(num)
    if isinstance(mapping.get("unread_pages"), (list, tuple, set)):
        for num in _page_numbers(mapping["unread_pages"]):
            if num not in pages:
                pages.append(num)
    return pages


def _scalar_page_count(mapping: Mapping[str, Any]) -> int:
    for key in ("unread_pages", "unread_page_count", "scanned_unit_count", "pages_count", "count"):
        value = mapping.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return 0


def compute_coverage_summary(
    chapter_map: list[dict[str, Any]],
    anomalies: list[dict[str, Any]] | None = None,
    warnings: list[dict[str, Any]] | None = None,
    page_stats: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Six-group summary: chapter buckets and unread pages counted separately.

    Chapter buckets (parsed / no-requirement / unextracted) partition chapter_map;
    unread_pages counts unread page evidence from anomalies, extraction warnings
    and preview pages without extracted text, never chapter counts.
    """
    seen: set[str] = set()
    parsed = no_req = unextracted = 0
    unextracted_ids: list[str] = []
    for ch in chapter_map:
        cid = str(ch.get("chapter_id") or "")
        if not cid or cid in seen:
            continue
        seen.add(cid)
        state = str(ch.get("extraction_state") or "")
        parsed += int(state == "extracted")
        no_req += int(state == "skipped")
        if state not in {"extracted", "skipped"}:
            unextracted += 1
            unextracted_ids.append(cid)

    missing = 0
    open_anomalies = 0
    refs: set[str] = set()
    for idx, item in enumerate(anomalies or []):
        if item.get("resolved_at"):
            continue
        open_anomalies += 1
        code = str(item.get("anomaly_code") or item.get("code") or "")
        if "ATTACHMENT" in code:
            missing += 1
        ev = _evidence_mapping(item)
        has_unread_hint = bool(_UNREAD_PAGE_CODE_RE.search(code)) or any(
            key in item or key in ev for key in ("unread_pages", "unread_page_count", "physical_page_no")
        )
        if not has_unread_hint:
            continue
        doc_key = str(item.get("source_doc_id") or item.get("target_id") or item.get("anomaly_id") or code)
        item_tag = str(item.get("anomaly_id") or idx)
        pages = _explicit_pages(ev) or _explicit_pages(item)
        if not pages:
            text_pages = _page_numbers(
                " ".join(str(v) for v in (ev.get("text"), item.get("summary"), item.get("detail_message")) if v)
            )
            pages = text_pages
        if pages:
            refs.update(f"{doc_key}:{page}" for page in pages)
        else:
            count = _scalar_page_count(ev) or _scalar_page_count(item) or 1
            refs.update(f"{doc_key}:anom-{item_tag}-n{i}" for i in range(count))

    for idx, warning in enumerate(warnings or []):
        state = warning.get("state")
        if state is not None and str(state) != "open":
            continue
        kind = str(warning.get("warning_kind") or warning.get("code") or "")
        reason = str(warning.get("reason_code") or "")
        if kind != "scanned_page_unocr" and not _UNREAD_PAGE_CODE_RE.search(f"{kind} {reason}"):
            continue
        doc_key = str(warning.get("source_doc_id") or warning.get("warning_id") or f"w{idx}")
        pages = _explicit_pages(warning)
        if not pages:
            pages = _page_numbers(str(warning.get("detail_message") or warning.get("unit_ref") or ""))
        if pages:
            refs.update(f"{doc_key}:{page}" for page in pages)

    for stat in page_stats or []:
        total = int(stat.get("page_count") or 0)
        if total <= 0:
            continue
        indexed = set(_page_numbers(stat.get("indexed_pages")))
        missing_pages = [page for page in range(1, total + 1) if page not in indexed]
        doc_key = str(stat.get("source_doc_id") or stat.get("preview_id") or "preview")
        refs.update(f"{doc_key}:{page}" for page in missing_pages)

    unread_page_refs = sorted(refs)
    return {
        "parsed_chapters": parsed,
        "no_requirement_chapters": no_req,
        "unextracted_chapters": unextracted,
        "unread_pages": len(unread_page_refs),
        "missing_attachments": missing,
        "open_anomalies": open_anomalies,
        # Legacy aliases kept for existing consumers.
        "unread_or_pending_chapters": unextracted,
        "total_chapters": len(seen),
        "unread_or_pending_chapter_ids": unextracted_ids,
        "unextracted_chapter_ids": unextracted_ids,
        "unread_page_refs": unread_page_refs,
    }


class _TenderViewPatchMixin(_TenderBase):
    def _merge_companion(
        self,
        analysis_units: list[Any],
        companion: tuple[str, bytes] | None,
        *,
        deadline_monotonic: float | None = None,
    ) -> int:
        if companion is None:
            return 0
        try:
            parsed = self.core.parser.parse(
                companion[0],
                companion[1],
                isolate=True,
                sanitize_active_content=True,
                deadline_monotonic=deadline_monotonic,
            )
        except TenderDeadlineExceededError:
            raise
        except Exception:
            return 0
        primary = "\n".join(unit.raw_text for unit in analysis_units)
        merged = 0
        for unit in parsed.units:
            comp_ordinal = int(getattr(unit, "ordinal", 0) or 0)
            comp_page = str(getattr(unit, "page_or_section", "") or "")
            raw_unit_text = str(unit.raw_text or "")
            lines = [line.strip() for line in raw_unit_text.splitlines() if line.strip()]
            search_pos = 0
            for index, line in enumerate(lines):
                found_pos = raw_unit_text.find(line, search_pos)
                if found_pos >= 0:
                    search_pos = found_pos + len(line)
                if len(line) < 8 or line in primary:
                    continue
                anchor = next(
                    (prior for prior in reversed(lines[:index]) if len(prior) >= 8 and prior in primary), None
                )
                if anchor is None:
                    continue
                matches = [target for target in analysis_units if anchor in target.raw_text]
                if len(matches) != 1:
                    continue
                target = matches[0]
                target.raw_text = target.raw_text.rstrip() + "\n" + line
                appended_line_idx = max(0, len(target.raw_text.splitlines()) - 1)
                comp_set: set[str] = {str(x) for x in (getattr(target, "companion_lines", ()) or ())}
                comp_set.add(line)
                target.companion_lines = comp_set
                segs: list[dict[str, Any]] = [
                    dict(s) for s in (getattr(target, "source_segments", ()) or ()) if isinstance(s, dict)
                ]
                segs.append(
                    {
                        "parsed_ordinal": comp_ordinal,
                        "page": comp_page,
                        "start": max(0, found_pos),
                        "end": max(0, found_pos) + len(line) if found_pos >= 0 else len(line),
                        "merged_line_index": appended_line_idx,
                        "source": "companion_docx",
                        "synthetic": False,
                    }
                )
                target.source_segments = segs
                merged += 1
        return merged

    def _compute_companion_warnings(
        self,
        companion: tuple[str, bytes] | None,
        primary_text: str,
        *,
        deadline_monotonic: float | None = None,
    ) -> list[dict[str, Any]]:
        if companion is None:
            return []
        name, data = companion
        warnings: list[dict[str, Any]] = []
        try:
            parsed = self.core.parser.parse(
                name,
                data,
                isolate=True,
                sanitize_active_content=True,
                deadline_monotonic=deadline_monotonic,
            )
            companion_lines = {
                line.strip() for unit in parsed.units for line in unit.raw_text.splitlines() if len(line.strip()) >= 8
            }
            primary_lines = {line.strip() for line in primary_text.splitlines() if line.strip()}
            unmatched = companion_lines - primary_lines
            primary_by_key: dict[str, str] = {}
            for line in primary_lines:
                for sep in ("：", ":"):
                    if sep in line:
                        key, value = line.split(sep, 1)
                        if len(key.strip()) >= 2:
                            primary_by_key[key.strip()] = value.strip()
                        break
            conflicts = []
            for line in unmatched:
                for sep in ("：", ":"):
                    if sep in line:
                        key, value = line.split(sep, 1)
                        prior = primary_by_key.get(key.strip())
                        if prior is not None and prior != value.strip():
                            conflicts.append(line.strip())
                        break
            if not parsed.units:
                warnings.append({"code": "DOCX_PAIR_UNVERIFIED", "message": "伴随 DOCX 未提取到文字，未用于补全表格。"})
            elif conflicts:
                warnings.append(
                    {
                        "code": "DOCX_PAIR_CONFLICT",
                        "message": "DOCX 与 PDF 在参数/主体上存在冲突，两份证据均保留，请人工核对。",
                    }
                )
            elif unmatched:
                warnings.append(
                    {"code": "DOCX_PAIR_UNVERIFIED", "message": "DOCX 存在未能唯一对齐 PDF 的单元格，仅作为辅助证据。"}
                )
        except TenderDeadlineExceededError:
            raise
        except Exception:
            warnings.append({"code": "DOCX_PAIR_UNVERIFIED", "message": "伴随 DOCX 无法解析，未用于补全表格。"})
        return warnings

    def _persist_companion(
        self,
        paths,
        conn,
        scope: Scope,
        actor: ActorContext,
        task_id: str,
        source_doc_id: str,
        source_version: int,
        companion: tuple[str, bytes],
        primary_text: str = "",
        *,
        staged: list[dict[str, Any]],
        precomputed_warnings: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        from core.storage.worldirs import write_work_bytes_new

        name, data = companion
        blob = f"tender-companion-{new_id('BLOB')}.docx"
        sha = hashlib.sha256(data).hexdigest()
        device, inode = write_work_bytes_new(paths, scope.lot_id, blob, data)
        companion_id = f"COMP-{source_doc_id}"
        staged.append(
            {
                "paths": paths,
                "name": blob,
                "source_doc_id": companion_id,
                "sha256": sha,
                "main_id": source_doc_id,
                "main_version": source_version,
                "device": device,
                "inode": inode,
            }
        )
        conn.execute(
            """INSERT INTO sources(project_id,lot_id,source_doc_id,source_key,version,version_label,
                   source_kind,relative_path,origin_label,sha256,ingest_state,ext_json,operator,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                scope.project_id,
                scope.lot_id,
                companion_id,
                f"wb-tender-companion:{source_doc_id}",
                1,
                "V1",
                "reference",
                f"02_work/{blob}",
                Path(name).name,
                sha,
                "registered",
                json_dump({"origin": "tender_companion", "role": "tender"}),
                actor.operator,
                iso(),
            ),
        )
        conn.execute(
            """INSERT INTO tender_source_pairs(project_id,lot_id,source_doc_id,source_version,
                   companion_source_doc_id,companion_version,companion_sha256,created_at)
               VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(project_id,lot_id,source_doc_id,source_version) DO UPDATE SET
                   companion_source_doc_id=excluded.companion_source_doc_id,
                   companion_version=excluded.companion_version,
                   companion_sha256=excluded.companion_sha256,
                   created_at=excluded.created_at""",
            (scope.project_id, scope.lot_id, source_doc_id, source_version, companion_id, 1, sha, iso()),
        )
        if precomputed_warnings is not None:
            return precomputed_warnings
        return self._compute_companion_warnings(companion, primary_text)

    @staticmethod
    def _scaled_anchor_rects(
        words: list[Any], source_text: str, page: int, locator: dict[str, Any] | None
    ) -> list[dict[str, Any]]:
        if not isinstance(page, int) or page < 1:
            return []
        result: list[dict[str, Any]] = []
        try:
            from core.grounding.pdf_bbox import locate_in_layout

            if isinstance(locator, dict) and locator.get("status") == "page_only":
                return []
            for hit in locate_in_layout(words, source_text, page_hint=page, require_unique=True)[:8]:
                if int(hit.get("page", 0)) != page:
                    continue
                candidate = {key: hit.get(key) for key in ("page", "x1", "y1", "x2", "y2", "width", "height")}
                if _valid_scaled_rect(candidate):
                    result.append(candidate)
        except Exception:
            result = []
        if result:
            return result
        for hit in (locator or {}).get("rects", []) if isinstance(locator, dict) else []:
            if not isinstance(hit, dict) or int(hit.get("page", 0) or 0) != page:
                continue
            candidate = {
                "page": page,
                "x1": hit.get("x1"),
                "y1": hit.get("y1"),
                "x2": hit.get("x2"),
                "y2": hit.get("y2"),
                "width": hit.get("width", 1.0),
                "height": hit.get("height", 1.0),
            }
            if _valid_scaled_rect(candidate):
                result.append(candidate)
        return result

    @staticmethod
    def _anchor_locator(
        preview: dict[str, Any] | None,
        words: list[Any],
        quote: str,
        hint: str | None = None,
        fallback_quotes: list[str] | None = None,
        *,
        verified_page: int | None = None,
    ) -> dict[str, Any]:
        if not preview:
            return {
                "source_ref": None,
                "preview_id": None,
                "status": "unlocated",
                "page": None,
                "anchor_snippet": quote[:240] if quote else None,
                "rects": [],
                "match_confidence": None,
                "fallback_page": None,
            }
        source_ref = preview.get("source_ref")
        page_hint = verified_page
        if hint and page_hint is None:
            match = re.search(r"(\d+)", hint)
            if match:
                candidate = int(match.group(1))
                max_page = max((int(getattr(word, "page", 0)) for word in words), default=0)
                if 1 <= candidate <= max_page:
                    page_hint = candidate
        from core.grounding.pdf_bbox import locate_in_layout

        def _find(value: str, *, hinted: bool, require_unique: bool = True) -> list[dict]:
            if not words or not value:
                return []
            try:
                hits = locate_in_layout(
                    words,
                    value,
                    page_hint=page_hint if hinted else None,
                    require_unique=require_unique,
                )
            except Exception:
                return []
            return hits

        candidates = []
        for value in [
            quote,
            *(_quotes if (_quotes := fallback_quotes) else []),
            *([getattr(unit, "raw_text", "") for unit in []]),
        ]:
            if isinstance(value, str) and value.strip() and value.strip() not in candidates:
                candidates.append(value.strip())
        # The caller supplies source quote first, then cleaned unit text and
        # the model snippet.  Preserve that priority exactly.
        hits: list[dict] = []
        ambiguous_on_hint = False
        selected_quote = candidates[0] if candidates else quote
        for candidate in candidates:
            if page_hint is not None:
                hits = _find(candidate, hinted=True, require_unique=True)
                if not hits and _find(candidate, hinted=True, require_unique=False):
                    ambiguous_on_hint = True
                    selected_quote = candidate
                    break
            else:
                hits = []
            if not hits and page_hint is not None and verified_page is None:
                hits = _find(candidate, hinted=False, require_unique=True)
            if hits:
                selected_quote = candidate
                break
        if not hits and not ambiguous_on_hint:
            # PDF table rows often wrap; score >=6-char fragments and take the
            # unique page with the strongest character overlap.
            fragments = []
            for candidate in candidates:
                fragments.extend(
                    part.strip() for part in re.split(r"[，。；;、\s|]+", candidate) if len(part.strip()) >= 6
                )
            scores: dict[int, int] = {}
            fragment_hits: dict[int, list[dict]] = {}
            for fragment in fragments[:12]:
                if page_hint is not None:
                    fragment_result = _find(fragment, hinted=True, require_unique=True)
                    if not fragment_result and _find(fragment, hinted=True, require_unique=False):
                        fragment_result = []
                else:
                    fragment_result = _find(fragment, hinted=False, require_unique=True)
                if not fragment_result and page_hint is not None and verified_page is None:
                    fragment_result = _find(fragment, hinted=False, require_unique=True)
                for hit in fragment_result[:1]:
                    page = int(hit["page"])
                    scores[page] = scores.get(page, 0) + len(fragment)
                    fragment_hits.setdefault(page, []).append(hit)
            if scores:
                best_page = max(scores, key=lambda page: (scores[page], -page))
                if list(scores.values()).count(scores[best_page]) == 1:
                    hits = fragment_hits[best_page][:8]
                    selected_quote = quote
        if hits:
            rects = []
            for hit in hits[:8]:
                width = hit.get("width") or 1.0
                height = hit.get("height") or 1.0
                rects.append(
                    {
                        "page": hit["page"],
                        "x1": max(0.0, hit["x1"] / width),
                        "y1": max(0.0, hit["y1"] / height),
                        "x2": min(1.0, hit["x2"] / width),
                        "y2": min(1.0, hit["y2"] / height),
                    }
                )
            return {
                "source_ref": source_ref,
                "preview_id": preview["preview_id"],
                "status": "highlighted",
                "page": int(hits[0]["page"]),
                "anchor_snippet": selected_quote[:240],
                "rects": rects,
                "match_confidence": 1.0,
                "fallback_page": page_hint,
            }
        return {
            "source_ref": source_ref,
            "preview_id": preview["preview_id"],
            "status": "page_only" if page_hint else "unlocated",
            "page": verified_page,
            "anchor_snippet": selected_quote[:240] if selected_quote else None,
            "rects": [],
            "match_confidence": None,
            "fallback_page": page_hint,
        }

    @staticmethod
    def _timeline_source_row(conn, scope: Scope, baseline_revision: int | None) -> Any:
        if baseline_revision is None:
            return None
        return conn.execute(
            "SELECT * FROM tender_timelines WHERE project_id=? AND lot_id=? "
            "AND baseline_revision<=? ORDER BY baseline_revision DESC LIMIT 1",
            (scope.project_id, scope.lot_id, baseline_revision),
        ).fetchone()

    def _inherit_timeline(
        self,
        conn,
        scope: Scope,
        actor: ActorContext,
        from_baseline: int,
        to_baseline: int,
        *,
        manual: dict[str, Any] | None = None,
        extra_conflicts: list[dict[str, Any]] | None = None,
    ) -> None:
        source = self._timeline_source_row(conn, scope, from_baseline)
        if source is None:
            return
        manual_json = json_dump(manual) if manual is not None else source["manual_json"]
        conflicts = json_load(source["conflicts_json"], [])
        if extra_conflicts:
            conflicts = [*conflicts, *extra_conflicts]
        conn.execute(
            """INSERT INTO tender_timelines(project_id,lot_id,baseline_revision,
                   extracted_clarification_deadline,extracted_bid_deadline,extracted_submission_mode,
                   extracted_presentation_required,extracted_bid_validity_days,manual_json,
                   source_quotes_json,conflicts_json,operator,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(project_id,lot_id,baseline_revision) DO NOTHING""",
            (
                scope.project_id,
                scope.lot_id,
                to_baseline,
                source["extracted_clarification_deadline"],
                source["extracted_bid_deadline"],
                source["extracted_submission_mode"],
                source["extracted_presentation_required"],
                source["extracted_bid_validity_days"],
                manual_json,
                source["source_quotes_json"],
                json_dump(conflicts),
                actor.operator,
                iso(),
            ),
        )

    def _sync_deviation_requirements(self, conn, scope: Scope, actor: ActorContext) -> None:
        try:
            self.core.workbench.deviations.sync_requirements_conn(conn, scope, actor)
        except Exception:
            # Deviation frames are optional; a failed optional refresh must
            # not roll back a successfully parsed tender baseline.
            return

    @staticmethod
    def _sync_vendor_assignments(conn, scope: Scope) -> None:
        current = conn.execute(
            "SELECT req_id,revision,body_json FROM v11_requirements WHERE project_id=? AND lot_id=? "
            "AND is_current=1 ORDER BY req_id",
            (scope.project_id, scope.lot_id),
        ).fetchall()
        existing = {
            str(row["req_id"]): row
            for row in conn.execute(
                "SELECT * FROM vendor_assignments_v11 WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id),
            ).fetchall()
        }
        keep: set[str] = set()
        for row in current:
            req_id = str(row["req_id"])
            keep.add(req_id)
            body = json_load(row["body_json"], {}) or {}
            owner = str(body.get("owner") or "bidder")
            if owner == "business":
                owner = "commercial_team"
            if owner not in {"vendor", "bidder", "shared", "commercial_team"}:
                owner = "bidder"
            prior = existing.get(req_id)
            if prior is None:
                conn.execute(
                    "INSERT INTO vendor_assignments_v11(project_id,lot_id,req_id,requirement_revision,owner,"
                    "vendor_id,material_kind,state,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        scope.project_id,
                        scope.lot_id,
                        req_id,
                        int(row["revision"]),
                        owner,
                        None,
                        "manufacturer_auth" if owner == "vendor" else None,
                        "proposed",
                        iso(),
                    ),
                )
            elif int(prior["requirement_revision"]) != int(row["revision"]):
                conn.execute(
                    "UPDATE vendor_assignments_v11 SET requirement_revision=?,owner=?,updated_at=? "
                    "WHERE project_id=? AND lot_id=? AND req_id=?",
                    (int(row["revision"]), owner, iso(), scope.project_id, scope.lot_id, req_id),
                )
        for req_id in existing:
            if req_id not in keep:
                conn.execute(
                    "DELETE FROM vendor_assignments_v11 WHERE project_id=? AND lot_id=? AND req_id=?",
                    (scope.project_id, scope.lot_id, req_id),
                )

    @staticmethod
    def _sync_deviation_requirement_revision(
        conn, scope: Scope, req_id: str, old_revision: int, new_revision: int
    ) -> int:
        if old_revision == new_revision:
            return 0
        latest = conn.execute(
            "SELECT h.row_id,h.revision FROM deviation_rows_v11 h "
            "JOIN (SELECT row_id,MAX(revision) AS revision FROM deviation_rows_v11 "
            "WHERE project_id=? AND lot_id=? GROUP BY row_id) x "
            "ON x.row_id=h.row_id AND x.revision=h.revision "
            "WHERE h.project_id=? AND h.lot_id=? AND h.req_id=?",
            (scope.project_id, scope.lot_id, scope.project_id, scope.lot_id, req_id),
        ).fetchall()
        synced = 0
        for row in latest:
            cursor = conn.execute(
                "UPDATE deviation_rows_v11 SET requirement_revision=? WHERE project_id=? AND lot_id=? "
                "AND row_id=? AND revision=? AND requirement_revision=?",
                (new_revision, scope.project_id, scope.lot_id, row["row_id"], row["revision"], old_revision),
            )
            synced += max(0, int(cursor.rowcount or 0))
        return synced

    @staticmethod
    def _mark_deviation_stale(conn, scope: Scope) -> int:
        latest = conn.execute(
            "SELECT h.row_id,h.req_id,h.requirement_revision,h.needs_sync FROM deviation_rows_v11 h "
            "JOIN (SELECT row_id,MAX(revision) AS revision FROM deviation_rows_v11 "
            "WHERE project_id=? AND lot_id=? GROUP BY row_id) x "
            "ON x.row_id=h.row_id AND x.revision=h.revision "
            "WHERE h.project_id=? AND h.lot_id=? AND h.req_id IS NOT NULL",
            (scope.project_id, scope.lot_id, scope.project_id, scope.lot_id),
        ).fetchall()
        stale = 0
        for row in latest:
            current = conn.execute(
                "SELECT revision FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=? "
                "AND is_current=1 LIMIT 1",
                (scope.project_id, scope.lot_id, row["req_id"]),
            ).fetchone()
            if current is None or int(current["revision"]) != int(row["requirement_revision"] or 0):
                if not row["needs_sync"]:
                    conn.execute(
                        "UPDATE deviation_rows_v11 SET needs_sync=1 WHERE project_id=? AND lot_id=? "
                        "AND row_id=? AND revision=(SELECT MAX(revision) FROM deviation_rows_v11 "
                        "WHERE project_id=? AND lot_id=? AND row_id=?)",
                        (scope.project_id, scope.lot_id, row["row_id"], scope.project_id, scope.lot_id, row["row_id"]),
                    )
                stale += 1
        return stale

    @staticmethod
    def _timeline(conn, scope: Scope, baseline_revision: int | None = None) -> dict[str, Any]:
        if baseline_revision is None:
            row = conn.execute(
                "SELECT * FROM lot_workbench_state WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id),
            ).fetchone()
            baseline_revision = int(row["baseline_revision"]) if row is not None else 0
        row = _TenderViewPatchMixin._timeline_source_row(conn, scope, baseline_revision)
        if row is None:
            return _clean_timeline_data({})
        manual = json_load(row["manual_json"], {})
        raw = {}
        for field in _TIMELINE_FIELDS:
            value = manual.get(field, row[f"extracted_{field}"])
            if field in {"clarification_deadline", "bid_deadline"} and value:
                from core.storage.db import parse_utc

                value = parse_utc(value)
            raw[field] = value
        raw["source_quotes"] = json_load(row["source_quotes_json"], [])
        raw["conflicts"] = json_load(row["conflicts_json"], [])
        raw["manual_fields"] = [key for key in _TIMELINE_FIELDS if key in manual]
        return _clean_timeline_data(raw)

    def _require_human_mutation(self, scope: Scope, actor: ActorContext) -> None:
        if actor.actor_type != "human" or actor.request_id == "mcp":
            raise ScopeDeniedError("只有人工操作者可以调整招标条款", field="actor")
        self.core.access.authorize(actor, scope, "lot.mutate")

    def _append_requirement_revision(
        self,
        conn,
        scope: Scope,
        row,
        *,
        domain: str,
        chapter_id: str | None = None,
        chapter_path: str | None = None,
        actor: ActorContext,
        extra_body: dict[str, Any] | None = None,
        column_updates: dict[str, Any] | None = None,
    ) -> int:
        revision = int(row["revision"]) + 1
        body = json_load(row["body_json"], {}) or {}
        body["requirement_domain"] = domain
        if extra_body:
            body.update(extra_body)
        if chapter_id is not None:
            body["chapter_id"] = chapter_id
        if chapter_path is not None:
            body["chapter_path"] = chapter_path
            body["section_path"] = chapter_path
        values = dict(row)
        values.update(
            revision=revision,
            is_current=1,
            requirement_domain=domain,
            body_json=json_dump(body),
            operator=actor.operator,
            created_at=iso(),
        )
        for col, val in (column_updates or {}).items():
            if col in {"requirement_level", "domain_needs_review"}:
                values[col] = val
        values["source_quote"] = row["source_quote"]
        if chapter_id is not None:
            values["chapter_id"] = chapter_id
        if chapter_path is not None:
            values["chapter_path"] = chapter_path
        conn.execute(
            "UPDATE v11_requirements SET is_current=0 WHERE project_id=? AND lot_id=? AND req_id=? AND revision=?",
            (scope.project_id, scope.lot_id, row["req_id"], row["revision"]),
        )
        columns = list(values)
        conn.execute(
            f"INSERT INTO v11_requirements({','.join(columns)}) VALUES({','.join('?' for _ in columns)})",
            tuple(values[item] for item in columns),
        )
        locator = conn.execute(
            "SELECT locator_json FROM tender_requirement_locators WHERE project_id=? AND lot_id=? "
            "AND req_id=? AND revision=?",
            (scope.project_id, scope.lot_id, row["req_id"], row["revision"]),
        ).fetchone()
        if locator is not None:
            conn.execute(
                "INSERT INTO tender_requirement_locators(project_id,lot_id,req_id,revision,locator_json) "
                "VALUES(?,?,?,?,?) ON CONFLICT(project_id,lot_id,req_id,revision) DO UPDATE SET "
                "locator_json=excluded.locator_json",
                (scope.project_id, scope.lot_id, row["req_id"], revision, locator["locator_json"]),
            )
        return revision

    def patch_chapters(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        self._require_human_mutation(scope, actor)
        request = body.model_dump(mode="json")
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "tender.chapters", body.operation_key, request)
            if previous:
                return previous
            state = self.repo.state(conn, scope)
            if int(state["baseline_revision"]) != body.expected_baseline_revision:
                raise StaleRevisionError(
                    "招标基线已更新，请刷新后重试", details={"current_revision": int(state["baseline_revision"])}
                )
            if not body.changes:
                raise InvalidInputError("至少需要一个章节调整", field="changes")
            seen: set[tuple[str, int, str]] = set()
            updated_requirements = 0
            updated_deviation_rows = 0
            for change in body.changes:
                key = (change.source_doc_id, change.source_version, change.chapter_id)
                if key in seen:
                    raise InvalidInputError("章节调整不能重复", field="changes")
                seen.add(key)
                row = conn.execute(
                    "SELECT * FROM tender_chapter_map WHERE project_id=? AND lot_id=? "
                    "AND source_doc_id=? AND source_version=? AND chapter_id=?",
                    (scope.project_id, scope.lot_id, change.source_doc_id, change.source_version, change.chapter_id),
                ).fetchone()
                if row is None:
                    raise NotFoundError("章节不存在", field="chapter_id")
                if int(row["revision"]) != change.expected_revision:
                    raise StaleRevisionError(
                        "章节分类已更新，请刷新后重试", details={"current_revision": int(row["revision"])}
                    )
                classification = change.classification
                conn.execute(
                    "UPDATE tender_chapter_map SET classification=?,classification_source='human',revision=revision+1 "
                    "WHERE project_id=? AND lot_id=? AND source_doc_id=? AND source_version=? AND chapter_id=?",
                    (
                        classification,
                        scope.project_id,
                        scope.lot_id,
                        change.source_doc_id,
                        change.source_version,
                        change.chapter_id,
                    ),
                )
                domain = "technical" if classification == "technical_core" else "commercial"
                chapter_ids = {change.chapter_id}
                pending = {change.chapter_id}
                chapter_rows = conn.execute(
                    "SELECT chapter_id,parent_id FROM tender_chapter_map WHERE project_id=? AND lot_id=? "
                    "AND source_doc_id=? AND source_version=?",
                    (scope.project_id, scope.lot_id, change.source_doc_id, change.source_version),
                ).fetchall()
                while pending:
                    parent = pending.pop()
                    for row in chapter_rows:
                        if row["parent_id"] == parent and row["chapter_id"] not in chapter_ids:
                            chapter_ids.add(row["chapter_id"])
                            pending.add(row["chapter_id"])
                placeholders = ",".join("?" for _ in chapter_ids)
                req_rows = conn.execute(
                    "SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 "
                    f"AND source_doc_id=? AND source_version=? AND chapter_id IN ({placeholders})",
                    (scope.project_id, scope.lot_id, change.source_doc_id, change.source_version, *chapter_ids),
                ).fetchall()
                for requirement in req_rows:
                    new_revision = self._append_requirement_revision(
                        conn,
                        scope,
                        requirement,
                        domain=domain,
                        chapter_id=requirement["chapter_id"],
                        chapter_path=requirement["chapter_path"],
                        actor=actor,
                    )
                    self._sync_deviation_requirement_revision(
                        conn, scope, str(requirement["req_id"]), int(requirement["revision"]), new_revision
                    )
                    updated_requirements += 1
                dev = conn.execute(
                    "UPDATE deviation_rows_v11 SET domain=? WHERE project_id=? AND lot_id=? AND req_id IN "
                    "(SELECT req_id FROM v11_requirements WHERE project_id=? AND lot_id=? "
                    f"AND is_current=1 AND source_doc_id=? AND source_version=? "
                    f"AND chapter_id IN ({placeholders}))",
                    (
                        domain,
                        scope.project_id,
                        scope.lot_id,
                        scope.project_id,
                        scope.lot_id,
                        change.source_doc_id,
                        change.source_version,
                        *chapter_ids,
                    ),
                )
                updated_deviation_rows += max(0, dev.rowcount)
                conn.execute(
                    "UPDATE deviation_current SET domain=? WHERE project_id=? AND lot_id=? AND row_id IN "
                    "(SELECT row_id FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND req_id IN "
                    "(SELECT req_id FROM v11_requirements WHERE project_id=? AND lot_id=? "
                    f"AND is_current=1 AND source_doc_id=? AND source_version=? "
                    f"AND chapter_id IN ({placeholders})))",
                    (
                        domain,
                        scope.project_id,
                        scope.lot_id,
                        scope.project_id,
                        scope.lot_id,
                        scope.project_id,
                        scope.lot_id,
                        change.source_doc_id,
                        change.source_version,
                        *chapter_ids,
                    ),
                )
            conflicts: list[dict[str, Any]] = []
            for current in conn.execute(
                "SELECT * FROM deviation_current WHERE project_id=? AND lot_id=? AND is_deleted=0",
                (scope.project_id, scope.lot_id),
            ).fetchall():
                history = conn.execute(
                    "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? AND revision=?",
                    (scope.project_id, scope.lot_id, current["row_id"], current["current_revision"]),
                ).fetchone()
                if history is None:
                    continue
                body = json_load(history["body_json"], {}) or {}
                refs = body.get("requirement_refs") or []
                req_ids = [str(ref.get("req_id")) for ref in refs if isinstance(ref, dict) and ref.get("req_id")]
                if history["req_id"]:
                    req_ids.append(str(history["req_id"]))
                req_ids = list(dict.fromkeys(req_ids))
                if len(req_ids) < 2:
                    continue
                placeholders = ",".join("?" for _ in req_ids)
                domains = [
                    row["requirement_domain"]
                    for row in conn.execute(
                        f"SELECT requirement_domain FROM v11_requirements WHERE project_id=? AND lot_id=? "
                        f"AND is_current=1 AND req_id IN ({placeholders})",
                        (scope.project_id, scope.lot_id, *req_ids),
                    )
                ]
                if len(set(domains)) > 1:
                    conflicts.append(
                        {
                            "row_id": current["row_id"],
                            "domain": current["domain"],
                            "related_req_ids": req_ids,
                            "domains": domains,
                        }
                    )
            if conflicts:
                first = conflicts[0]
                raise InvalidStateError(
                    "合并偏离行关联条款跨技术/商务域，请先解除合并或统一领域",
                    code="DEVIATION_DOMAIN_CONFLICT",
                    details={**first, "conflicts": conflicts},
                )
            baseline = self.repo.bump(conn, scope, "baseline_revision")
            _rollover_open_warnings(conn, scope, int(state["baseline_revision"]), int(baseline))
            deviation_revision = self.repo.bump(conn, scope, "deviation_revision")
            result = {
                "baseline_revision": int(baseline),
                "deviation_revision": int(deviation_revision),
                "updated_requirements": updated_requirements,
                "updated_deviation_rows": updated_deviation_rows,
            }
            self.repo.remember(conn, scope, actor, "tender.chapters", request["operation_key"], request, result)
            return result

    @staticmethod
    def _deviation_patch_stats(conn, scope: Scope, req_id: str) -> tuple[list[str], int]:
        rows = conn.execute(
            "SELECT h.row_id,h.req_id,h.requirement_revision,h.needs_sync,r.revision AS cur_rev FROM deviation_rows_v11 h "
            "JOIN (SELECT row_id,MAX(revision) AS rev FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? GROUP BY row_id) x "
            "ON x.row_id=h.row_id AND x.rev=h.revision LEFT JOIN v11_requirements r ON r.project_id=h.project_id "
            "AND r.lot_id=h.lot_id AND r.req_id=h.req_id AND r.is_current=1 WHERE h.project_id=? AND h.lot_id=?",
            (scope.project_id, scope.lot_id, scope.project_id, scope.lot_id),
        ).fetchall()
        affected = [str(r["row_id"]) for r in rows if r["req_id"] is not None and str(r["req_id"]) == req_id]
        stale = 0
        for r in rows:
            req_rev = int(r["cur_rev"] if r["cur_rev"] is not None else r["requirement_revision"])
            stale += int(int(r["needs_sync"] or 0) == 1 or req_rev != int(r["requirement_revision"] or 0))
        return sorted(set(affected)), stale

    def patch_requirement(self, scope: Scope, actor: ActorContext, req_id: str, body) -> dict[str, Any]:
        self._require_human_mutation(scope, actor)

        def _bget(name: str, default: Any = None) -> Any:
            return body.get(name, default) if isinstance(body, Mapping) else getattr(body, name, default)

        raw_field = _bget("field")
        field_in = raw_field if raw_field is not None else "requirement_domain"
        value_in = _bget("value") if raw_field is not None else _bget("requirement_domain")
        reason_in = _bget("reason") if raw_field is not None else (_bget("reason") or "调整条款领域")
        field_name, norm_value, reason = normalize_requirement_patch(field_in, value_in, reason_in)
        op_key = str(_bget("operation_key") or new_id("PATCH"))
        expected_base, expected_rev = _bget("expected_baseline_revision"), _bget("expected_revision")
        raw_request = body.model_dump(mode="json") if hasattr(body, "model_dump") else dict(body)
        request = {**raw_request, "operation_key": op_key}
        lot_suggestion: dict[str, Any] | None = None
        locked_deviation_rows: list[str] = []
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "tender.requirement", op_key, request)
            if previous:
                return previous
            state = self.repo.state(conn, scope)
            if expected_base is not None and int(state["baseline_revision"]) != int(expected_base):
                raise StaleRevisionError(
                    "招标基线已更新，请刷新后重试", details={"current_revision": int(state["baseline_revision"])}
                )
            row = conn.execute(
                "SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=? AND is_current=1",
                (scope.project_id, scope.lot_id, req_id),
            ).fetchone()
            if row is None:
                raise NotFoundError("条款不存在", field="req_id")
            if expected_rev is not None and int(row["revision"]) != int(expected_rev):
                raise StaleRevisionError("条款已更新，请刷新后重试", details={"current_revision": int(row["revision"])})
            old_body = json_load(row["body_json"], {}) or {}
            domain = str(row["requirement_domain"] or "technical")
            if field_name in _DOMAIN_PATCH_FIELDS:
                before_val, domain = domain, str(norm_value)
            elif field_name == "scope_excluded":
                before_val = bool(old_body.get("scope_excluded", False))
            elif field_name == "parent_title":
                before_val = old_body.get("parent_title")
            elif field_name == "lot_id":
                prior = old_body.get("lot_suggestion")
                prior_target = prior.get("suggested_lot_id") if isinstance(prior, dict) else None
                before_val = str(prior_target or old_body.get("lot_id") or row["lot_id"])
            else:
                before_val = str(row["requirement_level"])
            if (
                field_name == "lot_id"
                and norm_value != scope.lot_id
                and not conn.execute(
                    "SELECT 1 FROM lots WHERE project_id=? AND lot_id=?", (scope.project_id, norm_value)
                ).fetchone()
            ):
                raise InvalidInputError("目标标段不存在，禁止跨项目或无效标段指定", field="value")
            if field_name == "lot_id":
                lot_suggestion = {
                    "suggested_lot_id": str(norm_value),
                    "lot_id": str(norm_value),
                    "current_lot_id": scope.lot_id,
                    "applied": False,
                    "migrated": False,
                    "status": "suggestion",
                    "reason": reason,
                    "message": "仅记录标段归属建议，条款仍保留在当前标段，未执行跨标段写入",
                }
            warnings = requirement_patch_warnings(
                field_name,
                norm_value,
                level=str(row["requirement_level"]),
                marker=row["original_marker"],
                quote=row["source_quote"],
            )
            changed, updated_deviation_rows = before_val != norm_value, 0
            substantive = field_name in _SUBSTANTIVE_REQUIREMENT_PATCH_FIELDS
            if changed:
                extra_body: dict[str, Any] = {"classification": domain} if field_name in _DOMAIN_PATCH_FIELDS else {}
                column_updates: dict[str, Any] = {}
                if field_name in _DOMAIN_PATCH_FIELDS:
                    column_updates["domain_needs_review"] = 0
                elif field_name == "scope_excluded":
                    extra_body.update(scope_excluded=norm_value, scope_excluded_reason=reason)
                elif field_name == "parent_title":
                    extra_body[field_name] = norm_value
                elif field_name == "lot_id":
                    extra_body["lot_suggestion"] = lot_suggestion
                elif field_name == "requirement_level":
                    column_updates["requirement_level"] = norm_value
                history = list(old_body.get("manual_corrections") or [])[-49:]
                history.append(
                    {
                        "field": field_name,
                        "before": before_val,
                        "after": norm_value,
                        "reason": reason,
                        "operator": actor.operator,
                        "created_at": iso(),
                    }
                )
                extra_body["manual_corrections"] = history
                revision = self._append_requirement_revision(
                    conn,
                    scope,
                    row,
                    domain=domain,
                    chapter_id=row["chapter_id"],
                    chapter_path=row["chapter_path"],
                    actor=actor,
                    extra_body=extra_body,
                    column_updates=column_updates,
                )
                if field_name in _DOMAIN_PATCH_FIELDS:
                    deviation_service = getattr(getattr(self.core, "workbench", None), "deviations", None)
                    if deviation_service is None:
                        from core.services.workbench.deviation import DeviationService

                        deviation_service = DeviationService(self.core)
                    sync_info = deviation_service.sync_requirement_domain_conn(
                        conn,
                        scope,
                        actor,
                        req_id,
                        domain=domain,
                        requirement_revision=revision,
                        needs_sync=substantive,
                    )
                    if sync_info.get("updated"):
                        updated_deviation_rows = 1
                    elif sync_info.get("skipped_reason") == "human_locked" and sync_info.get("row_id"):
                        locked_deviation_rows.append(str(sync_info["row_id"]))
                if not substantive and field_name not in _DOMAIN_PATCH_FIELDS:
                    updated_deviation_rows += self._sync_deviation_requirement_revision(
                        conn, scope, req_id, int(row["revision"]), revision
                    )
                self._mark_deviation_stale(conn, scope)
                baseline = self.repo.bump(conn, scope, "baseline_revision")
                _rollover_open_warnings(conn, scope, int(state["baseline_revision"]), int(baseline))
                deviation_revision = self.repo.bump(conn, scope, "deviation_revision")
            else:
                revision, baseline = int(row["revision"]), int(state["baseline_revision"])
                deviation_revision = int(state["deviation_revision"])
            new_row = conn.execute(
                "SELECT source_quote,requirement_level FROM v11_requirements "
                "WHERE project_id=? AND lot_id=? AND req_id=? AND revision=?",
                (scope.project_id, scope.lot_id, req_id, revision),
            ).fetchone()
            kept_quote = str(new_row["source_quote"]) if new_row is not None else ""
            final_level = str(new_row["requirement_level"]) if new_row is not None else str(row["requirement_level"])
            final_warnings = (
                requirement_patch_warnings(
                    field_name, norm_value, level=final_level, marker=row["original_marker"], quote=kept_quote
                )
                or warnings
            )
            affected_ids, stale_count = self._deviation_patch_stats(conn, scope, req_id)
            if substantive and changed and stale_count > 0:
                final_warnings = [
                    *final_warnings,
                    {
                        "code": "DEVIATION_RECHECK_REQUIRED",
                        "severity": "warning",
                        "message": "已修改实质要求字段，关联偏离行已标记待同步，请重新核验应答后再导出",
                    },
                ]
            result = {
                "req_id": req_id,
                "field": field_name,
                "before": {field_name: before_val},
                "after": {field_name: norm_value},
                "revision": int(revision),
                _QUOTE_KEY: bool(new_row is not None and kept_quote == str(row["source_quote"])),
                "affected_deviation_rows": len(affected_ids),
                "affected_deviation_row_ids": affected_ids,
                "stale_count": stale_count,
                "warnings": final_warnings,
                "reason": reason,
                "baseline_revision": int(baseline),
                "deviation_revision": int(deviation_revision),
                "updated_requirements": 1 if changed else 0,
                "updated_deviation_rows": updated_deviation_rows,
                "locked_deviation_rows": locked_deviation_rows,
            }
            if lot_suggestion is not None:
                result["lot_suggestion"] = lot_suggestion
            self.repo.remember(conn, scope, actor, "tender.requirement", op_key, request, result)
            return result

    def patch_timeline(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        request = body.model_dump(mode="json")
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "tender.timeline", body.operation_key, request)
            if previous:
                return previous
            state = self.repo.state(conn, scope)
            if int(state["baseline_revision"]) != body.expected_baseline_revision:
                raise StaleRevisionError(
                    "招标基线已更新，请刷新后重试", details={"current_revision": int(state["baseline_revision"])}
                )
            row = conn.execute(
                "SELECT * FROM tender_timelines WHERE project_id=? AND lot_id=? AND baseline_revision=?",
                (scope.project_id, scope.lot_id, body.expected_baseline_revision),
            ).fetchone()
            if row is None:
                self._inherit_timeline(
                    conn, scope, actor, body.expected_baseline_revision - 1, body.expected_baseline_revision
                )
                row = conn.execute(
                    "SELECT * FROM tender_timelines WHERE project_id=? AND lot_id=? AND baseline_revision=?",
                    (scope.project_id, scope.lot_id, body.expected_baseline_revision),
                ).fetchone()
            if row is None:
                conn.execute(
                    """INSERT INTO tender_timelines(project_id,lot_id,baseline_revision,manual_json,
                           source_quotes_json,conflicts_json,operator,created_at)
                       VALUES(?,?,?,'{}','[]','[]',?,?)""",
                    (scope.project_id, scope.lot_id, body.expected_baseline_revision, actor.operator, iso()),
                )
                row = conn.execute(
                    "SELECT * FROM tender_timelines WHERE project_id=? AND lot_id=? AND baseline_revision=?",
                    (scope.project_id, scope.lot_id, body.expected_baseline_revision),
                ).fetchone()
            manual = json_load(row["manual_json"], {})
            changed = body.changes.model_dump(mode="json", exclude_unset=True)
            if set(changed) & set(body.clear_overrides):
                raise InvalidInputError("同一字段不能同时写入和清除覆盖", field="clear_overrides")
            if not changed and not body.clear_overrides:
                raise InvalidInputError("至少需要修改或清除一个时间线字段", field="changes")
            for field in body.clear_overrides:
                manual.pop(field, None)
            for field, value in changed.items():
                if value is None:
                    manual[field] = None
                elif field in {"clarification_deadline", "bid_deadline"}:
                    manual[field] = value.isoformat().replace("+00:00", "Z") if hasattr(value, "isoformat") else value
                else:
                    manual[field] = value
            conn.execute(
                "UPDATE tender_timelines SET manual_json=?,operator=?,created_at=? "
                "WHERE project_id=? AND lot_id=? AND baseline_revision=?",
                (
                    json_dump(manual),
                    actor.operator,
                    iso(),
                    scope.project_id,
                    scope.lot_id,
                    body.expected_baseline_revision,
                ),
            )
            if {"bid_deadline", "clarification_deadline"} & set(changed) or {
                "bid_deadline",
                "clarification_deadline",
            } & set(body.clear_overrides):
                effective_bid = manual.get("bid_deadline", row["extracted_bid_deadline"])
                conn.execute(
                    "UPDATE lot_workbench_state SET deadline_at=?,deadline_revision=deadline_revision+1,updated_at=? "
                    "WHERE project_id=? AND lot_id=?",
                    (effective_bid, iso(), scope.project_id, scope.lot_id),
                )
            result = {
                "baseline_revision": int(state["baseline_revision"]),
                "timeline": self._timeline(conn, scope, int(state["baseline_revision"])),
            }
            self.repo.remember(conn, scope, actor, "tender.timeline", body.operation_key, request, result, None)
            return result

    def view(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        level: str | None = None,
        change: str | None = None,
        domain: str = "all",
        q: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        if domain not in {"all", "technical", "commercial"}:
            raise InvalidInputError("条款领域不合法", field="domain")
        if level in {"", "all"}:
            level = None
        with self.repo.open(scope, actor) as (_paths, conn, _repo):
            state = self.repo.state(conn, scope)
            sql = "SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1"
            params: list[Any] = [scope.project_id, scope.lot_id]
            if level:
                if level not in LEVELS:
                    raise InvalidInputError("条款档位不合法", field="level")
                sql += " AND requirement_level=?"
                params.append(level)
            if change:
                sql += " AND change_kind=?"
                params.append(change)
            if domain != "all":
                sql += " AND requirement_domain=?"
                params.append(domain)
            sql += " ORDER BY COALESCE(source_order, 2147483647), req_id"
            all_rows = conn.execute(
                "SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            domain_counts = {
                "all": len(all_rows),
                "technical": sum(1 for row in all_rows if row["requirement_domain"] == "technical"),
                "commercial": sum(1 for row in all_rows if row["requirement_domain"] == "commercial"),
            }
            items = [_requirement(row) for row in conn.execute(sql, tuple(params))]
            keyword = (q or "").strip().casefold()
            if keyword:
                items = [
                    item
                    for item in items
                    if keyword
                    in " ".join(
                        str(item.get(key) or "")
                        for key in (
                            "req_id",
                            "title",
                            "source_quote",
                            "clause_label",
                            "section_path",
                            "chapter_path",
                            "product_group",
                            "material_kind",
                        )
                    ).casefold()
                ]
            from core.services.workbench.pagination import paginate

            page, next_cursor = paginate(items, cursor, limit, lambda item: item["req_id"])
            chapter_map = []
            requirement_counts = {
                row["chapter_id"]: int(row["n"])
                for row in conn.execute(
                    "SELECT chapter_id,COUNT(*) AS n FROM v11_requirements "
                    "WHERE project_id=? AND lot_id=? AND is_current=1 AND chapter_id IS NOT NULL "
                    "GROUP BY chapter_id",
                    (scope.project_id, scope.lot_id),
                )
            }
            for row in conn.execute(
                "SELECT c.*,s.sha256 FROM tender_chapter_map c JOIN sources s "
                "ON s.project_id=c.project_id AND s.lot_id=c.lot_id AND s.source_doc_id=c.source_doc_id "
                "AND s.version=c.source_version WHERE c.project_id=? AND c.lot_id=? "
                "ORDER BY c.source_version DESC,c.ordinal_start,c.chapter_id",
                (scope.project_id, scope.lot_id),
            ):
                chapter_map.append(
                    {
                        "chapter_id": row["chapter_id"],
                        "parent_id": row["parent_id"],
                        "chapter_path": row["path"],
                        "source_ref": {
                            "source_doc_id": row["source_doc_id"],
                            "version": int(row["source_version"]),
                            "sha256": row["sha256"],
                        },
                        "classification": row["classification"],
                        "revision": int(row["revision"]),
                        "template_anchors": json_load(row["template_anchors_json"], []),
                        "extraction_state": (
                            "skipped"
                            if row["classification"] == "template_skip"
                            and requirement_counts.get(row["chapter_id"], 0) == 0
                            else "extracted"
                            if requirement_counts.get(row["chapter_id"], 0) > 0
                            else "needs_review"
                        ),
                    }
                )
            sources = [
                {
                    "source_ref": {
                        "source_doc_id": row["source_doc_id"],
                        "version": int(row["version"]),
                        "sha256": row["sha256"],
                    },
                    "kind": row["source_kind"],
                    "display_name": row["origin_label"],
                    "preview": None,
                    "sanitization_notice": json_load(row["ext_json"], {}).get("sanitization_notice"),
                }
                for row in conn.execute(
                    "SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_kind IN ('procurement','addendum') "
                    "AND ingest_state!='needs_manual_review' ORDER BY created_at",
                    (scope.project_id, scope.lot_id),
                )
            ]
            for item in sources:
                row = conn.execute(
                    "SELECT p.preview_id,p.page_count FROM document_previews p "
                    "WHERE p.project_id=? AND p.lot_id=? AND p.source_doc_id=?",
                    (scope.project_id, scope.lot_id, item["source_ref"]["source_doc_id"]),
                ).fetchone()
                if row:
                    item["preview"] = {
                        "preview_id": row["preview_id"],
                        "source_ref": item["source_ref"],
                        "artifact_id": None,
                        "content_url": f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/workbench/previews/{row['preview_id']}/content",
                        "page_count": int(row["page_count"]),
                    }
            generation_mode = "legacy"
            for source in conn.execute(
                "SELECT ext_json FROM sources WHERE project_id=? AND lot_id=? AND source_kind IN ('procurement','addendum') "
                "ORDER BY created_at DESC LIMIT 1",
                (scope.project_id, scope.lot_id),
            ):
                generation_mode = json_load(source["ext_json"], {}).get("generation_mode", "legacy")
            anomaly_items = []
            for row in conn.execute(
                "SELECT * FROM tender_intake_anomalies WHERE project_id=? AND lot_id=? "
                "AND resolved_at IS NULL ORDER BY created_at, anomaly_id",
                (scope.project_id, scope.lot_id),
            ).fetchall():
                item = dict(row)
                item.pop("project_id", None)
                item.pop("org_id", None)
                item.pop("lot_id", None)
                item["evidence"] = json_load(item.pop("evidence_json", "{}"), {})
                item["recommended_action"] = json_load(item.pop("recommended_action_json", "{}"), {})
                anomaly_items.append(item)
            warning_items = [
                dict(row)
                for row in conn.execute(
                    "SELECT warning_id,warning_kind,reason_code,page_or_section,unit_ref,detail_message,source_doc_id,state "
                    "FROM tender_extraction_warnings WHERE project_id=? AND lot_id=? AND state='open'",
                    (scope.project_id, scope.lot_id),
                ).fetchall()
            ]
            return {
                "baseline_revision": int(state["baseline_revision"]),
                "groups": _levels(items),
                "items": page,
                "sources": sources,
                "next_cursor": next_cursor,
                "timeline": self._timeline(conn, scope, int(state["baseline_revision"])),
                "generation_mode": generation_mode,
                "domain_counts": domain_counts,
                "chapter_map": chapter_map,
                "anomalies": anomaly_items,
                "coverage_summary": compute_coverage_summary(chapter_map, anomaly_items, warning_items),
            }
