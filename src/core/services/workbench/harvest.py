"""Wave 2 REQ-07 two-phase project harvest (dry-run default, explicit confirm)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
from pathlib import Path
from typing import Any

from core.errors import InvalidInputError, InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.security.desensitize import DesensitizationScanner
from core.services.workbench.repository import WorkbenchRepository, iso, json_dump, json_load, new_id

PROJECT_BOUND_KINDS = {"manufacturer_auth", "project_commitment", "project_specific_declaration",
                       "vendor_service_commitment"}
MATERIAL_TO_ASSET_TYPE = {
    "brochure": "brochure", "parameter_table": "brochure", "test_report": "test_report",
    "qualification_cert": "qualification_cert", "solution_doc": "generic_solution",
    "bom_config": "other_public", "other": "other_public",
}
_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("MOBILE", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("EMAIL", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("CREDIT_CODE", re.compile(r"(?<![0-9A-Z])[0-9A-HJ-NP-RT-UW-Y]{18}(?![0-9A-Z])")),
    ("ID_CARD", re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")),
    ("PERSON_CONTACT", re.compile(r"(?:联系人|法定代表人|授权代表)\s*[:：]\s*[\u4e00-\u9fff]{2,4}")),
    ("PROJECT_CODE", re.compile(r"(?:项目编号|招标编号|采购编号)\s*[:：]\s*[A-Za-z0-9][A-Za-z0-9_\-/]{4,}")),
    ("AMOUNT", re.compile(r"[¥￥]\s*\d{3,}(?:\.\d+)?|\d+(?:\.\d+)?\s*万元")),
)


def _safe_read(path: Path | str | None) -> tuple[str, bytes | None]:
    if not path:
        return "", None
    target = Path(path)
    if not target.is_file():
        raise InvalidInputError(f"终稿文件不存在：{target.name}", field="file")
    data = target.read_bytes()
    suffix = target.suffix.lower()
    text = ""
    try:
        if suffix in {".docx", ".docm"}:
            from docx import Document
            document = Document(io.BytesIO(data))
            parts = [p.text for p in document.paragraphs if str(p.text or "").strip()]
            for table in document.tables:
                for row in table.rows:
                    parts.extend(cell.text for cell in row.cells if str(cell.text or "").strip())
            text = "\n".join(parts)
        elif suffix in {".xlsx", ".xlsm"}:
            from openpyxl import load_workbook
            workbook = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
            rows: list[str] = []
            for sheet in workbook.worksheets:
                for row in sheet.iter_rows(values_only=True):
                    values = [str(cell).strip() for cell in row if cell is not None and str(cell).strip()]
                    if values:
                        rows.append(" | ".join(values))
            workbook.close()
            text = "\n".join(rows)
        else:
            text = data.decode("utf-8", errors="ignore")
    except Exception:
        text = data.decode("utf-8", errors="ignore")
    return text, data


class HarvestService:
    def __init__(self, core: Any) -> None:
        self.core = core
        self.repo = WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))
        self.scanner = DesensitizationScanner()

    def _collect_candidates(self, conn, scope: Scope) -> list[dict[str, Any]]:
        from core.services.workbench.assets import AssetTraceScanner
        from core.storage.assets_db import AssetPoolRepository

        pool = AssetPoolRepository(self.core.projects_root)
        existing: list[dict[str, Any]] = []
        try:
            if pool.db_path.exists():
                pool.initialize()
                existing = pool.list_assets()
        except Exception:
            existing = []
        existing_keys = {
            (re.sub(r"\s+", "", str(item.get("vendor_name") or "")).casefold(),
             re.sub(r"\s+", "", str(item.get("product_model") or "")).casefold(),
             str(item.get("asset_type") or ""), str(item.get("file_sha256") or ""))
            for item in existing
        }
        try:
            rows = conn.execute(
                "SELECT f.*,v.display_name AS vendor_name,s.relative_path AS source_relative_path,"
                "s.sha256 AS source_sha256 FROM vendor_files_v11 f "
                "JOIN vendor_parties v ON v.project_id=f.project_id AND v.lot_id=f.lot_id "
                "AND v.vendor_id=f.vendor_id "
                "LEFT JOIN sources s ON s.project_id=f.project_id AND s.lot_id=f.lot_id "
                "AND s.source_doc_id=f.source_doc_id "
                "WHERE f.project_id=? AND f.lot_id=? AND f.state='qualified' "
                "AND f.revision=(SELECT MAX(r.revision) FROM vendor_files_v11 r "
                "WHERE r.project_id=f.project_id AND r.lot_id=f.lot_id AND r.file_id=f.file_id) "
                "ORDER BY f.created_at,f.file_id",
                (scope.project_id, scope.lot_id)).fetchall()
        except Exception:
            rows = []
        trace_scanner = AssetTraceScanner()
        candidates: list[dict[str, Any]] = []
        from core.storage.db import ProjectPaths
        from core.storage.worldirs import read_work_bytes
        paths = ProjectPaths.for_project(self.core.projects_root, scope.project_id)
        for row in rows:
            kind = str(row["material_kind"] or "other")
            if kind in PROJECT_BOUND_KINDS:
                continue
            asset_type = MATERIAL_TO_ASSET_TYPE.get(kind)
            if not asset_type:
                continue
            vendor_name = str(row["vendor_name"] or "")
            title = str(row["display_name"] or "原厂材料")
            verification = json_load(row["verification_json"], {}) or {}
            facts = json_load(row["verified_facts_json"], []) or []
            if not facts and isinstance(verification, dict):
                facts = list((verification.get("verification") or {}).get("verified_facts") or [])
            if not isinstance(facts, list):
                facts = []
            product_model = ""
            specs: dict[str, Any] = {}
            valid_until = None
            for fact in facts:
                if not isinstance(fact, dict):
                    continue
                if not product_model:
                    product_model = str(fact.get("product_model") or fact.get("model") or "").strip()
                for key in ("parameter", "name", "spec", "key"):
                    if fact.get(key) and fact.get("observed_value"):
                        specs[str(fact[key])] = str(fact["observed_value"])
                        break
                if fact.get("valid_until"):
                    valid_until = str(fact["valid_until"])[:10]
            if not product_model:
                match = re.search(r"[A-Za-z]{1,6}\d{2,}[A-Za-z0-9-]*", title)
                product_model = match.group(0) if match else "通用产品"
            rel_path = str(row["source_relative_path"] or "")
            file_sha256 = str(row["source_sha256"] or row["source_sha256"] or "")
            source_bytes = None
            if rel_path:
                try:
                    source_bytes = read_work_bytes(paths, scope.lot_id, Path(rel_path).name)
                except Exception:
                    source_bytes = None
            if source_bytes is not None:
                file_sha256 = hashlib.sha256(source_bytes).hexdigest()
            if source_bytes is not None:
                trace_scan = trace_scanner.scan_bytes(source_bytes, filename=title,
                                                      vendor_name=vendor_name)
                trace_status = "clean" if trace_scan.get("clean") else "trace_found"
            else:
                trace_scan = {}
                trace_status = "unscanned"
            dedup_key = (re.sub(r"\s+", "", vendor_name).casefold(),
                         re.sub(r"\s+", "", product_model).casefold(), asset_type, file_sha256)
            if dedup_key in existing_keys:
                continue
            candidates.append({
                "vendor_name": vendor_name, "product_model": product_model,
                "asset_type": asset_type, "title": title,
                "file_id": str(row["file_id"]), "source_doc_id": str(row["source_doc_id"] or ""),
                "relative_path": rel_path, "file_sha256": file_sha256,
                "file_size": len(source_bytes) if source_bytes is not None else 0,
                "verified_specs": specs, "valid_until": valid_until,
                "covered_models": [product_model],
                "third_party_trace_status": trace_status,
                "needs_trace_clean": trace_status == "trace_found",
            })
            existing_keys.add(dedup_key)
        return candidates

    def _style_rule_drafts(self, final_bid_text: str, final_deviation_text: str) -> list[dict[str, Any]]:
        lines: list[str] = []
        for text in (final_bid_text, final_deviation_text):
            for line in str(text or "").splitlines():
                cleaned = re.sub(r"\s+", " ", line).strip()
                if len(cleaned) >= 6 and cleaned not in lines:
                    lines.append(cleaned)
        excerpts: list[str] = []
        if lines:
            indices = sorted({0, len(lines) // 2, len(lines) - 1})
            for index in indices:
                value = lines[index][:80]
                if value and value not in excerpts:
                    excerpts.append(value)
        rules: list[dict[str, Any]] = [
            {"rule_id": "SR-001", "scope": "chapter_draft",
             "pattern_desc": "对外陈述采用肯定现在时",
             "guidance": "避免我方将/我们将等未来时态与绝对化承诺，统一改写为客观能力与可核机制。"},
            {"rule_id": "SR-002", "scope": "deviation_draft",
             "pattern_desc": "偏离应答缺证使用短红字占位",
             "guidance": "缺少实测依据时使用【待填...】短占位并保持红字，严禁编造型号、报告编号或待补充证据。"},
        ]
        for idx, excerpt in enumerate(excerpts[:3], start=3):
            rules.append({
                "rule_id": f"SR-{idx:03d}", "scope": "final_style",
                "pattern_desc": f"终稿表述样本 {idx - 2}",
                "guidance": f"沿用终稿的简洁客观表述：{excerpt}",
            })
        if len(rules) < 3:
            rules.append({"rule_id": "SR-003", "scope": "commercial_draft",
                          "pattern_desc": "商务承诺量化口径",
                          "guidance": "SLA 与质保期限以招标及证据为准，不凭空新增数值。"})
        return rules[:5]

    def _pii_scan(self, rules: list[dict[str, Any]], candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        findings: list[dict[str, Any]] = []
        metadata = [
            {key: str(item.get(key) or "") for key in ("rule_id", "scope", "pattern_desc", "guidance")}
            for item in rules
        ] + [
            {key: str(item.get(key) or "") for key in ("vendor_name", "product_model", "title")}
            for item in candidates
        ]
        for index, item in enumerate(metadata):
            source = json.dumps(item, ensure_ascii=False)
            report = self.scanner.scan_text(source, file=f"harvest:{index}")
            for finding in report.findings:
                findings.append({"rule_or_field": item.get("rule_id") or item.get("vendor_name") or "",
                                 "code": finding.rule_id, "category": finding.category})
            for code, pattern in _PII_PATTERNS:
                if pattern.search(source):
                    findings.append({"rule_or_field": item.get("rule_id") or item.get("vendor_name") or "",
                                     "code": code, "category": "pii"})
        return findings

    def create_plan(self, scope: Scope, actor: ActorContext, *, final_bid: Path | str | None = None,
                    final_deviation: Path | str | None = None,
                    operation_key: str | None = None) -> dict[str, Any]:
        bid_text, bid_bytes = _safe_read(final_bid)
        dev_text, dev_bytes = _safe_read(final_deviation)
        with self.repo.open(scope, actor) as (_paths, conn, _repo):
            candidates = self._collect_candidates(conn, scope)
        rules = self._style_rule_drafts(bid_text, dev_text)
        findings = self._pii_scan(rules, candidates)
        pii_passed = 1 if not findings else 0
        plan_id = new_id("HRV")
        now = iso()
        plan = {
            "plan_id": plan_id, "project_id": scope.project_id, "lot_id": scope.lot_id,
            "status": "draft", "final_bid": str(final_bid or ""),
            "final_bid_sha256": hashlib.sha256(bid_bytes).hexdigest() if bid_bytes is not None else None,
            "final_deviation": str(final_deviation or ""),
            "final_deviation_sha256": hashlib.sha256(dev_bytes).hexdigest() if dev_bytes is not None else None,
            "candidate_assets": candidates, "style_rule_drafts": rules,
            "pii_scan_passed": pii_passed, "pii_findings": findings,
            "commit_receipt": {}, "created_by": actor.operator,
            "confirmed_by": None, "confirmed_at": None,
            "created_at": now, "updated_at": now,
            "dry_run": True,
        }
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            conn.execute(
                "INSERT INTO project_harvest_plans(project_id,lot_id,plan_id,status,final_bid_path,"
                "final_bid_sha256,final_deviation_path,final_deviation_sha256,candidate_assets_json,"
                "style_rule_drafts_json,pii_scan_passed,pii_findings_json,commit_receipt_json,"
                "created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (scope.project_id, scope.lot_id, plan_id, "draft", plan["final_bid"],
                 plan["final_bid_sha256"], plan["final_deviation"],
                 plan["final_deviation_sha256"], json_dump(candidates), json_dump(rules),
                 pii_passed, json_dump(findings), "{}", actor.operator, now, now))
        return plan

    def harvest(self, scope: Scope, actor: ActorContext, *, final_bid: Path | str | None = None,
                final_deviation: Path | str | None = None) -> dict[str, Any]:
        return self.create_plan(scope, actor, final_bid=final_bid, final_deviation=final_deviation)

    def _load_plan(self, conn, scope: Scope, plan_id: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM project_harvest_plans WHERE project_id=? AND lot_id=? AND plan_id=?",
            (scope.project_id, scope.lot_id, plan_id)).fetchone()
        if row is None:
            raise NotFoundError("结项反哺计划不存在", field="plan_id")
        return {
            "plan_id": str(row["plan_id"]), "project_id": scope.project_id, "lot_id": scope.lot_id,
            "status": str(row["status"]), "final_bid": str(row["final_bid_path"] or ""),
            "final_bid_sha256": row["final_bid_sha256"],
            "final_deviation": str(row["final_deviation_path"] or ""),
            "final_deviation_sha256": row["final_deviation_sha256"],
            "candidate_assets": json_load(row["candidate_assets_json"], []) or [],
            "style_rule_drafts": json_load(row["style_rule_drafts_json"], []) or [],
            "pii_scan_passed": bool(row["pii_scan_passed"]),
            "pii_findings": json_load(row["pii_findings_json"], []) or [],
            "commit_receipt": json_load(row["commit_receipt_json"], {}) or {},
            "created_by": str(row["created_by"]), "confirmed_by": row["confirmed_by"],
            "confirmed_at": row["confirmed_at"], "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def confirm_plan(self, scope: Scope, actor: ActorContext, plan_id: str) -> dict[str, Any]:
        from core.storage.db import ProjectPaths
        from core.storage.worldirs import read_work_bytes

        with self.repo.open(scope, actor) as (_paths, conn, _repo):
            plan = self._load_plan(conn, scope, plan_id)
        if plan["status"] != "draft":
            raise InvalidStateError("仅待确认的结项反哺计划可以确认", code="INVALID_STATE",
                                    field="plan_id", details={"status": plan["status"]})
        if not plan["pii_scan_passed"]:
            raise InvalidStateError("结项反哺计划未通过 PII 脱敏门禁，禁止确认入池",
                                    code="HARVEST_PLAN_PII_BLOCKED", field="plan_id",
                                    details={"pii_findings": plan["pii_findings"][:20]})
        paths = ProjectPaths.for_project(self.core.projects_root, scope.project_id)
        asset_ids: list[str] = []
        skipped_assets: list[dict[str, Any]] = []
        for candidate in plan["candidate_assets"]:
            if not isinstance(candidate, dict):
                continue
            rel = str(candidate.get("relative_path") or "")
            file_bytes = None
            if rel:
                try:
                    file_bytes = read_work_bytes(paths, scope.lot_id, Path(rel).name)
                except Exception:
                    file_bytes = None
            if file_bytes is None:
                skipped_assets.append({"title": candidate.get("title"), "reason": "source_missing"})
                continue
            try:
                added = self.core.workbench.assets.add(
                    vendor_name=str(candidate.get("vendor_name") or ""),
                    product_model=str(candidate.get("product_model") or "通用产品"),
                    asset_type=str(candidate.get("asset_type") or "other_public"),
                    title=str(candidate.get("title") or "原厂材料"),
                    file_bytes=file_bytes,
                    filename=str(candidate.get("title") or "asset.bin"),
                    valid_from=candidate.get("valid_from"),
                    valid_until=candidate.get("valid_until"),
                    covered_models=list(candidate.get("covered_models") or []),
                    verified_specs=dict(candidate.get("verified_specs") or {}),
                    source_project_id=scope.project_id,
                    created_by=actor.operator,
                    scan_traces=True,
                )
                asset_ids.append(str(added.get("asset_id") or ""))
            except Exception as exc:
                skipped_assets.append({"title": candidate.get("title"), "reason": type(exc).__name__})
        rules_payload = {
            "plan_id": plan_id, "project_id": scope.project_id, "lot_id": scope.lot_id,
            "confirmed_by": actor.operator, "confirmed_at": iso(),
            "style_version": "v1.5.0", "rules": plan["style_rule_drafts"],
        }
        rules_path = Path(self.core.projects_root) / ".assets" / "learned_style_rules.yaml"
        self._write_learned_rules(rules_path, rules_payload)
        receipt = {
            "plan_id": plan_id, "asset_ids": asset_ids, "skipped_assets": skipped_assets,
            "rules_file": str(rules_path), "rule_ids": [item.get("rule_id") for item in plan["style_rule_drafts"]],
            "rule_count": len(plan["style_rule_drafts"]), "pii_scan_passed": True,
            "confirmed_at": rules_payload["confirmed_at"], "confirmed_by": actor.operator,
        }
        now = iso()
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            updated = conn.execute(
                "UPDATE project_harvest_plans SET status='confirmed',confirmed_by=?,confirmed_at=?,"
                "commit_receipt_json=?,updated_at=? WHERE project_id=? AND lot_id=? AND plan_id=? "
                "AND status='draft' AND pii_scan_passed=1",
                (actor.operator, now, json_dump(receipt), now,
                 scope.project_id, scope.lot_id, plan_id))
            if int(getattr(updated, "rowcount", 0) or 0) != 1:
                raise InvalidStateError("结项反哺计划状态已变化", code="INVALID_STATE", field="plan_id")
        return {"plan_id": plan_id, "status": "confirmed", "confirmed": True, **receipt}

    def _write_learned_rules(self, path: Path, payload: dict[str, Any]) -> None:
        import tempfile
        directory = path.parent
        if directory.is_symlink():
            raise InvalidStateError("学习规则目录不允许符号链接", code="INVALID_STATE")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        existing_plans: list[dict[str, Any]] = []
        if path.exists():
            if path.is_symlink() or not path.is_file():
                raise InvalidStateError("学习规则文件不安全", code="INVALID_STATE")
            try:
                parsed = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict) and isinstance(parsed.get("plans"), list):
                    existing_plans = [item for item in parsed["plans"] if isinstance(item, dict)]
            except Exception:
                existing_plans = []
        existing_plans = [item for item in existing_plans if item.get("plan_id") != payload["plan_id"]]
        existing_plans.append(payload)
        merged = {"version": 1, "style_version": "v1.5.0", "plans": existing_plans}
        content = json_dumps_yaml(merged)
        fd, temp_name = tempfile.mkstemp(prefix=".rules-", dir=str(directory))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
            os.chmod(path, 0o600)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    def reject_plan(self, scope: Scope, actor: ActorContext, plan_id: str) -> dict[str, Any]:
        now = iso()
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            plan = self._load_plan(conn, scope, plan_id)
            if plan["status"] != "draft":
                raise InvalidStateError("仅待确认的结项反哺计划可以驳回", code="INVALID_STATE",
                                        field="plan_id", details={"status": plan["status"]})
            conn.execute(
                "UPDATE project_harvest_plans SET status='rejected',confirmed_by=?,confirmed_at=?,"
                "updated_at=? WHERE project_id=? AND lot_id=? AND plan_id=? AND status='draft'",
                (actor.operator, now, now, scope.project_id, scope.lot_id, plan_id))
        return {"plan_id": plan_id, "status": "rejected", "rejected": True,
                "confirmed_by": actor.operator, "confirmed_at": now}


def json_dumps_yaml(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
