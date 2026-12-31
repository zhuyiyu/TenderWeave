"""Dual-mode bid review, finding dispositions and export (R-09)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from core.errors import InvalidInputError, InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.services.core import CoreService
from core.services.settings import DEFAULT_CONTEXT_WINDOW
from core.services.workbench.artifacts import V11Artifacts, build_docx
from core.services.workbench.repository import (
    StaleRevisionError, WorkbenchRepository, iso, json_dump, json_load, new_id,
)

_CARD_KINDS = ("disqualify", "score_risk", "consistency_gap", "verified")


def _row_value(row, key, default=None):
    try:
        return row[key]
    except (KeyError, IndexError, ValueError):
        return default


def _as_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        value = json_load(raw, {})
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


_NUMBER_UNIT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(Tbps|Gbps|Mbps|小时|年|个月|天|%|台|套)")


def _numbers(text: str) -> list[tuple[float, str]]:
    return [(float(match.group(1)), match.group(2)) for match in _NUMBER_UNIT_RE.finditer(text or "")]


def _normalize_unverified_scope(raw: Any) -> list[dict[str, Any]]:
    """Coerce historical/in-flight unverified items to the public contract.

    Older failed slices wrote a char-range dict into ``anchor``.  That is not
    an ``Anchor`` and must never break the report GET.  Unknown extra keys are
    dropped; invalid nested objects are reduced to None.
    """
    from core.contracts.workbench import Anchor, SourceRef
    from core.contracts.workbench_documents import UnverifiedScopeV12

    result: list[dict[str, Any]] = []
    for index, item in enumerate(raw if isinstance(raw, list) else []):
        if not isinstance(item, dict):
            continue
        clean: dict[str, Any] = {
            "scope_key": str(item.get("scope_key") or f"unverified:{index + 1}"),
            "label": str(item.get("label") or "未核验范围"),
            "reason_code": str(item.get("reason_code") or "UNVERIFIED"),
        }
        for key in ("chapter_path", "image_key", "action"):
            value = item.get(key)
            if isinstance(value, str) and value:
                clean[key] = value
        try:
            raw_page = item.get("page")
            page = int(str(raw_page)) if raw_page is not None else None
        except (TypeError, ValueError):
            page = None
        if page is not None and page >= 1:
            clean["page"] = page
        pages: list[int] = []
        raw_pages = item.get("unverified_pages")
        values = raw_pages if isinstance(raw_pages, (list, tuple, set)) else [raw_pages]
        for value in values:
            try:
                page_value = int(str(value))
            except (TypeError, ValueError):
                continue
            if page_value >= 1 and page_value not in pages:
                pages.append(page_value)
        clean["unverified_pages"] = pages
        source_ref = item.get("source_ref")
        if isinstance(source_ref, dict):
            try:
                clean["source_ref"] = SourceRef.model_validate(source_ref).model_dump(mode="json")
            except Exception:
                pass
        anchor = item.get("anchor")
        if isinstance(anchor, dict):
            try:
                clean["anchor"] = Anchor.model_validate(anchor).model_dump(mode="json")
            except Exception:
                pass
        try:
            result.append(UnverifiedScopeV12.model_validate(clean).model_dump(mode="json"))
        except Exception:
            # Guarantee a serializable minimal item even for corrupt legacy rows.
            result.append({"scope_key": clean["scope_key"], "label": clean["label"],
                           "reason_code": clean["reason_code"], "unverified_pages": pages})
    return result


def _project_visual_evidence(state_json: Any) -> dict[str, Any]:
    state = state_json if isinstance(state_json, dict) else {}
    raw = state.get("embedded_image_extracts")
    entries: list[Any] = []
    if isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, dict):
                entries.append({**value, "image_id": value.get("image_id") or str(key)})
    elif isinstance(raw, list):
        entries = [item for item in raw if isinstance(item, dict)]
    evidence: list[dict[str, Any]] = []
    for entry in entries:
        image_id = str(entry.get("image_id") or entry.get("id") or "").strip()
        if not image_id:
            continue
        fields: list[dict[str, Any]] = []
        for field in entry.get("fields") if isinstance(entry.get("fields"), list) else []:
            if not isinstance(field, dict):
                continue
            safe_field = {key: field.get(key) for key in
                          ("check", "readability", "verdict", "observed", "bbox")
                          if key in field and key != "bbox"}
            if isinstance(field.get("bbox"), list) and all(
                    isinstance(item, (int, float)) for item in field["bbox"][:8]):
                safe_field["bbox"] = [float(item) for item in field["bbox"][:8]]
            fields.append(safe_field)
        seal = entry.get("has_official_seal")
        has_seal = seal if isinstance(seal, bool) else None
        image_index = entry.get("image_index")
        try:
            image_index = int(image_index) if image_index is not None else None
        except (TypeError, ValueError):
            image_index = None
        evidence.append({
            "image_id": image_id,
            "document_kind": str(entry.get("document_kind") or "embedded_image")[:80],
            "summary_text": str(entry.get("summary_text") or "")[:4000],
            "issuer_entity": (str(entry.get("issuer_entity"))[:200]
                              if entry.get("issuer_entity") is not None else None),
            "has_official_seal": has_seal,
            "seal_text": (str(entry.get("seal_text"))[:200]
                          if entry.get("seal_text") is not None else None),
            "issue_date": (str(entry.get("issue_date"))[:80]
                           if entry.get("issue_date") is not None else None),
            "readability": str(entry.get("readability") or "clear")[:20],
            "fields": fields,
            "section_path": (str(entry.get("section_path"))[:300]
                             if entry.get("section_path") is not None else None),
            "image_index": image_index,
            "source_name": (str(entry.get("source_name"))[:200]
                            if entry.get("source_name") is not None else None),
        })
    try:
        detected = max(0, int(state.get("embedded_images_detected") or 0))
    except (TypeError, ValueError):
        detected = 0
    if "embedded_images_detected" not in state and evidence:
        detected = len(evidence)
    plan = state.get("visual_plan") if isinstance(state.get("visual_plan"), dict) else {}
    reason = plan.get("reason_code") if isinstance(plan, dict) else None
    authorized = bool(plan.get("authorized")) if isinstance(plan, dict) else False
    disabled_reason = (str(reason)[:120] if reason and detected > 0 and not authorized else None)
    return {"visual_evidence": evidence, "embedded_images_detected": detected,
            "visual_disabled_reason": disabled_reason}


class ReviewService:
    def __init__(self, core: CoreService) -> None:
        self.core = core
        self.repo = WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))
        self.artifacts = V11Artifacts(core)

    @staticmethod
    def _validate_body(scope: Scope, body) -> None:
        if body.mode == "technical":
            if not any(item.role == "technical" for item in body.inputs):
                raise InvalidInputError("技术标自检需要技术稿", field="inputs")
        else:
            roles = {item.role for item in body.inputs}
            if "assembled" not in roles and not {"business", "technical"} <= roles:
                raise InvalidInputError("全本总检需要整本标书或商务与技术两件", field="inputs")
            if "tender" in roles and body.expected_baseline_revision is not None:
                raise InvalidInputError("上传招标文件时不能同时提交旧基线", field="expected_baseline_revision")
        if (not body.standalone_quick and body.expected_baseline_revision is None
                and not any(item.role == "tender" for item in body.inputs)):
            raise InvalidStateError("当前操作缺少需要的招标资料", code="BASELINE_REQUIRED",
                                    details={"href": f"/projects/{scope.project_id}/lots/{scope.lot_id}/tender"})

    def create_run(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        self._validate_body(scope, body)
        request = body.model_dump(mode="json")
        with self.repo.open(scope, actor) as (_paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "review.run", body.operation_key, request)
            if previous:
                return previous
            state = self.repo.state(conn, scope)
            if not body.standalone_quick and body.expected_baseline_revision is not None and \
                    body.expected_baseline_revision != int(state["baseline_revision"]):
                raise StaleRevisionError("招标基线已更新，请刷新后重试",
                                         details={"current_revision": int(state["baseline_revision"])})
            report_id = new_id("RPT")
            findings = self._findings(conn, scope, body)
            counts = {kind: sum(1 for item in findings if item["kind"] == kind) for kind in _CARD_KINDS}
            counts["verified"] = 0
            cards = [
                {"kind": "disqualify", "count": counts["disqualify"], "total": None, "estimated_points": None},
                {"kind": "score_risk", "count": counts["score_risk"], "total": None, "estimated_points": None},
                {"kind": "consistency_gap", "count": counts["consistency_gap"], "total": None, "estimated_points": None},
                {"kind": "verified", "count": counts["verified"], "total": None, "estimated_points": None},
            ]
            conn.execute(
                """INSERT INTO compliance_runs(
                       project_id,lot_id,report_id,revision,mode,baseline_revision,
                       compliance_redlines_locked,standalone_quick,input_refs_json,cards_json,
                       unchecked_count,unchecked_scope_json,state,operator,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, report_id, 1, body.mode,
                 int(state["baseline_revision"]) if not body.standalone_quick else None,
                 1, 1 if body.standalone_quick else 0, json_dump(request["inputs"]),
                 json_dump(cards), 1, json_dump([{"scope_key": "legacy_static_review",
                                                   "label": "旧体检入口仅完成静态检查，语义与视觉证据未核验",
                                                   "reason_code": "LEGACY_STATIC_ONLY"}]),
                 "completed", actor.operator, iso(), iso()),
            )
            for finding in findings:
                conn.execute(
                    """INSERT INTO compliance_findings(
                           project_id,lot_id,report_id,report_revision,finding_id,finding_revision,
                           kind,title,reason,next_step,tender_anchors_json,bid_anchors_json,
                           disposition,actions_json,technical_json)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, report_id, 1, finding["finding_id"], 1,
                     finding["kind"], finding["title"], finding["reason"], finding["next_step"],
                     json_dump(finding.get("tender_anchors", [])), json_dump(finding.get("bid_anchors", [])),
                     "open", json_dump(finding.get("actions", [])),
                     json_dump(finding.get("technical_detail", {}))),
                )
            receipt = self.repo.create_task(
                conn, scope, actor, kind="bid_review", zone_id="check:review",
                operation_key=body.operation_key, subject=("report", report_id),
                result={"report_id": report_id, "revision": 1},
            )
            self.repo.remember(conn, scope, actor, "review.run", body.operation_key, request, receipt, receipt["task_id"])
            return receipt

    @staticmethod
    def _findings(conn, scope: Scope, body) -> list[dict[str, Any]]:
        findings = []
        requirements = conn.execute(
            "SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 ORDER BY req_id",
            (scope.project_id, scope.lot_id),
        ).fetchall()
        for requirement in requirements:
            level = requirement["requirement_level"]
            if level == "star_disqualify" and (not requirement["source_quote"] or not requirement["body_json"]):
                findings.append({
                    "finding_id": new_id("FND"), "kind": "disqualify", "level": level,
                    "title": f"★ {requirement['req_id']} 缺少可核原文或证明材料",
                    "reason": "该条款属于废标实质项，但当前没有可核原文锚点，无法确认是否满足。",
                    "next_step": "补全招标原文定位并核对投标响应与证明材料。",
                    "technical_detail": {"rule": "DISQUALIFY_ANCHOR_MISSING"},
                })
            elif level in {"triangle_key", "scoring"}:
                findings.append({
                    "finding_id": new_id("FND"), "kind": "score_risk", "level": level,
                    "title": f"{requirement['req_id']} 需要人工核对响应与证据",
                    "reason": "该条款属于重点或评分项，当前系统仅完成静态检查，尚未确认全部证据闭环。",
                    "next_step": "对照招标原文检查参数、证明页与正文表述是否一致。",
                    "technical_detail": {"rule": "SCORING_EVIDENCE_REVIEW"},
                })
        role_texts: dict[str, str] = {}
        role_anchors: dict[str, dict[str, Any]] = {}
        for review_input in body.inputs:
            if review_input.source_ref is None:
                continue
            source_id = review_input.source_ref.source_doc_id
            units = conn.execute(
                "SELECT raw_text FROM source_units WHERE project_id=? AND lot_id=? AND source_doc_id=? ORDER BY ordinal",
                (scope.project_id, scope.lot_id, source_id),
            ).fetchall()
            text = "\n".join(row["raw_text"] for row in units)
            role_texts[review_input.role] = text
            preview = conn.execute(
                "SELECT preview_id FROM document_previews WHERE project_id=? AND lot_id=? AND source_doc_id=?",
                (scope.project_id, scope.lot_id, source_id),
            ).fetchone()
            source_anchor = ({
                "preview_id": preview["preview_id"], "page": None, "method": "unlocated",
                "rects": [], "source_quote": text[:500], "hint": "上传体检件",
            } if preview else None)
            if source_anchor:
                role_anchors[review_input.role] = source_anchor
            if "【待补充" in text or "【待填写" in text:
                findings.append({
                    "finding_id": new_id("FND"), "kind": "consistency_gap",
                    "title": "待检稿件仍有未补全占位",
                    "reason": "上传稿件正文包含待补充或待填写占位，正式交标前必须补齐。",
                    "next_step": "回到对应章节补齐材料并重新体检。",
                    "bid_anchors": [source_anchor] if source_anchor else [],
                    "technical_detail": {"rule": "UNRESOLVED_PLACEHOLDER"},
                })
            if "★" in text and ("未提供" in text or "不满足" in text):
                findings.append({
                    "finding_id": new_id("FND"), "kind": "disqualify", "level": "star_disqualify",
                    "title": "★ 条款存在否定响应",
                    "reason": "标书中出现与 ★ 条款相关的未提供或不满足表述。",
                    "next_step": "核对 ★ 条款原文并补齐证明材料。",
                    "tender_anchors": [source_anchor] if source_anchor else [],
                    "technical_detail": {"rule": "STAR_NEGATIVE"},
                })
            if "投标文件" in text and "目录" not in text and review_input.role == "assembled":
                findings.append({
                    "finding_id": new_id("FND"), "kind": "consistency_gap",
                    "title": "整本标书缺少目录",
                    "reason": "全本总检未识别到目录结构，建议补齐。",
                    "next_step": "生成目录后重新体检。",
                    "bid_anchors": [source_anchor] if source_anchor else [],
                    "technical_detail": {"rule": "TOC_MISSING"},
                })
        tender_text = role_texts.get("tender", "")
        bid_text = "\n".join(text for role, text in role_texts.items() if role != "tender")
        tender_numbers = _numbers(tender_text)
        bid_numbers = _numbers(bid_text)
        for tender_value, unit in tender_numbers:
            if unit not in {"Tbps", "Gbps", "Mbps", "%"}:
                continue
            matching_bid = [value for value, bid_unit in bid_numbers if bid_unit == unit]
            if matching_bid and max(matching_bid) < tender_value:
                findings.append({
                    "finding_id": new_id("FND"), "kind": "disqualify", "level": "star_disqualify",
                    "title": f"★ 指标低于招标门槛：{max(matching_bid):g}{unit} < {tender_value:g}{unit}",
                    "reason": "待检标书中的关键指标低于招标文件 ★ 门槛，存在废标风险。",
                    "next_step": "核对 ★ 条款并补齐满足门槛的真实证明材料。",
                    "tender_anchors": [role_anchors["tender"]] if role_anchors.get("tender") else [],
                    "bid_anchors": [role_anchors[role] for role in role_anchors if role != "tender"][:3],
                    "technical_detail": {"rule": "STAR_PARAMETER_BELOW_THRESHOLD"},
                })
                break
        hour_values = sorted({value for value, unit in _numbers(bid_text) if unit == "小时"})
        if len(hour_values) > 1:
            findings.append({
                "finding_id": new_id("FND"), "kind": "consistency_gap",
                "title": "售后/备件时限前后不一致",
                "reason": f"同一份标书中出现不同的时间承诺：{hour_values} 小时。",
                "next_step": "统一售后响应、备件到达等时限口径后重新体检。",
                "bid_anchors": [role_anchors[role] for role in role_anchors if role != "tender"][:3],
                "technical_detail": {"rule": "CROSS_DOC_NUMERIC_CONFLICT"},
            })
        for module in conn.execute(
            """SELECT m.module_id,r.title,r.blocks_index_json FROM document_modules m
               JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id
                 AND r.module_id=m.module_id AND r.revision=m.current_revision
               WHERE m.project_id=? AND m.lot_id=? AND m.state!='ready'""",
            (scope.project_id, scope.lot_id),
        ):
            findings.append({
                "finding_id": new_id("FND"), "kind": "consistency_gap",
                "title": f"章节《{module['title']}》尚未完成",
                "reason": "当前章节仍处于待补充或待同步状态，合稿中会以占位提示出现。",
                "next_step": "打开对应章节补齐内容后重新合并。",
                "technical_detail": {"rule": "MODULE_PLACEHOLDER"},
            })
        return findings

    @staticmethod
    def _legacy_input_refs(raw: Any) -> list[dict[str, Any]]:
        """Project V12 target records into the frozen V1.1 ReviewInput shape."""
        role_map = {
            "tender": "tender", "technical": "technical", "business": "business",
            "commercial": "business", "assembled": "assembled", "combined": "assembled",
            "commitment_letter": "technical", "scan_evidence": "technical",
        }
        projected: list[dict[str, Any]] = []
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            role = role_map.get(str(item.get("role") or ""))
            if role is None:
                continue
            source_ref = item.get("source_ref")
            assembly = item.get("assembly")
            if not isinstance(source_ref, dict):
                source_ref = None
            else:
                source_ref = {
                    key: source_ref[key] for key in ("source_doc_id", "version", "sha256")
                    if key in source_ref
                }
                if set(source_ref) != {"source_doc_id", "version", "sha256"}:
                    source_ref = None
            if not isinstance(assembly, dict):
                assembly = None
            elif role != "technical":
                # The legacy contract only allows assembly on technical.
                # A combined assembly is therefore projected as technical,
                # while non-technical assembly records are safely skipped.
                if role == "assembled":
                    role = "technical"
                else:
                    assembly = None
            if source_ref is not None:
                assembly = None
            if source_ref is None and assembly is None:
                continue
            projected.append({"role": role, "source_ref": source_ref, "assembly": assembly})
        return projected

    @staticmethod
    def _report(conn, scope: Scope, row) -> dict[str, Any]:
        findings = []
        for finding in conn.execute(
            "SELECT * FROM compliance_findings WHERE project_id=? AND lot_id=? AND report_id=? AND report_revision=? "
            "ORDER BY CASE kind WHEN 'disqualify' THEN 0 WHEN 'score_risk' THEN 1 WHEN 'consistency_gap' THEN 2 ELSE 3 END, finding_id",
            (scope.project_id, scope.lot_id, row["report_id"], row["revision"]),
        ):
            if finding["kind"] == "verified":
                # The V1.1 detail contract intentionally excludes pass items;
                # V12 exposes them through the new review-runs endpoint.
                continue
            findings.append({
                "finding_id": finding["finding_id"], "revision": int(finding["finding_revision"]),
                "kind": finding["kind"], "title": finding["title"], "reason": finding["reason"],
                "next_step": finding["next_step"],
                "tender_anchors": json_load(finding["tender_anchors_json"], []),
                "bid_anchors": json_load(finding["bid_anchors_json"], []),
                "disposition": finding["disposition"],
                "actions": json_load(finding["actions_json"], []),
                "technical_detail": json_load(finding["technical_json"], {}),
            })
        return {
            "report_id": row["report_id"], "revision": int(row["revision"]), "mode": row["mode"],
            "baseline_revision": int(row["baseline_revision"]) if row["baseline_revision"] is not None else None,
            "input_refs": ReviewService._legacy_input_refs(json_load(row["input_refs_json"], [])),
            "cards": json_load(row["cards_json"], []),
            "unchecked_count": int(row["unchecked_count"]), "findings": findings,
            "items": [], "created_at": row["created_at"], "next_cursor": None,
        }

    def get_run(self, scope: Scope, actor: ActorContext, report_id: str,
                cursor: str | None = None, limit: int = 50) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            row = conn.execute(
                "SELECT * FROM compliance_runs WHERE project_id=? AND lot_id=? AND report_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, report_id),
            ).fetchone()
            if row is None:
                raise NotFoundError("体检报告不存在", field="report_id")
            report = self._report(conn, scope, row)
            from core.services.workbench.pagination import paginate
            page, next_cursor = paginate(report["findings"], cursor, limit,
                                        lambda item: item["finding_id"])
            report["findings"] = page
            report["next_cursor"] = next_cursor
            return report

    def list_runs(self, scope: Scope, actor: ActorContext, *, mode: str | None = None,
                  limit: int = 50, cursor: str | None = None) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            sql = "SELECT * FROM compliance_runs WHERE project_id=? AND lot_id=?"
            params: list[Any] = [scope.project_id, scope.lot_id]
            if mode:
                sql += " AND mode=?"
                params.append(mode)
            sql += " ORDER BY created_at DESC"
            rows = conn.execute(sql, tuple(params)).fetchall()
            items = [{"report_id": row["report_id"], "revision": int(row["revision"]),
                      "mode": row["mode"], "created_at": row["created_at"],
                      "cards": json_load(row["cards_json"], [])} for row in rows]
            from core.services.workbench.pagination import paginate
            page, next_cursor = paginate(items, cursor, limit, lambda item: item["report_id"])
            return {"items": page, "next_cursor": next_cursor}

    def disposition(self, scope: Scope, actor: ActorContext, report_id: str,
                    finding_id: str, body) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            report = conn.execute(
                "SELECT * FROM compliance_runs WHERE project_id=? AND lot_id=? AND report_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, report_id),
            ).fetchone()
            if report is None:
                raise NotFoundError("体检报告不存在", field="report_id")
            if int(report["revision"]) != body.expected_report_revision:
                raise StaleRevisionError("体检报告已更新，请刷新后重试",
                                         details={"current_revision": int(report["revision"])})
            finding = conn.execute(
                "SELECT * FROM compliance_findings WHERE project_id=? AND lot_id=? AND report_id=? "
                "AND finding_id=? ORDER BY finding_revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, report_id, finding_id),
            ).fetchone()
            if finding is None:
                raise NotFoundError("体检发现不存在", field="finding_id")
            if int(finding["finding_revision"]) != body.expected_revision:
                raise StaleRevisionError("发现项已更新，请刷新后重试",
                                         details={"current_revision": int(finding["finding_revision"])})
            revision = int(finding["finding_revision"]) + 1
            conn.execute(
                """INSERT INTO compliance_findings(
                       project_id,lot_id,report_id,report_revision,finding_id,finding_revision,
                       kind,title,reason,next_step,tender_anchors_json,bid_anchors_json,
                       disposition,actions_json,technical_json)
                   SELECT project_id,lot_id,report_id,report_revision,finding_id,?,kind,title,reason,next_step,
                          tender_anchors_json,bid_anchors_json,?,actions_json,technical_json
                   FROM compliance_findings WHERE project_id=? AND lot_id=? AND report_id=? AND finding_id=? AND finding_revision=?""",
                (revision, body.action, scope.project_id, scope.lot_id, report_id, finding_id,
                 int(finding["finding_revision"])),
            )
            return {**self._report(conn, scope, report)["findings"][0], "disposition": body.action}

    def export(self, scope: Scope, actor: ActorContext, report_id: str, body) -> dict[str, Any]:
        request = body.model_dump(mode="json")
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "review.export", body.operation_key, request, strict=False)
            if previous:
                return previous
            report = conn.execute(
                "SELECT * FROM compliance_runs WHERE project_id=? AND lot_id=? AND report_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, report_id),
            ).fetchone()
            if report is None:
                raise NotFoundError("体检报告不存在", field="report_id")
            if int(report["revision"]) != body.expected_revision:
                raise StaleRevisionError("体检报告已更新，请刷新后重试",
                                         details={"current_revision": int(report["revision"])})
            data = self._report(conn, scope, report)
            blocks = []
            for finding in data["findings"]:
                blocks.extend([
                    {"block_id": new_id("BLK"), "kind": "heading", "text": finding["title"], "level": 2},
                    {"block_id": new_id("BLK"), "kind": "paragraph", "text": finding["reason"]},
                    {"block_id": new_id("BLK"), "kind": "paragraph", "text": f"下一步：{finding['next_step']}"},
                ])
            content = build_docx("标书体检整改清单", blocks)
            artifact = self.artifacts.persist(scope, actor, paths, conn, content, name="体检整改清单.docx")
            receipt = self.repo.create_task(
                conn, scope, actor, kind="review_export", zone_id="check:review",
                operation_key=body.operation_key, subject=("report", report_id),
                result={"report_id": report_id, "artifact_id": artifact["artifact_id"]},
            )
            self.repo.remember(conn, scope, actor, "review.export", body.operation_key, request, receipt, receipt["task_id"])
            return receipt

    @staticmethod
    def _finding_group(row) -> str:
        try:
            group = row["report_group"]
        except (KeyError, IndexError):
            group = None
        if group in {"disqualify", "score_risk", "format_privacy", "verified", "unverified"}:
            return str(group)
        kind = str(row["kind"])
        return "disqualify" if kind == "disqualify" else (
            "score_risk" if kind == "score_risk" else "format_privacy")

    def _latest_findings(self, conn, scope: Scope, report_id: str, revision: int) -> list[Any]:
        return conn.execute(
            """SELECT * FROM compliance_findings WHERE project_id=? AND lot_id=? AND report_id=?
               AND report_revision=? AND finding_revision=(
                 SELECT MAX(f2.finding_revision) FROM compliance_findings f2
                 WHERE f2.project_id=compliance_findings.project_id AND f2.lot_id=compliance_findings.lot_id
                   AND f2.report_id=compliance_findings.report_id AND f2.report_revision=compliance_findings.report_revision
                   AND f2.finding_id=compliance_findings.finding_id)
               ORDER BY CASE kind WHEN 'disqualify' THEN 0 WHEN 'score_risk' THEN 1 ELSE 2 END,
                        sort_rank, source_ordinal, finding_id""",
            (scope.project_id, scope.lot_id, report_id, revision),
        ).fetchall()

    @staticmethod
    def _redact_review_text(value: str) -> str:
        import re
        text = str(value or "")
        text = re.sub(r"(?:[A-Za-z]:\\|/home/|/Users/)[^\s，。；;]+", "[本机路径已脱敏]", text)
        text = re.sub(r"\\[^\s]+", "[网络路径已脱敏]", text)
        return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)

    def export_review_checklist(self, scope: Scope, actor: ActorContext, report_id: str, body) -> dict[str, Any]:
        import io
        import json
        from typing import cast
        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill
        request = body.model_dump(mode="json") if hasattr(body, "model_dump") else dict(body)
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "review.checklist_export",
                                            body.operation_key, request)
            if previous:
                return previous
            report = conn.execute(
                "SELECT * FROM compliance_runs WHERE project_id=? AND lot_id=? AND report_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, report_id),
            ).fetchone()
            if report is None:
                raise NotFoundError("体检报告不存在", field="report_id")
            if int(report["revision"]) != int(body.expected_report_revision):
                raise StaleRevisionError("体检报告已更新，请刷新后重试",
                                         details={"current_revision": int(report["revision"])})
            findings = self._latest_findings(conn, scope, report_id, int(report["revision"]))
            groups = ["disqualify", "score_risk", "format_privacy", "verified", "unverified"]
            grouped: dict[str, list[Any]] = {group: [] for group in groups}
            for finding in findings:
                grouped[self._finding_group(finding)].append(finding)
            unverified_scope = (json_load(_row_value(report, "unverified_scope_json"), [])
                                or json_load(_row_value(report, "unchecked_scope_json"), []) or [])
            unverified_scope = _normalize_unverified_scope(unverified_scope)
            for index, item in enumerate(unverified_scope):
                if not isinstance(item, dict):
                    continue
                anchor_json = []
                if item.get("anchor"):
                    anchor_json.append(item["anchor"])
                pages = item.get("unverified_pages") or []
                page_note = f"（未核验页：{'、'.join(str(page) for page in pages)}）" if pages else ""
                grouped["unverified"].append({
                    "finding_id": f"UNVERIFIED-{index + 1}",
                    "title": str(item.get("label") or "未核验范围"),
                    "reason": str(item.get("reason_code") or "UNVERIFIED") + page_note,
                    "next_step": str(item.get("action") or "人工核对原件后补充核验。"),
                    "bid_anchors_json": json.dumps(anchor_json, ensure_ascii=False),
                    "tender_anchors_json": "[]",
                    "evidence_refs_json": "[]",
                })
            display = {
                "disqualify": "废标红线", "score_risk": "评分扣分风险",
                "format_privacy": "格式与隐私硬伤", "verified": "已核验通过",
                "unverified": "未核验范围",
            }

            def _checklist_extra(finding) -> tuple[str, str]:
                import json
                anchors = []
                for key in ("tender_anchors_json", "bid_anchors_json", "evidence_refs_json"):
                    try:
                        value = json.loads(_row_value(finding, key) or "[]")
                    except (KeyError, TypeError, ValueError):
                        value = []
                    if isinstance(value, list):
                        anchors.extend(item for item in value if isinstance(item, dict))
                quotes = list(dict.fromkeys(
                    str(item.get("source_quote") or "").strip()
                    for item in anchors if str(item.get("source_quote") or "").strip()))
                locations = []
                for item in anchors:
                    preview_id = str(item.get("preview_id") or "").strip()
                    page = item.get("page")
                    if preview_id:
                        locations.append(f"{preview_id} 第{page}页" if page is not None
                                         else preview_id)
                quote_text = "\n".join(quotes)[:64_000]
                return quote_text, "；".join(dict.fromkeys(locations))[:2_000]
            if body.format == "docx":
                from docx import Document
                from docx.enum.section import WD_SECTION
                from docx.oxml import OxmlElement
                from docx.oxml.ns import qn
                document = Document()
                document.add_heading("标书体检整改清单", level=1)
                for index, group in enumerate(groups):
                    if index:
                        document.add_section(WD_SECTION.NEW_PAGE)
                    document.add_heading(f"{display[group]}（{len(grouped[group])}）", level=1)
                    table = document.add_table(rows=1, cols=8)
                    table.style = "Table Grid"
                    headers = ["序号", "检查编号", "标题", "原因", "原文摘录",
                               "定位锚点", "整改建议", "复核"]
                    for cell_index, value in enumerate(headers):
                        table.rows[0].cells[cell_index].text = value
                    tr_pr = table.rows[0]._tr.get_or_add_trPr()
                    if tr_pr.find(qn("w:tblHeader")) is None:
                        tr_pr.append(OxmlElement("w:tblHeader"))
                    for row_index, finding in enumerate(grouped[group], start=1):
                        cells = table.add_row().cells
                        quote_text, location_text = _checklist_extra(finding)
                        values = [str(row_index), str(finding["finding_id"]),
                                  self._redact_review_text(finding["title"]),
                                  self._redact_review_text(finding["reason"]),
                                  self._redact_review_text(quote_text),
                                  self._redact_review_text(location_text),
                                  self._redact_review_text(finding["next_step"]), "☐"]
                        for cell_index, value in enumerate(values):
                            cells[cell_index].text = value
                from core.services.workbench.artifacts import serialize_generated_docx
                content = serialize_generated_docx(document)
                name = "标书体检整改清单.docx"
            else:
                workbook = openpyxl.Workbook()
                workbook.remove(cast(Any, workbook.active))
                for group in groups:
                    sheet = workbook.create_sheet(display[group])
                    headers = ["序号", "检查编号", "标题", "原因", "原文摘录",
                               "定位锚点", "整改建议", "复核"]
                    for column, value in enumerate(headers, start=1):
                        cell = sheet.cell(1, column, value)
                        cell.font = Font(bold=True)
                        cell.fill = PatternFill("solid", fgColor="E5E7EB")
                    sheet.freeze_panes = "A2"
                    row_offset = 2
                    for index, finding in enumerate(grouped[group], start=1):
                        quote_text, location_text = _checklist_extra(finding)
                        values = [str(index), str(finding["finding_id"]), self._redact_review_text(finding["title"]),
                                  self._redact_review_text(finding["reason"]),
                                  self._redact_review_text(quote_text),
                                  self._redact_review_text(location_text),
                                  self._redact_review_text(finding["next_step"]), "☐"]
                        chunks = [[str(value)[position:position + 32_000]
                                   for position in range(0, max(1, len(str(value))), 32_000)]
                                  for value in values]
                        for chunk_index in range(max(len(chunk) for chunk in chunks)):
                            segment = [chunk[chunk_index] if chunk_index < len(chunk) else ""
                                       for chunk in chunks]
                            if chunk_index:
                                segment[0] = ""
                            for column, value in enumerate(segment, start=1):
                                cell = sheet.cell(row_offset, column)
                                cell.value = value
                                cell.data_type = "s"
                                cell.quotePrefix = True
                                cell.number_format = "@"
                                cell.alignment = Alignment(wrap_text=True, vertical="top")
                            row_offset += 1
                    sheet.auto_filter.ref = f"A1:H{max(1, row_offset - 1)}"
                buffer = io.BytesIO()
                workbook.save(buffer)
                content = buffer.getvalue()
                name = "标书体检整改清单.xlsx"
            artifact = self.artifacts.persist(scope, actor, paths, conn, content, name=name)
            receipt = self.repo.create_task(
                conn, scope, actor, kind="review_checklist_export", zone_id="check:review",
                operation_key=body.operation_key, subject=("review", report_id),
                result={"artifact_id": artifact["artifact_id"], "report_id": report_id,
                        "report_revision": int(report["revision"]), "format": body.format},
            )
            self.repo.remember(conn, scope, actor, "review.checklist_export", body.operation_key,
                               request, receipt, receipt["task_id"])
            return receipt

    def sanitize_review_docx(self, scope: Scope, actor: ActorContext, report_id: str, body) -> dict[str, Any]:
        import hashlib
        from core.services.document.outline_state import read_registered_source_bytes
        request = body.model_dump(mode="json") if hasattr(body, "model_dump") else dict(body)
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "review.sanitize_docx",
                                            body.operation_key, request)
            if previous:
                return previous
            report = conn.execute(
                "SELECT * FROM compliance_runs WHERE project_id=? AND lot_id=? AND report_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, report_id),
            ).fetchone()
            if report is None:
                raise NotFoundError("体检报告不存在", field="report_id")
            if int(report["revision"]) != int(body.expected_report_revision):
                raise StaleRevisionError("体检报告已更新，请刷新后重试",
                                         details={"current_revision": int(report["revision"])})
            targets = json_load(report["target_files_json"], []) or []
            ref = body.source_ref
            expected_ref = ref.model_dump(mode="json")
            target = next((item for item in targets if isinstance(item, dict)
                           and item.get("source_ref") == expected_ref), None)
            if (target is None or target.get("role") not in {"technical", "commercial", "combined"}
                    or target.get("assembly") is not None
                    or self._project_target_source_kind(conn, scope, target) != "upload"):
                raise InvalidInputError("只能净化报告已固定的已上传投标 Word 文件", field="source_ref")
            display_name = str(target.get("display_name") or "")
            media_type = target.get("media_type")
            if (not display_name.lower().endswith((".docx", ".docm"))
                    or media_type not in {
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        "application/vnd.ms-word.document.macroEnabled.12",
                    }):
                raise InvalidInputError("仅支持 .docx/.docm 投标文件净化",
                                        code="DOCX_SANITIZE_UNSUPPORTED", field="source_ref")
            source_row = conn.execute(
                "SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=? AND version=?",
                (scope.project_id, scope.lot_id, ref.source_doc_id, ref.version),
            ).fetchone()
            if source_row is None or source_row["sha256"] != ref.sha256:
                from core.errors import SourceChangedError
                raise SourceChangedError("净化源文件已变化")
            try:
                original = read_registered_source_bytes(conn, paths, scope, ref.source_doc_id)
            except Exception:
                # Older completed review uploads stored only a basename.  The
                # receipt and original role were proven above; resolve that
                # basename only inside this lot's protected work directory.
                from pathlib import PurePath
                from core.storage.worldirs import read_work_bytes
                legacy_name = str(source_row["relative_path"] or "")
                if (not legacy_name or PurePath(legacy_name).name != legacy_name
                        or legacy_name in {".", ".."} or "\\" in legacy_name):
                    raise
                original = read_work_bytes(paths, scope.lot_id, legacy_name) or b""
                if original and hashlib.sha256(original).hexdigest() != ref.sha256:
                    from core.errors import SourceChangedError
                    raise SourceChangedError("净化源文件已变化") from None
            if not original:
                raise NotFoundError("净化源文件不可用", field="source_ref")
            from core.security.ooxml_document import sanitize_docx
            try:
                max_expanded_bytes = int(self.core.settings.hard_limits()["expanded_bytes"])
                data, sanitized_counts = sanitize_docx(
                    original, mode="review_copy", max_expanded_bytes=max_expanded_bytes)
                counts = {key: int(sanitized_counts.get(key, 0))
                          for key in ("comments", "revisions", "authors", "image_paths")}
                active_content_removed = int(sanitized_counts.get("active_content", 0))
                from core.services.workbench.review_graph import _text_from_ooxml
                before_visible, _ = _text_from_ooxml(original)
                after_visible, _ = _text_from_ooxml(data)
                if before_visible.strip() != after_visible.strip():
                    raise InvalidInputError("净化前后可见正文散列不一致，已拒绝发布",
                                            code="DOCX_SANITIZE_UNSUPPORTED", field="source_ref")
            except InvalidInputError:
                raise
            except Exception as exc:
                raise InvalidInputError("待净化 DOCX 结构无效", code="DOCX_SANITIZE_UNSUPPORTED",
                                        field="source_ref") from exc
            output_sha = hashlib.sha256(data).hexdigest()
            output_name = Path(display_name or "标书.docx").with_suffix(".docx").name
            artifact = self.artifacts.persist_bytes(
                scope, actor, paths, conn, data, name=f"净化副本-{output_name}",
                extension="docx",
                media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
            receipt = self.repo.create_task(
                conn, scope, actor, kind="review_docx_sanitize", zone_id="check:review",
                operation_key=body.operation_key, subject=("review", report_id),
                result={"artifact_id": artifact["artifact_id"], "report_id": report_id,
                        "report_revision": int(report["revision"]), "source_ref": ref.model_dump(mode="json"),
                        "output_sha256": output_sha, "sanitization_counts": counts,
                        "active_content_removed": active_content_removed},
            )
            self.repo.remember(conn, scope, actor, "review.sanitize_docx", body.operation_key,
                               request, receipt, receipt["task_id"])
            return receipt

    # ------------------------------------------------------------------
    # V1.2 slice 4: durable four-node review runs
    # ------------------------------------------------------------------
    @staticmethod
    def _proven_check_upload(conn, scope: Scope, ref: Any, *, role: str | None = None,
                             media_type: str | None = None) -> bool:
        """Prove that a source version came from a completed review upload.

        The source row alone is not trusted: an exact review_ingest receipt must
        bind the same project/lot, source_doc_id, version and SHA-256.  A
        caller-supplied source_ref or a client role can never grant sanitize
        permission by itself.
        """
        source = conn.execute(
            "SELECT source_kind,ext_json,sha256,origin_label FROM sources "
            "WHERE project_id=? AND lot_id=? AND source_doc_id=? AND version=?",
            (scope.project_id, scope.lot_id, ref.source_doc_id, ref.version),
        ).fetchone()
        if (source is None or source["source_kind"] in {"procurement", "addendum", "assembled"}
                or source["sha256"] != ref.sha256):
            return False
        from core.services.workbench.check_upload import review_upload_mime
        source_mime = review_upload_mime(str(source["origin_label"] or ""))
        if media_type is not None and (not source_mime or media_type != source_mime):
            return False
        raw_ext = source["ext_json"]
        ext = raw_ext if isinstance(raw_ext, dict) else json_load(raw_ext, {}) or {}
        if (not isinstance(ext, dict) or ext.get("origin") not in {None, "review_check_upload"}
                or ext.get("role") not in {"technical", "commercial", "combined"}
                or (role is not None and ext.get("role") != role)):
            return False
        receipts = conn.execute(
            "SELECT subject_id,result_json FROM workbench_tasks "
            "WHERE project_id=? AND lot_id=? AND kind='review_ingest' AND state='completed'",
            (scope.project_id, scope.lot_id),
        )
        for receipt in receipts:
            raw = receipt["result_json"]
            result = raw if isinstance(raw, dict) else json_load(raw, {})
            if not isinstance(result, dict):
                continue
            recorded = result.get("source_ref")
            if (isinstance(recorded, dict) and recorded.get("source_doc_id") == ref.source_doc_id
                    and type(recorded.get("version")) is int and recorded["version"] == ref.version
                    and recorded.get("sha256") == ref.sha256
                    and result.get("source_doc_id", ref.source_doc_id) == ref.source_doc_id
                    and result.get("role", ext["role"]) == ext["role"]
                    and result.get("media_type", source_mime) == source_mime
                    and receipt["subject_id"] in {None, ref.source_doc_id}):
                return True
        return False

    def _project_target_source_kind(self, conn, scope: Scope, item: dict[str, Any]) -> str:
        source_kind = str(item.get("source_kind") or "reference")
        if source_kind in {"tender", "assembled"}:
            return source_kind
        ref_value = item.get("source_ref")
        if not isinstance(ref_value, dict):
            return source_kind
        try:
            from core.contracts.workbench_documents import SourceRef
            ref = SourceRef.model_validate(ref_value)
        except Exception:
            return source_kind
        if source_kind in {"procurement", "addendum"} or item.get("role") == "tender":
            return "tender"
        if item.get("role") == "assembled":
            return "assembled"
        source = conn.execute(
            "SELECT source_kind,ext_json FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=? AND version=?",
            (scope.project_id, scope.lot_id, ref.source_doc_id, ref.version),
        ).fetchone()
        if source is not None and source["source_kind"] in {"procurement", "addendum"}:
            return "tender"
        if source is not None:
            ext = json_load(source["ext_json"], {}) or {}
            if isinstance(ext, dict) and ext.get("origin") == "tender_companion" and ext.get("role") == "tender":
                return "tender"
        if not self._proven_check_upload(conn, scope, ref, role=str(item.get("role") or ""),
                                         media_type=str(item.get("media_type") or "")):
            return "reference" if source_kind == "upload" else source_kind
        return "upload"

    def _build_target_files(self, paths, conn, scope: Scope, body) -> tuple[list[dict[str, Any]], str]:
        import hashlib
        from core.services.workbench.review_graph import _text_from_ooxml
        targets: list[dict[str, Any]] = []
        seen: set[tuple[str, int, str]] = set()
        roles = [item.role for item in body.inputs]
        if roles.count("tender") > 1:
            raise InvalidInputError("招标文件最多只能传入一份", field="inputs")
        for item in body.inputs:
            if item.source_ref is not None:
                ref = item.source_ref
                key = (ref.source_doc_id, ref.version, ref.sha256)
                if key in seen:
                    raise InvalidInputError("同一来源版本不能重复提交", field="inputs")
                seen.add(key)
                row = conn.execute(
                    "SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=? AND version=? LIMIT 1",
                    (scope.project_id, scope.lot_id, ref.source_doc_id, ref.version),
                ).fetchone()
                if row is None:
                    raise NotFoundError("体检输入来源不存在", field="inputs")
                if str(row["sha256"]) != ref.sha256:
                    raise InvalidInputError("体检输入版本摘要不一致", code="SOURCE_CHANGED")
                preview = conn.execute(
                    "SELECT preview_id,page_count FROM document_previews WHERE project_id=? AND lot_id=? "
                    "AND source_doc_id=? AND source_version=? ORDER BY created_at DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, ref.source_doc_id, ref.version),
                ).fetchone()
                units = conn.execute(
                    "SELECT raw_text FROM source_units WHERE project_id=? AND lot_id=? AND source_doc_id=? ORDER BY ordinal",
                    (scope.project_id, scope.lot_id, ref.source_doc_id),
                ).fetchall()
                text = "\n".join(str(unit["raw_text"]) for unit in units)
                clues = {"ooxml": False}
                original = None
                from core.services.document.outline_state import (
                    read_registered_source_bytes, registered_source_work_size)
                source_size = registered_source_work_size(conn, paths, scope, ref.source_doc_id)
                if source_size is not None and source_size > 64 * 1024 * 1024:
                    # Streaming-ingested large source: use persisted source_units text
                    # and never pull the full work blob into the review process.
                    display_suffix = str(row["origin_label"] or "").lower()
                    clues = {"ooxml": display_suffix.endswith((".docx", ".docm"))}
                else:
                    try:
                        original = read_registered_source_bytes(conn, paths, scope, ref.source_doc_id)
                    except Exception:
                        original = None
                    if original:
                        parsed_text, clues = _text_from_ooxml(original)
                        if parsed_text:
                            # One effective source only: OOXML accepted text, never
                            # source_units + OOXML concatenated together.
                            text = parsed_text
                display_name = str(row["origin_label"] or "")
                media_type = str(_row_value(row, "media_type") or "")
                if not media_type:
                    from core.services.workbench.check_upload import review_upload_mime
                    media_type = review_upload_mime(display_name)
                target = {
                    "role": item.role, "source_ref": ref.model_dump(mode="json"),
                    "display_name": display_name, "sha256": ref.sha256,
                    "media_type": media_type,
                    "source_kind": str(_row_value(row, "source_kind") or "reference"),
                    "preview_id": preview["preview_id"] if preview is not None else None,
                    "page_count": int(preview["page_count"]) if preview is not None else 0,
                    "text": text,
                    "clues": clues,
                }
                target["source_kind"] = self._project_target_source_kind(conn, scope, target)
                targets.append(target)
            elif item.assembly is not None:
                assembly = conn.execute(
                    "SELECT * FROM assembly_versions WHERE project_id=? AND lot_id=? AND assembly_id=? AND revision=? LIMIT 1",
                    (scope.project_id, scope.lot_id, item.assembly.assembly_id, item.assembly.revision),
                ).fetchone()
                if assembly is None:
                    raise NotFoundError("体检引用的合稿版本不存在", field="inputs")
                members = conn.execute(
                    "SELECT module_id,module_revision FROM assembly_version_members WHERE project_id=? AND lot_id=? "
                    "AND assembly_id=? AND revision=? ORDER BY ordinal",
                    (scope.project_id, scope.lot_id, item.assembly.assembly_id, item.assembly.revision),
                ).fetchall()
                blocks: list[str] = []
                for member in members:
                    editor = conn.execute(
                        "SELECT blocks_json FROM editor_documents WHERE project_id=? AND lot_id=? "
                        "AND target_kind='module' AND target_id=? AND revision=? LIMIT 1",
                        (scope.project_id, scope.lot_id, member["module_id"], member["module_revision"]),
                    ).fetchone()
                    if editor is not None:
                        for block in json_load(editor["blocks_json"], []) or []:
                            if isinstance(block, dict) and block.get("text"):
                                blocks.append(str(block["text"]))
                targets.append({
                    "role": item.role, "assembly": item.assembly.model_dump(mode="json"),
                    "display_name": f"合稿 {item.assembly.assembly_id}", "text": "\n".join(blocks),
                    "clues": {"ooxml": False}, "source_kind": "assembled",
                })
        digest = hashlib.sha256(json_dump([
            {key: value for key, value in target.items() if key not in {"text", "clues"}}
            for target in targets
        ]).encode("utf-8")).hexdigest()
        return targets, digest

    @staticmethod
    def _validate_v12_body(scope: Scope, body) -> None:
        roles = {item.role for item in body.inputs}
        if body.mode == "technical":
            if not ({"technical", "combined"} & roles):
                raise InvalidInputError("技术标自检需要技术标或商技合稿", field="inputs")
        else:
            if "combined" not in roles and not {"technical", "commercial"} <= roles:
                raise InvalidInputError("全本总检需要商技合稿或技术标加商务标", field="inputs")
        if "tender" in roles and body.expected_baseline_revision is not None:
            raise InvalidInputError("显式上传招标文件时不能同时提交旧基线", field="expected_baseline_revision")
        if "tender" in roles and not body.standalone_quick:
            raise InvalidInputError("显式上传的招标文件仅用于独立基线，请开启 standalone_quick", field="inputs")
        if (not body.standalone_quick and body.expected_baseline_revision is None
                and "tender" not in roles):
            raise InvalidStateError("当前操作缺少需要的招标资料", code="BASELINE_REQUIRED",
                                    details={"href": f"/projects/{scope.project_id}/lots/{scope.lot_id}/tender"})

    def create_run_v12(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        self._validate_v12_body(scope, body)
        request = body.model_dump(mode="json")
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "review.run.v12", body.operation_key, request)
            if previous:
                return previous
            state = self.repo.state(conn, scope)
            if not body.standalone_quick and body.expected_baseline_revision is not None and \
                    body.expected_baseline_revision != int(state["baseline_revision"]):
                raise StaleRevisionError("招标基线已更新，请刷新后重试",
                                         details={"current_revision": int(state["baseline_revision"])})
            targets, input_digest = self._build_target_files(_paths, conn, scope, body)
            report_id = new_id("RPT")
            cards = [
                {"kind": "disqualify", "count": 0, "total": None, "estimated_points": None},
                {"kind": "score_risk", "count": 0, "total": None, "estimated_points": None},
                {"kind": "consistency_gap", "count": 0, "total": None, "estimated_points": None},
                {"kind": "verified", "count": 0, "total": None, "estimated_points": None},
            ]
            from core.services.workbench.review_graph import REVIEW_STATE_VERSION, thread_id
            graph_thread = thread_id(scope, report_id)
            public_targets = [{key: value for key, value in target.items()
                               if key not in {"text", "clues"}} for target in targets]
            initial_state = {
                "schema_version": REVIEW_STATE_VERSION,
                "project_id": scope.project_id, "lot_id": scope.lot_id,
                "report_id": report_id, "report_revision": 1, "mode": body.mode,
                "baseline_revision": int(state["baseline_revision"]) if not body.standalone_quick else None,
                "input_digest": input_digest, "target_files": public_targets,
                "allow_rule_fallback": bool(body.allow_rule_fallback),
                "forensic_summary": [], "candidates": [], "scan_verdicts": [],
                "unresolved_ids": [], "retry_count": 0, "unverified_scope": [],
                "fallback_mode": "rule_only" if body.allow_rule_fallback else None,
                "invocation_ids": [], "graph_trace": [], "report": None,
                "task_id": None, "resume_requested": False, "_retried": False,
                "bypass_cache": bool(getattr(body, "bypass_cache", False)),
                "visual_strategy": getattr(body, "visual_strategy", None),
                "prompt_override_sha12": "",
            }
            conn.execute(
                """INSERT INTO compliance_runs(
                       project_id,lot_id,report_id,revision,mode,baseline_revision,
                       compliance_redlines_locked,standalone_quick,input_refs_json,cards_json,
                       unchecked_count,unchecked_scope_json,state,operator,created_at,updated_at,
                       graph_thread_id,graph_state_json,unverified_scope_json,target_files_json,fallback_mode)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, report_id, 1, body.mode,
                 int(state["baseline_revision"]) if not body.standalone_quick else None,
                 1, 1 if body.standalone_quick else 0, json_dump(public_targets), json_dump(cards),
                 0, "[]", "queued", actor.operator, iso(), iso(), graph_thread,
                 json_dump(initial_state), "[]", json_dump(public_targets),
                 "rule_only" if body.allow_rule_fallback else None),
            )
            all_text = "\n".join(str(target.get("text") or "") for target in targets)
            # V1.4 REQ-03: no 900K/256-slice hard rejection.  Keep the V1.3
            # 12,000-codepoint roots byte-identical for <=900K so existing
            # ``review_slice`` cache entries stay valid; larger bids grow the
            # root size within a 16K..32K band and split on paragraph breaks.
            slice_size = 12_000
            if len(all_text) > 900_000:
                try:
                    review_model = self.core.settings.resolve_workbench_model(
                        "bid_review", purpose="regular")
                    context_window = int(getattr(review_model, "context_window", 0)
                                         or DEFAULT_CONTEXT_WINDOW)
                except Exception:
                    context_window = DEFAULT_CONTEXT_WINDOW
                slice_size = min(32_000, max(16_000, int(context_window * 0.2)))
            slice_ranges: list[tuple[int, int]] = []
            start = 0
            total_chars = len(all_text)
            while start < total_chars:
                end = min(total_chars, start + slice_size)
                if end < total_chars and slice_size != 12_000:
                    boundary = all_text.rfind("\n", start + int(slice_size * 0.6), end)
                    if boundary > start:
                        end = boundary + 1
                slice_ranges.append((start, end))
                start = end
            total_slices = len(slice_ranges)
            slice_rows = [
                (scope.project_id, scope.lot_id, report_id, f"{report_id}:text:{ordinal:04d}",
                 ordinal, "text", "planned", 0, 0,
                 json_dump({"ordinal": ordinal, "start_cp": start_cp, "end_cp": end_cp,
                            "chars": end_cp - start_cp, "kind": "text"}), "[]", iso())
                for ordinal, (start_cp, end_cp) in enumerate(slice_ranges)
            ]
            slice_insert = """INSERT INTO review_run_slices(
                           project_id,lot_id,report_id,slice_key,ordinal,kind,state,attempt,
                           owner_epoch,descriptor_json,invocation_ids_json,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"""
            for batch_start in range(0, len(slice_rows), 100):
                for params in slice_rows[batch_start:batch_start + 100]:
                    conn.execute(slice_insert, params)
            coverage = {"completed_slices": 0, "total_slices": total_slices,
                        "covered_slices": 0,
                        "covered_chars": 0, "total_chars": len(all_text),
                        "visual_checked": 0, "visual_total": 0,
                        "reused_slices": 0, "evaluated_slices": 0}
            conn.execute(
                "UPDATE compliance_runs SET coverage_json=?,group_counts_json=?,coverage_state=NULL "
                "WHERE project_id=? AND lot_id=? AND report_id=? AND revision=1",
                (json_dump(coverage), json_dump({key: 0 for key in
                                                ("disqualify", "score_risk", "format_privacy",
                                                 "verified", "unverified")}),
                 scope.project_id, scope.lot_id, report_id),
            )
            receipt = self.repo.create_task(
                conn, scope, actor, kind="bid_review", zone_id=f"check:review:{report_id}",
                operation_key=body.operation_key, subject=("review", report_id),
                result={"report_id": report_id, "revision": 1}, state="queued",
            )
            initial_state["task_id"] = receipt["task_id"]
            conn.execute(
                "UPDATE compliance_runs SET graph_state_json=?,updated_at=? WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND revision=1",
                (json_dump(initial_state), iso(), scope.project_id, scope.lot_id, report_id),
            )
            receipt = {**receipt, "report_id": report_id}
            self.repo.remember(conn, scope, actor, "review.run.v12", body.operation_key, request,
                               receipt, receipt["task_id"])
            return receipt

    def resume_run_v12(self, scope: Scope, actor: ActorContext, report_id: str, body) -> dict[str, Any]:
        request = body.model_dump(mode="json")
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "review.resume.v12", body.operation_key, request)
            if previous:
                return previous
            report = conn.execute(
                "SELECT * FROM compliance_runs WHERE project_id=? AND lot_id=? AND report_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, report_id),
            ).fetchone()
            if report is None:
                raise NotFoundError("体检报告不存在", field="report_id")
            if int(report["revision"]) != body.expected_report_revision:
                raise StaleRevisionError("体检报告已更新，请刷新后重试",
                                         details={"current_revision": int(report["revision"])})
            task = conn.execute(
                "SELECT * FROM workbench_tasks WHERE project_id=? AND lot_id=? AND task_id=?",
                (scope.project_id, scope.lot_id, body.expected_task_id),
            ).fetchone()
            if task is None:
                raise NotFoundError("体检任务不存在", field="expected_task_id")
            incomplete_slices = conn.execute(
                "SELECT COUNT(*) FROM review_run_slices WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND state <> 'complete'",
                (scope.project_id, scope.lot_id, report_id),
            ).fetchone()[0]
            if (task["state"] != "failed"
                    and report["coverage_state"] != "partial"
                    and int(incomplete_slices or 0) == 0):
                raise InvalidInputError("仅失败或部分完成的体检任务可以续跑",
                                        code="REVIEW_NOT_RESUMABLE")
            graph_state = json_load(report["graph_state_json"], {}) or {}
            graph_state = {**graph_state, "task_id": None, "retry_count": int(graph_state.get("retry_count", 0)),
                           "resumed_from_node": graph_state.get("resumed_from_node"),
                           "resume_requested": True}
            revision = int(report["revision"]) + 1
            new_state = {**graph_state, "report_revision": revision}
            conn.execute(
                """INSERT INTO compliance_runs(
                       project_id,lot_id,report_id,revision,mode,baseline_revision,
                       compliance_redlines_locked,standalone_quick,input_refs_json,cards_json,
                       unchecked_count,unchecked_scope_json,state,operator,created_at,updated_at,
                       graph_thread_id,graph_state_json,unverified_scope_json,target_files_json,fallback_mode)
                   SELECT project_id,lot_id,report_id,?,mode,baseline_revision,compliance_redlines_locked,
                          standalone_quick,input_refs_json,cards_json,unchecked_count,unchecked_scope_json,
                          'queued',?,?,?,graph_thread_id,?,unverified_scope_json,target_files_json,fallback_mode
                   FROM compliance_runs WHERE project_id=? AND lot_id=? AND report_id=? AND revision=?""",
                (revision, actor.operator, iso(), iso(), json_dump(new_state),
                 scope.project_id, scope.lot_id, report_id, int(report["revision"])),
            )
            receipt = self.repo.create_task(
                conn, scope, actor, kind="bid_review", zone_id=f"check:review:{report_id}",
                operation_key=body.operation_key, subject=("review", report_id),
                result={"report_id": report_id, "revision": revision}, state="queued",
            )
            new_state["task_id"] = receipt["task_id"]
            conn.execute(
                "UPDATE compliance_runs SET graph_state_json=?,updated_at=? WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND revision=?",
                (json_dump(new_state), iso(), scope.project_id, scope.lot_id, report_id, revision),
            )
            receipt = {**receipt, "report_id": report_id}
            self.repo.remember(conn, scope, actor, "review.resume.v12", body.operation_key, request,
                               receipt, receipt["task_id"])
            return receipt

    def publish_v12(self, scope: Scope, actor: ActorContext, report_id: str, revision: int,
                    result: dict[str, Any], *, owner_epoch: int | None = None,
                    task_id: str | None = None) -> dict[str, Any]:
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            from core.storage.business import lock_workbench_state, read_workbench_task
            lock_workbench_state(conn, scope)
            if task_id:
                from core.services.workbench.review_graph import ReviewEpochLost
                task_row = read_workbench_task(conn, scope, task_id, lock=True)
                lease_ok = True
                if task_row is not None and task_row["lease_until"]:
                    from datetime import datetime as _dt
                    try:
                        lease_ok = _dt.fromisoformat(str(task_row["lease_until"]).replace("Z", "+00:00")) >= _dt.now().astimezone()
                    except ValueError:
                        lease_ok = False
                if (task_row is None or task_row["state"] != "running" or (owner_epoch is not None
                                          and int(task_row["owner_epoch"] or 0) != int(owner_epoch))
                        or not lease_ok or (owner_epoch is not None and not task_row["lease_until"])):
                    raise ReviewEpochLost("review publish lease epoch changed")
            report = conn.execute(
                "SELECT * FROM compliance_runs WHERE project_id=? AND lot_id=? AND report_id=? AND revision=?",
                (scope.project_id, scope.lot_id, report_id, revision),
            ).fetchone()
            if report is None:
                raise NotFoundError("体检报告不存在", field="report_id")
            if (report["baseline_revision"] is not None
                    and int(report["baseline_revision"]) != int(self.repo.state(conn, scope)["baseline_revision"])):
                raise StaleRevisionError("招标基线在体检期间已更新，请刷新后重试")
            existing = conn.execute(
                "SELECT COUNT(*) AS n FROM compliance_findings WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND report_revision=?",
                (scope.project_id, scope.lot_id, report_id, revision),
            ).fetchone()
            findings = result.get("findings") or []
            bilateral_required = bool(result.get("bilateral_required", False))
            if int(existing["n"]) == 0:
                for index, finding in enumerate(findings):
                    tender_anchors = finding.get("tender_anchors") or []
                    bid_anchors = finding.get("bid_anchors") or []
                    if finding.get("kind") == "verified" and (
                            not bid_anchors or (bilateral_required and not tender_anchors)):
                        finding = {**finding, "kind": "consistency_gap",
                                   "verification_state": "needs_verification"}
                    conn.execute(
                        """INSERT INTO compliance_findings(
                               project_id,lot_id,report_id,report_revision,finding_id,finding_revision,
                               kind,title,reason,next_step,tender_anchors_json,bid_anchors_json,
                               disposition,actions_json,technical_json,report_group,probe_code,
                               evidence_refs_json,sort_rank,source_ordinal)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (scope.project_id, scope.lot_id, report_id, revision,
                         finding.get("finding_id") or new_id("FND"), revision,
                         finding.get("kind") or "consistency_gap", finding.get("title") or "待核对",
                         finding.get("reason") or "", finding.get("next_step") or "核对原件并整改。",
                         json_dump(finding.get("tender_anchors") or []),
                         json_dump(finding.get("bid_anchors") or []), "open",
                         json_dump(finding.get("actions") or []),
                         json_dump({**(finding.get("technical_detail") or {}),
                                    "severity": finding.get("severity"),
                                    "verification_state": finding.get("verification_state"),
                                    "estimated_score_loss": finding.get("estimated_score_loss")}),
                         finding.get("report_group") or (
                             "disqualify" if finding.get("kind") == "disqualify" else
                             "score_risk" if finding.get("kind") == "score_risk" else
                             "verified" if finding.get("kind") == "verified" else "format_privacy"),
                         finding.get("probe_code"),
                         json_dump(finding.get("evidence_refs") or []),
                         int(finding.get("sort_rank") or 0), int(finding.get("source_ordinal") or index)),
                    )
            unverified = _normalize_unverified_scope(result.get("unverified_scope") or [])
            outstanding = {str(row["slice_key"]) for row in conn.execute(
                "SELECT slice_key FROM review_run_slices WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND state!='complete'", (scope.project_id, scope.lot_id, report_id))}
            previous_scope = _normalize_unverified_scope(json_load(report["unverified_scope_json"], []) or [])
            indexed = {item["scope_key"]: item for item in unverified}
            for previous in previous_scope:
                key = previous["scope_key"]
                if key in indexed:
                    current = indexed[key]
                    for field in ("anchor", "source_ref", "page", "unverified_pages", "action"):
                        if not current.get(field) and previous.get(field):
                            current[field] = previous[field]
                    if "字符 " in previous["label"] and "字符 " not in current["label"]:
                        current["label"] = previous["label"]
                elif key in outstanding:
                    unverified.append(previous)
            state_json = json_load(report["graph_state_json"], {}) or {}
            state_json.update({
                "forensic_summary": result.get("forensic_summary") or [],
                "scan_verdicts": result.get("scanned_contract_verdicts") or [],
                "unverified_scope": unverified,
                "graph_trace": result.get("graph_trace") or [],
                "invocation_ids": result.get("invocation_ids") or [],
                "resumed_from_node": result.get("resumed_from_node") or state_json.get("resumed_from_node"),
                "resume_requested": False,
                "report": None,
            })
            state_json["task_id"] = state_json.get("task_id")
            analysis_state = "rule_only" if result.get("fallback_mode") == "rule_only" else (
                "partial" if unverified else "full")
            slice_rows = conn.execute(
                "SELECT state,descriptor_json,result_json FROM review_run_slices "
                "WHERE project_id=? AND lot_id=? AND report_id=? ORDER BY ordinal",
                (scope.project_id, scope.lot_id, report_id),
            ).fetchall()
            completed_slices = sum(1 for row in slice_rows if row["state"] == "complete")
            reused_slices = sum(
                1 for row in slice_rows
                if row["state"] == "complete"
                and bool(_as_json_dict(row["result_json"]).get("_cache_hit"))
            )
            covered_chars = sum(int(_as_json_dict(row["descriptor_json"]).get("chars", 0) or 0)
                                for row in slice_rows if row["state"] == "complete")
            total_chars = sum(int(_as_json_dict(row["descriptor_json"]).get("chars", 0) or 0)
                              for row in slice_rows)
            coverage = {"completed_slices": completed_slices,
                        "total_slices": len(slice_rows),
                        "covered_slices": completed_slices,
                        "covered_chars": covered_chars, "total_chars": total_chars,
                        "visual_checked": int(result.get("visual_checked")
                                               or state_json.get("visual_checked", 0) or 0),
                        "visual_total": int(result.get("visual_total")
                                             or state_json.get("visual_total", 0) or 0),
                        "reused_slices": reused_slices,
                        "evaluated_slices": max(0, completed_slices - reused_slices)}
            coverage_state = ("full" if slice_rows and completed_slices == len(slice_rows)
                              and not unverified and not any(row["state"] != "complete" for row in slice_rows)
                              else "partial")
            group_counts = {key: 0 for key in ("disqualify", "score_risk", "format_privacy",
                                               "verified", "unverified")}
            for finding in findings:
                group = finding.get("report_group") or (
                    "disqualify" if finding.get("kind") == "disqualify" else
                    "score_risk" if finding.get("kind") == "score_risk" else
                    "verified" if finding.get("kind") == "verified" else "format_privacy")
                group_counts[group] = group_counts.get(group, 0) + 1
            group_counts["unverified"] = len(unverified)
            conn.execute(
                """UPDATE compliance_runs SET state='completed',cards_json=?,unchecked_count=?,unchecked_scope_json=?,
                       unverified_scope_json=?,graph_state_json=?,coverage_json=?,group_counts_json=?,
                       coverage_state=?,updated_at=?
                   WHERE project_id=? AND lot_id=? AND report_id=? AND revision=?""",
                (json_dump(result.get("cards") or []), len(unverified), json_dump(unverified),
                 json_dump(unverified), json_dump({**state_json, "analysis_state": analysis_state,
                                                   "coverage": coverage,
                                                   "visual_checked": coverage["visual_checked"],
                                                   "visual_total": coverage["visual_total"],
                                                   "graph_trace": result.get("graph_trace") or [],
                                                   "forensic_summary": result.get("forensic_summary") or [],
                                                   "scan_verdicts": result.get("scanned_contract_verdicts") or [],
                                                   "unverified_scope": unverified}),
                 json_dump(coverage), json_dump(group_counts), coverage_state,
                  iso(), scope.project_id, scope.lot_id, report_id, revision),
            )
            published = {"report_id": report_id, "revision": revision,
                         **_project_visual_evidence(state_json)}
            if task_id and owner_epoch is not None:
                self.repo.complete_claimed_task(conn, scope, task_id, owner_epoch, published)
            return published

    def get_run_v12(self, scope: Scope, actor: ActorContext, report_id: str,
                    cursor: str | None = None, limit: int = 50,
                    group: str | None = None) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_paths, conn, _repo):
            report = conn.execute(
                "SELECT * FROM compliance_runs WHERE project_id=? AND lot_id=? AND report_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, report_id),
            ).fetchone()
            if report is None:
                raise NotFoundError("体检报告不存在", field="report_id")
            revision = int(report["revision"])
            task = conn.execute(
                "SELECT * FROM workbench_tasks WHERE project_id=? AND lot_id=? AND subject_type='review' "
                "AND subject_id=? ORDER BY created_at DESC LIMIT 1",
                (scope.project_id, scope.lot_id, report_id),
            ).fetchone()
            state_json = json_load(report["graph_state_json"], {}) or {}
            findings = []
            for finding in conn.execute(
                "SELECT * FROM compliance_findings WHERE project_id=? AND lot_id=? AND report_id=? "
                "AND report_revision=? AND finding_revision=(SELECT MAX(finding_revision) FROM compliance_findings f2 "
                "WHERE f2.project_id=compliance_findings.project_id AND f2.lot_id=compliance_findings.lot_id "
                "AND f2.report_id=compliance_findings.report_id AND f2.finding_id=compliance_findings.finding_id "
                "AND f2.report_revision=compliance_findings.report_revision) "
                "ORDER BY CASE kind WHEN 'disqualify' THEN 0 WHEN 'score_risk' THEN 1 WHEN 'consistency_gap' THEN 2 ELSE 3 END, finding_id",
                (scope.project_id, scope.lot_id, report_id, revision),
            ):
                technical = json_load(finding["technical_json"], {}) or {}
                anchors = {"tender": json_load(finding["tender_anchors_json"], []),
                           "bid": json_load(finding["bid_anchors_json"], [])}
                kind = finding["kind"]
                bilateral = bool(state_json.get("baseline_revision") is not None
                                 or any(target.get("role") == "tender"
                                        for target in (json_load(report["target_files_json"], []) or [])
                                        if isinstance(target, dict)))
                if kind == "verified" and (
                        not anchors["bid"] or (bilateral and not anchors["tender"])):
                    kind = "consistency_gap"
                    technical = {**technical, "verification_state": "needs_verification"}
                findings.append({
                    "finding_id": finding["finding_id"], "revision": int(finding["finding_revision"]),
                    "kind": kind, "title": finding["title"], "reason": finding["reason"],
                    "next_step": finding["next_step"], "tender_anchors": anchors["tender"],
                    "bid_anchors": anchors["bid"], "disposition": finding["disposition"],
                    "actions": json_load(finding["actions_json"], []), "technical_detail": technical,
                    "severity": technical.get("severity"),
                    "estimated_score_loss": technical.get("estimated_score_loss"),
                    "verification_state": technical.get("verification_state") or "verified",
                    "anchors": anchors,
                    "report_group": _row_value(finding, "report_group"),
                    "probe_code": _row_value(finding, "probe_code"),
                    "evidence_refs": json_load(_row_value(finding, "evidence_refs_json"), []),
                })
            for finding in findings:
                if finding.get("report_group") is None:
                    finding["report_group"] = ("disqualify" if finding["kind"] == "disqualify"
                                              else "score_risk" if finding["kind"] == "score_risk"
                                              else "format_privacy")
            group_counts = {key: 0 for key in ("disqualify", "score_risk", "format_privacy", "verified", "unverified")}
            for finding in findings:
                group_counts[finding["report_group"]] = group_counts.get(finding["report_group"], 0) + 1
            unverified = json_load(report["unverified_scope_json"], []) or json_load(report["unchecked_scope_json"], []) or []
            unverified = _normalize_unverified_scope(unverified)
            group_counts["unverified"] = len(unverified)
            if group in {"disqualify", "score_risk", "format_privacy", "verified", "unverified"}:
                findings = [item for item in findings if item.get("report_group") == group]
                if group == "unverified":
                    findings = [{"finding_id": str(item.get("scope_key") or index), "revision": revision,
                                 "kind": "consistency_gap", "report_group": "unverified",
                                 "title": item.get("label") or "未核验范围",
                                 "reason": item.get("reason_code") or "未完成核验",
                                 "next_step": item.get("action") or "人工核对或重跑体检",
                                 "tender_anchors": [], "bid_anchors": [],
                                 "disposition": "open", "actions": [],
                                 "technical_detail": item, "verification_state": "needs_verification",
                                 "evidence_refs": [item]}
                                for index, item in enumerate(unverified)]
            coverage_raw = json_load(str(_row_value(report, "coverage_json", "{}") or "{}"), {})
            if not isinstance(coverage_raw, dict) or "completed_slices" not in coverage_raw:
                slice_rows_for_coverage = conn.execute(
                    "SELECT state,descriptor_json,result_json FROM review_run_slices "
                    "WHERE project_id=? AND lot_id=? AND report_id=? ORDER BY ordinal",
                    (scope.project_id, scope.lot_id, report_id),
                ).fetchall()
                completed_for_coverage = sum(1 for row in slice_rows_for_coverage if row["state"] == "complete")
                reused_for_coverage = sum(
                    1 for row in slice_rows_for_coverage
                    if row["state"] == "complete"
                    and bool(_as_json_dict(row["result_json"]).get("_cache_hit"))
                )
                total_for_coverage = sum(int(_as_json_dict(row["descriptor_json"]).get("chars", 0) or 0)
                                         for row in slice_rows_for_coverage)
                covered_for_coverage = sum(int(_as_json_dict(row["descriptor_json"]).get("chars", 0) or 0)
                                           for row in slice_rows_for_coverage if row["state"] == "complete")
                coverage_raw = {"completed_slices": completed_for_coverage,
                                "total_slices": len(slice_rows_for_coverage),
                                "covered_slices": completed_for_coverage,
                                "covered_chars": covered_for_coverage,
                                "total_chars": total_for_coverage,
                                "visual_checked": 0, "visual_total": 0,
                                "reused_slices": reused_for_coverage,
                                "evaluated_slices": max(0, completed_for_coverage - reused_for_coverage)}
            coverage = {key: int((coverage_raw or {}).get(key, 0) or 0)
                        for key in ("completed_slices", "total_slices", "covered_slices",
                                    "covered_chars", "total_chars", "visual_checked", "visual_total",
                                    "reused_slices", "evaluated_slices")}
            coverage_state = _row_value(report, "coverage_state")
            if coverage_state is None and report["state"] == "completed":
                coverage_state = "partial" if unverified else "full"
            analysis_state = state_json.get("analysis_state")
            if report["graph_thread_id"] is None:
                analysis_state = "legacy"
            elif analysis_state is None:
                analysis_state = "pending" if report["state"] in {"queued", "running"} else "partial"
            error = json_load(task["error_json"], None) if task is not None else None
            if isinstance(error, dict):
                error = {key: value for key, value in error.items()
                         if key in {"code", "message", "retryable", "user_title", "user_reason", "user_next_step", "action", "what", "reason", "request_id"}}
            incomplete_slices = conn.execute(
                "SELECT COUNT(*) FROM review_run_slices WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND state <> 'complete'",
                (scope.project_id, scope.lot_id, report_id),
            ).fetchone()[0]
            task_state = str(task["state"]) if task is not None else None
            resume_eligible = bool(
                task is not None
                and task_state not in {"queued", "running"}
                and (task_state == "failed"
                     or coverage_state == "partial"
                     or int(incomplete_slices or 0) > 0)
            )
            out = {
                "report_id": report["report_id"], "revision": revision, "mode": report["mode"],
                "baseline_revision": int(report["baseline_revision"]) if report["baseline_revision"] is not None else None,
                "state": report["state"], "task_id": task["task_id"] if task is not None else state_json.get("task_id"),
                "resume_eligible": resume_eligible,
                "resumed_from_node": state_json.get("resumed_from_node"),
                "analysis_state": analysis_state,
                "target_files": [
                    {**{key: value for key, value in item.items() if key not in {"text", "clues"}},
                     "source_kind": self._project_target_source_kind(conn, scope, item)}
                    for item in (json_load(report["target_files_json"], [])
                                 or json_load(report["input_refs_json"], []))
                    if isinstance(item, dict)
                ],
                "cards": json_load(report["cards_json"], []), "findings": findings,
                "group_counts": group_counts, "coverage": coverage,
                "coverage_state": coverage_state,
                "forensic_summary": state_json.get("forensic_summary") or [],
                "unverified_scope": unverified, "unchecked_count": int(report["unchecked_count"]),
                "scanned_contract_verdicts": state_json.get("scan_verdicts") or [],
                "graph_trace": state_json.get("graph_trace") or [],
                "invocation_ids": state_json.get("invocation_ids") or [],
                "error": error, "next_cursor": None, "fallback_mode": report["fallback_mode"],
                **_project_visual_evidence(state_json),
            }
            from core.services.workbench.pagination import paginate
            page, next_cursor = paginate(findings, cursor, limit, lambda item: item["finding_id"])
            out["findings"] = page
            out["next_cursor"] = next_cursor
            return out
