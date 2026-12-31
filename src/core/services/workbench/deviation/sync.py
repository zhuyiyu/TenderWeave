from __future__ import annotations

import hashlib
import re
from typing import Any, cast
from core.errors import InvalidInputError, NotFoundError
from core.models import ActorContext, Scope
from core.services.workbench.repository import StaleRevisionError, json_dump, json_load, new_id
from .risk import (
    _QUANT_TOKEN,
    _DeviationBase,
    _FLAG_VERDICT,
    _has_col,
    _missing_requirement_conditions,
    _sanitize_pipe_artifacts,
    json_dumps,
)


class _DeviationSyncMixin(_DeviationBase):
    @staticmethod
    def _missing_required_quant_tokens(original: str, rewritten: str) -> list[str]:
        if re.match(r"\s*(?:待补充证据|【待补充[^】]*】|暂无证据|证据待补充)", rewritten or ""):
            return []

        def _norm_quant(token: str) -> str:
            cleaned = re.sub(r"\s+", "", token)
            cleaned = cleaned.replace(">=", "不少于").replace("≥", "不少于")
            cleaned = cleaned.replace("<=", "不超过").replace("≤", "不超过")
            cleaned = cleaned.replace("大于等于", "不少于").replace("小于等于", "不超过")
            cleaned = cleaned.replace("不低于", "不少于").replace("不小于", "不少于")
            cleaned = cleaned.replace("不大于", "不超过").replace("不高于", "不超过")
            return cleaned

        old_tokens = [_norm_quant(token) for token in _QUANT_TOKEN.findall(original or "")]
        new_tokens = {_norm_quant(token) for token in _QUANT_TOKEN.findall(rewritten or "")}
        # Also allow a bare numeric+unit match only when the original had no comparator
        bare_new = {re.sub(r"^(?:不少于|不超过|至少|大于|小于|>|<)", "", tok) for tok in new_tokens}
        missing: list[str] = []
        for token in dict.fromkeys(old_tokens):
            if token in new_tokens:
                continue
            if not re.match(r"^(?:不少于|不超过|至少|大于|小于|>|<)", token) and token in bare_new:
                continue
            missing.append(token)
        return missing

    @staticmethod
    def _numeric_drift(original: str, rewritten: str) -> tuple[bool, bool]:
        """Compare substantive numbers after stripping clause/table identifiers.

        A response that omits a source number (for example a transparent
        "待补充证据") is not a numeric claim and must not be rejected.  Clause
        IDs such as TECH-024 and 编号12组 are identifiers, not quantities.
        """
        from core.services.workbench.slice3 import _NUM_UNIT

        def semantic(value: str) -> str:
            text = value or ""
            text = re.sub(r"(?<![A-Za-z0-9])[A-Za-z]{2,12}[-_]\d{2,5}(?!\d)", " ", text)
            text = re.sub(r"REQ-\d+", " ", text)
            text = re.sub(r"(?:编号|第|序号|条款|参数组)\s*\d+(?:\s*组)?", " ", text)
            text = re.sub(r"(?<![A-Za-z0-9])[Vv]\d+(?![A-Za-z0-9])", " ", text)
            return text

        def numeric(value: str) -> list[tuple[str, str]]:
            return [
                (item.group(1).replace(",", ""), (item.group(2) or "").lower())
                for item in _NUM_UNIT.finditer(semantic(value))
            ]

        old = numeric(original)
        new = numeric(rewritten)
        if not new:
            transparent = (
                re.match(r"\s*(?:待补充证据|【待补充[^】]*】|暂无证据|证据待补充)", rewritten or "") is not None
            )
            return (bool(old) and not transparent), False
        old_numbers = {number for number, _unit in old}
        old_units = {unit for _number, unit in old if unit}
        changed = [number for number, _unit in new if number not in old_numbers]
        unit_changed = [unit for number, unit in new if number in old_numbers and unit and unit not in old_units]
        return bool(changed), bool(unit_changed)

    def sync_requirements(self, scope: Scope, actor: ActorContext) -> int:
        """Refresh deviation rows in a standalone transaction."""
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            return self.sync_requirements_conn(conn, scope, actor)

    def sync_requirements_conn(self, conn, scope: Scope, actor: ActorContext) -> int:
        """Refresh deviation rows on an existing caller transaction."""
        if (
            conn.execute(
                "SELECT 1 FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? LIMIT 1",
                (scope.project_id, scope.lot_id),
            ).fetchone()
            is None
        ):
            return 0
        self._sync_projection(conn, scope)
        current = conn.execute(
            "SELECT req_id,revision,source_quote,title,clause_label,requirement_level,"
            "requirement_domain,body_json "
            "FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 "
            "ORDER BY COALESCE(source_order, 999999999), req_id",
            (scope.project_id, scope.lot_id),
        ).fetchall()
        current_ids = {str(row["req_id"]) for row in current}
        changed = 0
        for requirement in current:
            req_id = str(requirement["req_id"])
            latest = conn.execute(
                "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND req_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, req_id),
            ).fetchone()
            body = (
                self._body_of(latest)
                if latest is not None
                else {
                    "section_path": requirement["clause_label"] or "",
                    "requirement_text": requirement["source_quote"],
                    "concise_item_name": requirement["title"],
                    "original_marker": next(
                        (mark for mark in ("★", "▲") if mark in str(requirement["source_quote"] or "")), None
                    ),
                    "owner": "bidder",
                    "importance_level": requirement["requirement_level"],
                    "deviation_flag": None,
                    "deviation_note": "",
                    "readiness_color": "red_pending",
                    "red_reason": "待同步应答",
                    "display_order": self._default_order(conn, scope),
                    "requirement_refs": [],
                    "domain": requirement["requirement_domain"],
                }
            )
            if latest is not None:
                lock_row = conn.execute(
                    "SELECT human_locked FROM deviation_current WHERE project_id=? AND lot_id=? AND row_id=?",
                    (scope.project_id, scope.lot_id, latest["row_id"]),
                ).fetchone()
                if lock_row is not None and bool(lock_row["human_locked"]):
                    continue
            body["requirement_text"] = requirement["source_quote"]
            body["concise_item_name"] = requirement["title"]
            body["section_path"] = requirement["clause_label"] or body.get("section_path") or ""
            body["importance_level"] = requirement["requirement_level"]
            if latest is None:
                row_id = new_id("ROW")
                self._write_row(
                    conn,
                    scope,
                    actor,
                    row_id,
                    req_id,
                    int(requirement["revision"]),
                    body,
                    response_text="",
                    verdict="unfilled",
                    needs_sync=True,
                )
                changed += 1
            elif int(latest["requirement_revision"] or 0) != int(requirement["revision"]) or str(
                latest["body_json"]
            ) != json_dump(body):
                self._write_row(
                    conn,
                    scope,
                    actor,
                    latest["row_id"],
                    req_id,
                    int(requirement["revision"]),
                    body,
                    response_text=latest["response_text"],
                    verdict=latest["verdict"],
                    needs_sync=True,
                )
                changed += 1
        for row in conn.execute(
            "SELECT d.row_id,h.req_id,d.human_locked FROM deviation_current d "
            "JOIN deviation_rows_v11 h ON h.project_id=d.project_id AND h.lot_id=d.lot_id "
            "AND h.row_id=d.row_id AND h.revision=d.current_revision "
            "WHERE d.project_id=? AND d.lot_id=? AND h.req_id IS NOT NULL AND d.is_deleted=0",
            (scope.project_id, scope.lot_id),
        ).fetchall():
            if row["req_id"] not in current_ids:
                if bool(_has_col(row, "human_locked") and row["human_locked"]):
                    continue
                conn.execute(
                    "UPDATE deviation_current SET is_deleted=1 WHERE project_id=? AND lot_id=? AND row_id=?",
                    (scope.project_id, scope.lot_id, row["row_id"]),
                )
                changed += 1
        if changed:
            ordered = conn.execute(
                "SELECT c.row_id,c.display_order,r.source_order FROM deviation_current c "
                "JOIN deviation_rows_v11 d ON d.project_id=c.project_id AND d.lot_id=c.lot_id "
                "AND d.row_id=c.row_id AND d.revision=c.current_revision "
                "JOIN v11_requirements r ON r.project_id=d.project_id AND r.lot_id=d.lot_id "
                "AND r.req_id=d.req_id AND r.revision=d.requirement_revision "
                "WHERE c.project_id=? AND c.lot_id=? AND c.is_deleted=0 AND r.is_current=1 "
                "ORDER BY COALESCE(r.source_order,c.display_order),c.display_order,c.row_id",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            for item in ordered:
                source_order = item["source_order"]
                if (
                    source_order is not None
                    and int(source_order) >= 1
                    and int(source_order) != int(item["display_order"])
                ):
                    conn.execute(
                        "UPDATE deviation_current SET display_order=? WHERE project_id=? AND lot_id=? AND row_id=?",
                        (int(source_order), scope.project_id, scope.lot_id, item["row_id"]),
                    )
            self._renumber(conn, scope)
            self.repo.bump(conn, scope, "deviation_revision")
        else:
            self._renumber(conn, scope)
        return changed

    def sync_requirement_domain_conn(
        self,
        conn,
        scope: Scope,
        actor: ActorContext,
        req_id: str,
        *,
        domain: str,
        requirement_revision: int,
        needs_sync: bool = False,
    ) -> dict[str, Any]:
        """Sync one requirement domain onto its latest deviation row in the caller transaction.

        The controlled entry locks the target rows, validates ``human_locked`` and
        uses a conditional write CAS; locked or concurrently modified rows are
        reported as skipped and never receive a new revision.
        """
        lock_suffix = " FOR UPDATE" if getattr(conn, "is_postgres", False) else ""
        latest = conn.execute(
            "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND req_id=? "
            "ORDER BY revision DESC LIMIT 1" + lock_suffix,
            (scope.project_id, scope.lot_id, req_id),
        ).fetchone()
        if latest is None:
            return {"updated": False, "row_id": None, "revision": None, "skipped_reason": "no_deviation_row"}
        body = self._body_of(latest)
        lock_row = conn.execute(
            "SELECT human_locked FROM deviation_current WHERE project_id=? AND lot_id=? AND row_id=?" + lock_suffix,
            (scope.project_id, scope.lot_id, latest["row_id"]),
        ).fetchone()
        locked = bool(body.get("human_locked")) or (
            lock_row is not None and bool(_has_col(lock_row, "human_locked") and lock_row["human_locked"])
        )
        expected_revision = int(latest["revision"])
        if locked:
            return {
                "updated": False,
                "row_id": str(latest["row_id"]),
                "revision": expected_revision,
                "skipped_reason": "human_locked",
            }
        claim = conn.execute(
            "UPDATE deviation_current SET current_revision=? WHERE project_id=? AND lot_id=? AND row_id=? "
            "AND human_locked=0 AND current_revision=?",
            (expected_revision, scope.project_id, scope.lot_id, latest["row_id"], expected_revision),
        )
        if int(getattr(claim, "rowcount", 0) or 0) != 1:
            current = conn.execute(
                "SELECT human_locked,current_revision FROM deviation_current "
                "WHERE project_id=? AND lot_id=? AND row_id=?",
                (scope.project_id, scope.lot_id, latest["row_id"]),
            ).fetchone()
            conflict_locked = bool(
                current is not None and _has_col(current, "human_locked") and current["human_locked"]
            )
            conflict_revision = (
                int(current["current_revision"])
                if current is not None and _has_col(current, "current_revision")
                else expected_revision
            )
            return {
                "updated": False,
                "row_id": str(latest["row_id"]),
                "revision": conflict_revision,
                "skipped_reason": "human_locked" if conflict_locked else "lock_conflict",
            }
        body["domain"] = domain
        row = self._write_row(
            conn,
            scope,
            actor,
            latest["row_id"],
            req_id,
            requirement_revision,
            body,
            response_text=latest["response_text"],
            verdict=latest["verdict"],
            evidence_ids=self._json_list(latest["evidence_ids_json"]),
            vendor_anchors=self._json_dict_list(latest["vendor_anchors_json"]),
            needs_sync=needs_sync,
        )
        return {
            "updated": True,
            "row_id": str(latest["row_id"]),
            "revision": int(row["revision"]),
            "skipped_reason": None,
        }

    def sync_vendors_auto(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        vendor_id: str | None = None,
        sync_all: bool = False,
        operation_key: str | None = None,
        domain: str | None = None,
    ) -> dict[str, Any]:
        """Red-to-black deviation sync from verified vendor facts and bound reusable assets."""
        op_key = operation_key or new_id("OP")
        with self.repo.transaction(scope, actor) as (_p, conn, _r):
            rows = conn.execute(
                "SELECT c.*, d.req_id, d.requirement_revision, d.response_text, d.body_json, "
                "d.revision AS row_revision, r.requirement_domain, r.source_quote, r.title "
                "FROM deviation_current c "
                "JOIN deviation_rows_v11 d ON d.project_id=c.project_id AND d.lot_id=c.lot_id "
                "AND d.row_id=c.row_id AND d.revision=c.current_revision "
                "LEFT JOIN v11_requirements r ON r.project_id=c.project_id AND r.lot_id=c.lot_id "
                "AND r.req_id=d.req_id AND r.is_current=1 "
                "WHERE c.project_id=? AND c.lot_id=? AND c.is_deleted=0 "
                "ORDER BY c.display_order,c.row_id",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            if domain in {"technical", "commercial"}:
                rows = [row for row in rows if str(row["domain"] or "") == domain]
            effective_rows = []
            try:
                from core.services.workbench.vendors import effective_vendor_assignments

                effective_rows = effective_vendor_assignments(conn, scope)
            except Exception:
                effective_rows = []
            assignment_by_req: dict[str, set[str]] = {}
            for item in effective_rows:
                if isinstance(item, dict) and item.get("req_id") and item.get("vendor_id"):
                    assignment_by_req.setdefault(str(item["req_id"]), set()).add(str(item["vendor_id"]))
            file_rows = conn.execute(
                "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND state='qualified' "
                "ORDER BY vendor_id, revision DESC",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            qualified_vendor_ids = {str(item["vendor_id"]) for item in file_rows}
            facts_by_req: dict[str, list[dict[str, Any]]] = {}
            facts_by_vendor: dict[str, list[dict[str, Any]]] = {}
            for file_row in file_rows:
                vid = str(file_row["vendor_id"])
                if vendor_id:
                    vendor_alive = conn.execute(
                        "SELECT 1 FROM vendor_parties WHERE project_id=? AND lot_id=? AND vendor_id=? "
                        "AND deleted_at IS NULL",
                        (scope.project_id, scope.lot_id, vid),
                    ).fetchone()
                    if vendor_alive is None:
                        continue
                facts = json_load(file_row["verified_facts_json"], []) or []
                for fact in facts:
                    if not isinstance(fact, dict):
                        continue
                    fact_copy = dict(fact)
                    fact_copy["_file_id"] = str(file_row["file_id"])
                    fact_copy["_vendor_id"] = vid
                    facts_by_vendor.setdefault(vid, []).append(fact_copy)
                    req_ref = str(fact.get("req_id") or fact.get("requirement_id") or "")
                    if req_ref:
                        facts_by_req.setdefault(req_ref, []).append(fact_copy)
            asset_repo = None
            bindings_by_group: dict[str, list[dict[str, Any]]] = {}
            try:
                from core.storage.assets_db import AssetPoolRepository

                asset_repo = AssetPoolRepository(self.core.projects_root)
                if not asset_repo.db_path.exists():
                    asset_repo = None
            except Exception:
                asset_repo = None
            if asset_repo is not None:
                for binding in conn.execute(
                    "SELECT * FROM project_asset_bindings WHERE project_id=? AND lot_id=? AND reuse_verdict='reusable'",
                    (scope.project_id, scope.lot_id),
                ).fetchall():
                    bindings_by_group.setdefault(str(binding["product_group"] or ""), []).append(dict(binding))
            updated = 0
            skipped_locked = 0
            skipped: list[dict[str, Any]] = []
            updated_rows: list[dict[str, Any]] = []
            for row in rows:
                row_id = str(row["row_id"])
                body = json_load(row["body_json"], {}) or {}
                if (bool(row["human_locked"]) if _has_col(row, "human_locked") else False) or bool(
                    body.get("human_locked")
                ):
                    skipped_locked += 1
                    skipped.append({"row_id": row_id, "reason": "human_locked"})
                    continue
                req_id = str(row["req_id"] or "")
                current_response = str(row["response_text"] or "")
                spans = json_load(row["rich_spans_json"], []) if _has_col(row, "rich_spans_json") else []
                is_red = str(row["readiness"] or "") in {"red_pending", "needs_vendor_confirm"} or any(
                    isinstance(span, dict) and str(span.get("color") or "") == "red"
                    for span in (spans if isinstance(spans, list) else [])
                )
                if not is_red:
                    skipped.append({"row_id": row_id, "reason": "not_red"})
                    continue
                matched_facts: list[dict[str, Any]] = []
                matched_vendor: str | None = None
                if vendor_id:
                    matched_facts = list(facts_by_req.get(req_id, []))
                    matched_facts = [f for f in matched_facts if f.get("_vendor_id") == vendor_id]
                    if not matched_facts and vendor_id in assignment_by_req.get(req_id, set()):
                        matched_facts = list(facts_by_vendor.get(vendor_id, []))
                    if not matched_facts and facts_by_vendor.get(vendor_id):
                        matched_facts = list(facts_by_vendor.get(vendor_id, []))
                    if matched_facts:
                        matched_vendor = vendor_id
                else:
                    matched_facts = list(facts_by_req.get(req_id, []))
                    if not matched_facts:
                        for vid in sorted(assignment_by_req.get(req_id, set())):
                            if vid in qualified_vendor_ids:
                                matched_facts = list(facts_by_vendor.get(vid, []))
                                matched_vendor = vid
                                break
                    elif matched_facts:
                        matched_vendor = str(matched_facts[0].get("_vendor_id") or "")
                    if not matched_facts and len(qualified_vendor_ids) == 1:
                        only_vendor = next(iter(qualified_vendor_ids))
                        if facts_by_vendor.get(only_vendor):
                            matched_facts = list(facts_by_vendor[only_vendor])
                            matched_vendor = only_vendor
                asset_id: str | None = None
                matched_asset: dict[str, Any] | None = None
                group = str(body.get("product_group") or "")
                if group:
                    candidates = list(bindings_by_group.get(group, []))
                else:
                    candidates = [item for values in bindings_by_group.values() for item in values]
                if asset_repo is not None and candidates:
                    for binding in candidates:
                        if str(binding.get("reuse_verdict") or "") != "reusable":
                            continue
                        if vendor_id and str(binding.get("vendor_id") or "") not in {"", vendor_id}:
                            continue
                        try:
                            asset = asset_repo.get_asset(str(binding.get("asset_id") or ""))
                        except Exception:
                            asset = None
                        if asset is None:
                            continue
                        matched_asset = binding
                        asset_id = str(binding.get("asset_id") or "")
                        matched_vendor = matched_vendor or (str(binding.get("vendor_id") or "") or None)
                        if not matched_facts and not current_response.strip():
                            specs = asset.get("verified_specs") or {}
                            sample = next((str(v) for v in specs.values() if str(v).strip()), "")
                            current_response = _sanitize_pipe_artifacts(sample) or "满足招标文件要求"
                        break
                if not matched_facts and matched_asset is None:
                    skipped.append(
                        {"row_id": row_id, "reason": "vendor_fact_not_found" if vendor_id else "no_vendor_fact"}
                    )
                    continue
                if matched_facts:
                    verified_values = []
                    for fact in matched_facts:
                        for key in ("observed_value", "source_excerpt", "value", "observed"):
                            val = fact.get(key)
                            if val is not None and str(val).strip():
                                verified_values.append(str(val).strip())
                    proposed = next(
                        (
                            str(fact.get("source_excerpt") or fact.get("observed_value") or "").strip()
                            for fact in matched_facts
                            if str(fact.get("source_excerpt") or fact.get("observed_value") or "").strip()
                        ),
                        "",
                    )
                    if proposed and (not current_response.strip() or proposed != current_response):
                        current_response = _sanitize_pipe_artifacts(proposed) or current_response
                    if not current_response.strip():
                        current_response = "满足招标要求"
                    verified_specs = {f"fact{idx}": value for idx, value in enumerate(verified_values)}
                    # When verified facts are present for this requirement, the row becomes black.
                    verified_specs["_verified_response"] = current_response
                elif matched_asset is not None:
                    if not current_response.strip():
                        current_response = "满足招标文件要求"
                    asset_specs = {}
                    try:
                        asset_obj = asset_repo.get_asset(asset_id) if asset_repo is not None and asset_id else None
                        if asset_obj and isinstance(asset_obj.get("verified_specs"), dict):
                            asset_specs = dict(asset_obj["verified_specs"])
                    except Exception:
                        asset_specs = {}
                    asset_specs["_verified_response"] = current_response
                    verified_specs = asset_specs
                else:
                    skipped.append({"row_id": row_id, "reason": "no_bound_asset"})
                    continue
                new_body = dict(body)
                new_body.update(
                    {
                        "readiness_color": "black_ready",
                        "red_reason": None,
                        "vendor_id": matched_vendor,
                        "asset_id": asset_id,
                        "verified_specs": verified_specs,
                        "rich_spans": [],
                    }
                )
                flag = new_body.get("deviation_flag")
                if flag not in {"none", "positive", "negative"}:
                    flag = "none"
                new_body["deviation_flag"] = flag
                self._write_row(
                    conn,
                    scope,
                    actor,
                    row_id,
                    row["req_id"],
                    int(row["requirement_revision"]),
                    new_body,
                    response_text=current_response,
                    verdict=_FLAG_VERDICT.get(flag, "no_deviation"),
                    evidence_ids=[str(f.get("_file_id")) for f in matched_facts if f.get("_file_id")],
                    vendor_anchors=[
                        {"vendor_id": f.get("_vendor_id"), "file_id": f.get("_file_id")} for f in matched_facts
                    ],
                    needs_sync=False,
                )
                self._audit(
                    conn,
                    scope,
                    actor,
                    row_id,
                    "row.sync_vendor",
                    {
                        "vendor_id": matched_vendor,
                        "asset_id": asset_id,
                        "file_ids": [str(f.get("_file_id")) for f in matched_facts if f.get("_file_id")],
                        "outcome": "auto_sync",
                    },
                )
                updated += 1
                updated_rows.append({"row_id": row_id, "vendor_id": matched_vendor, "asset_id": asset_id})
            revision = int(self.repo.state(conn, scope)["deviation_revision"])
            if updated:
                revision = self.repo.bump(conn, scope, "deviation_revision")
            skipped_ids = [
                str(item.get("row_id")) for item in skipped if str(item.get("reason") or "") == "human_locked"
            ]
            from .calibration import scan_vendor_conflicts

            expected_bidder = ""
            try:
                bidder_row = conn.execute(
                    "SELECT bidder_name FROM project_bidder_profiles WHERE project_id=? AND lot_id=? LIMIT 1",
                    (scope.project_id, scope.lot_id),
                ).fetchone()
                if bidder_row is not None:
                    expected_bidder = str(bidder_row["bidder_name"] or "")
            except Exception:
                expected_bidder = ""
            conflict_scan = scan_vendor_conflicts(conn, scope, expected_bidder=expected_bidder)
            result = {
                "operation_key": op_key,
                "domain": domain or "all",
                "anomalies": conflict_scan.get("anomalies", []),
                "gap_questions": conflict_scan.get("gap_questions", []),
                "updated": updated,
                "updated_count": updated,
                "synced": updated,
                "skipped_locked": skipped_locked,
                "locked_skipped": skipped_locked,
                "skipped_human_locked_count": skipped_locked,
                "skipped_row_ids": skipped_ids,
                "skipped_count": len(skipped) + skipped_locked,
                "skipped": skipped,
                "rows": updated_rows,
                "deviation_revision": revision,
                "vendor_id": vendor_id,
                "sync_all": bool(sync_all),
            }
            self.repo.remember(
                conn,
                scope,
                actor,
                "deviation.sync_vendors_auto",
                op_key,
                {"vendor_id": vendor_id, "sync_all": bool(sync_all), "domain": domain},
                result,
            )
            return result

    def sync_vendor(self, scope: Scope, actor: ActorContext, body, operation_key: str) -> dict[str, Any]:
        request = body.model_dump(mode="json") if hasattr(body, "model_dump") else dict(body)
        rows = request.get("rows") or []
        if request.get("sync_all") or (request.get("vendor_id") and not rows):
            return self.sync_vendors_auto(
                scope,
                actor,
                vendor_id=request.get("vendor_id"),
                sync_all=bool(request.get("sync_all", False)),
                operation_key=operation_key,
                domain=request.get("domain"),
            )
        mode = request.get("mode", "apply")
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "deviation.sync", operation_key, request)
            if previous:
                return previous
            self._check_revision(conn, scope, request.get("expected_deviation_revision"))
            proposals = []
            pending = []
            digest_rows: list[dict[str, Any]] = []
            for item in rows:
                row_id = item.get("row_id")
                current = self._row(conn, scope, row_id) if row_id else None
                if current is None:
                    raise NotFoundError("偏离行不存在", field="row_id")
                human_locked = bool(current.get("human_locked"))
                if not human_locked and row_id:
                    lock_row = conn.execute(
                        "SELECT human_locked FROM deviation_current WHERE project_id=? AND lot_id=? AND row_id=?",
                        (scope.project_id, scope.lot_id, row_id),
                    ).fetchone()
                    human_locked = bool(
                        lock_row["human_locked"]
                        if lock_row is not None and _has_col(lock_row, "human_locked")
                        else False
                    )
                if human_locked:
                    pending.append({"row_id": row_id, "reason": "human_locked"})
                    continue
                if current["domain"] != request.get("domain", "technical"):
                    pending.append({"row_id": row_id, "reason": "偏离行不属于当前领域"})
                    continue
                if item.get("expected_row_revision") and current["revision"] != int(item["expected_row_revision"]):
                    raise StaleRevisionError("偏离行已更新，请刷新后重试", field="row_id")
                file_row = conn.execute(
                    "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND file_id=? "
                    "ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, item.get("file_id")),
                ).fetchone()
                if file_row is None:
                    raise NotFoundError("原厂材料不存在", field="file_id")
                vendor_row = conn.execute(
                    "SELECT 1 FROM vendor_parties WHERE project_id=? AND lot_id=? AND vendor_id=? "
                    "AND deleted_at IS NULL",
                    (scope.project_id, scope.lot_id, file_row["vendor_id"]),
                ).fetchone()
                if vendor_row is None:
                    pending.append({"row_id": row_id, "reason": "材料所属原厂已删除，不能同步"})
                    continue
                if item.get("expected_file_revision") and int(file_row["revision"]) != int(
                    item["expected_file_revision"]
                ):
                    raise StaleRevisionError("原厂材料已更新，请刷新后重试", field="file_id")
                if file_row["state"] != "qualified":
                    pending.append({"row_id": row_id, "reason": "原厂材料尚未合格"})
                    continue
                current_req_id = current["requirement"]["req_id"] if current["requirement"] else None
                from core.services.workbench.vendors import effective_vendor_assignments

                effective_rows = effective_vendor_assignments(conn, scope)
                assignment = next(
                    (
                        row
                        for row in effective_rows
                        if str(row.get("req_id")) == str(current_req_id)
                        and str(row.get("vendor_id")) == str(file_row["vendor_id"])
                    ),
                    None,
                )
                if assignment is None:
                    pending.append({"row_id": row_id, "reason": "材料不属于当前条款的有效原厂分工"})
                    continue
                verification = (json_load(file_row["verification_json"], {}) or {}).get("verification") or {}
                refs = verification.get("coverage_refs") or []
                requirement = current["requirement"]
                req_id = requirement["req_id"] if requirement else None
                req_rev = int(cast(Any, requirement)["revision"]) if requirement else None
                full = any(
                    isinstance(ref, dict)
                    and ref.get("coverage") == "full"
                    and (ref.get("requirement") or {}).get("req_id") == req_id
                    and req_rev is not None
                    and isinstance((ref.get("requirement") or {}).get("revision"), int)
                    and int(cast(Any, (ref.get("requirement") or {}).get("revision"))) == req_rev
                    for ref in refs
                )
                facts = json_load(file_row["verified_facts_json"], []) or []
                facts = facts or list(verification.get("verified_facts") or [])
                matching_facts = [
                    fact
                    for fact in facts
                    if isinstance(fact, dict)
                    and fact.get("requirement_id") == req_id
                    and (fact.get("requirement_revision") in {None, req_rev})
                    and str(fact.get("observed_value") or "").strip()
                ]
                if not full or not matching_facts:
                    pending.append({"row_id": row_id, "reason": "材料缺少当前条款的完整覆盖事实，请先在②重新核验"})
                    continue
                requirement_ids = json_load(file_row["requirement_ids_json"], []) or []
                if not requirement_ids or (req_id and req_id not in {str(item) for item in requirement_ids}):
                    pending.append({"row_id": row_id, "reason": "原厂材料没有覆盖当前条款的有效 requirement_ids"})
                    continue
                trusted_anchors = matching_facts[0].get("source_anchors") or matching_facts[0].get("anchor") or []
                if isinstance(trusted_anchors, dict):
                    trusted_anchors = [trusted_anchors]
                if not isinstance(trusted_anchors, list) or not trusted_anchors:
                    pending.append({"row_id": row_id, "reason": "原厂事实缺少可信来源锚点"})
                    continue
                preview_row = (
                    conn.execute(
                        "SELECT page_count FROM document_previews WHERE project_id=? AND lot_id=? AND preview_id=?",
                        (scope.project_id, scope.lot_id, file_row["preview_id"]),
                    ).fetchone()
                    if file_row["preview_id"]
                    else None
                )
                page_count = int(preview_row["page_count"]) if preview_row is not None else 0
                fact_page = matching_facts[0].get("page_ref")
                if isinstance(fact_page, int) and (not page_count or not 1 <= fact_page <= page_count):
                    pending.append({"row_id": row_id, "reason": "原厂事实页码超出本次受检文件范围"})
                    continue
                for anchor in trusted_anchors:
                    if not isinstance(anchor, dict):
                        continue
                    page = anchor.get("page")
                    if isinstance(page, int) and (not page_count or not 1 <= page <= page_count):
                        pending.append({"row_id": row_id, "reason": "原厂事实锚点页码超出本次受检文件范围"})
                        break
                    anchor_source = (
                        (anchor.get("source_ref") or {}).get("source_doc_id")
                        if isinstance(anchor.get("source_ref"), dict)
                        else anchor.get("source_doc_id")
                    )
                    if anchor_source and str(anchor_source) != str(file_row["source_doc_id"]):
                        pending.append({"row_id": row_id, "reason": "原厂事实锚点指向无关文件"})
                        break
                else:
                    pass
                if pending and pending[-1].get("row_id") == row_id:
                    continue
                observed_text = str(matching_facts[0].get("observed_value") or "").strip()
                if not observed_text:
                    pending.append({"row_id": row_id, "reason": "原厂事实缺少可核对取值"})
                    continue
                proposed = str(
                    matching_facts[0].get("source_excerpt") or matching_facts[0].get("observed_value") or ""
                ).strip()
                if not proposed:
                    pending.append({"row_id": row_id, "reason": "材料事实没有可读原文，不能生成应答"})
                    continue
                anchors = [item for item in trusted_anchors if isinstance(item, dict)]
                requirement_text = str(current.get("requirement_text") or "")
                observed_values = [
                    str(fact.get("observed_value") or "") for fact in matching_facts if isinstance(fact, dict)
                ]
                missing_conditions = _missing_requirement_conditions(requirement_text, observed_values)
                if missing_conditions:
                    missing_text = "、".join(
                        f"{int(value) if value.is_integer() else value}{unit}" for value, unit in missing_conditions
                    )
                    pending.append({"row_id": row_id, "reason": f"原厂事实缺少复合条件证据或数值不足：{missing_text}"})
                    continue
                req_numbers = [float(value) for value in re.findall(r"\d+(?:\.\d+)?", requirement_text)]
                observed_numbers = [float(value) for value in re.findall(r"\d+(?:\.\d+)?", observed_text)]
                if req_numbers and observed_numbers and max(observed_numbers) < max(req_numbers):
                    pending.append({"row_id": row_id, "reason": "原厂事实数值低于招标要求下限，不能晋为黑字"})
                    continue
                digest_rows.append(
                    {
                        "row_id": row_id,
                        "file_id": item["file_id"],
                        "response_text": proposed,
                        "source_anchors": anchors,
                        "requirement_revision": req_rev,
                    }
                )
                current_response = str(current.get("response_text") or "").strip()
                if not current_response:
                    response, outcome = proposed, "fill"
                elif current_response == proposed:
                    response, outcome = current_response, "confirm"
                elif request.get("replace_existing_version"):
                    response, outcome = proposed, "replace"
                else:
                    pending.append({"row_id": row_id, "reason": "现有应答与事实不一致，需确认覆盖后再同步"})
                    continue
                proposals.append(
                    {
                        "row_id": row_id,
                        "file_id": item["file_id"],
                        "response_text": response,
                        "source_anchors": anchors,
                        "outcome": outcome,
                        "requirement_revision": req_rev,
                    }
                )
            proposal_digest = hashlib.sha256(
                json_dumps(
                    {
                        "scope": [scope.project_id, scope.lot_id],
                        "domain": request.get("domain"),
                        "expected_revision": request.get("expected_deviation_revision"),
                        "rows": rows,
                        "digest_rows": digest_rows,
                    }
                ).encode("utf-8")
            ).hexdigest()
            if mode == "preview":
                preview_result = {
                    "deviation_revision": int(self.repo.state(conn, scope)["deviation_revision"]),
                    "proposal_digest": proposal_digest,
                    "proposals": proposals,
                    "pending": pending,
                }
                preview_key = f"{operation_key}:preview:{proposal_digest[:8]}"
                existing_preview = conn.execute(
                    "SELECT * FROM workbench_tasks WHERE project_id=? AND lot_id=? AND operation_key=?",
                    (scope.project_id, scope.lot_id, preview_key),
                ).fetchone()
                if existing_preview is not None:
                    return {**self.repo.task(scope, actor, existing_preview["task_id"]), **preview_result}
                preview_task = self.repo.create_task(
                    conn,
                    scope,
                    actor,
                    kind="deviation_sync",
                    zone_id=f"deviation:sync:preview:{proposal_digest[:8]}",
                    operation_key=preview_key,
                    result=preview_result,
                )
                return {**preview_task, **preview_result}
            supplied_digest = str(request.get("proposal_digest") or "").strip()
            if not supplied_digest:
                raise InvalidInputError(
                    "同步写入必须携带预览生成的 proposal_digest",
                    code="DEVIATION_SYNC_DIGEST_REQUIRED",
                    field="proposal_digest",
                )
            if supplied_digest != proposal_digest:
                raise InvalidInputError("同步预览已过期或与当前材料/行版本不一致，请重新预览", field="proposal_digest")
            synced = []
            for proposal in proposals:
                if proposal["outcome"] not in {"fill", "confirm", "replace"}:
                    continue
                row_id = proposal["row_id"]
                last = conn.execute(
                    "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                    "ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, row_id),
                ).fetchone()
                body_json = self._body_of(last)
                body_json.update(
                    {
                        "readiness_color": "black_ready",
                        "red_reason": None,
                        "deviation_flag": "none"
                        if proposal["outcome"] != "confirm"
                        else body_json.get("deviation_flag"),
                    }
                )
                evidence = list(self._json_list(last["evidence_ids_json"]))
                if proposal["file_id"] not in evidence:
                    evidence.append(proposal["file_id"])
                self._write_row(
                    conn,
                    scope,
                    actor,
                    row_id,
                    last["req_id"],
                    last["requirement_revision"],
                    body_json,
                    response_text=proposal["response_text"],
                    verdict=(last["verdict"] if proposal["outcome"] == "confirm" else "no_deviation"),
                    evidence_ids=evidence,
                    vendor_anchors=proposal["source_anchors"],
                )
                self._audit(
                    conn,
                    scope,
                    actor,
                    row_id,
                    "row.sync_vendor",
                    {
                        "file_id": proposal["file_id"],
                        "outcome": proposal["outcome"],
                        "anchors": proposal["source_anchors"],
                    },
                )
                synced.append(row_id)
            revision = self.repo.bump(conn, scope, "deviation_revision")
            result = {
                "deviation_revision": revision,
                "synced_row_ids": synced,
                "pending": pending,
                "proposal_digest": proposal_digest,
                "proposals": proposals,
            }
            receipt = self.repo.create_task(
                conn,
                scope,
                actor,
                kind="deviation_sync",
                zone_id="deviation:sync",
                operation_key=operation_key,
                result=result,
            )
            self.repo.remember(conn, scope, actor, "deviation.sync", operation_key, request, receipt)
            return {**receipt, **result}
