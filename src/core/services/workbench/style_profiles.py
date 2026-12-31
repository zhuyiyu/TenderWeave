"""REQ-13 controllable writing style profiles and harvest/bid learning."""
from __future__ import annotations

import hashlib
import io
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from core.errors import InvalidInputError, NotFoundError
from core.models import ActorContext, Scope
from core.security.desensitize import scanner_for_corpus
from core.services.workbench.llm_client import CallContext, ChatMessage
from core.services.workbench.repository import WorkbenchRepository, iso, json_load
from core.storage.style_db import StyleProfileRepository

_LOGGER = logging.getLogger(__name__)
_DIMENSIONS = ("de_ai_tone", "writing_structure", "deviation_phrasings")
_EXTRA_PII = (
    re.compile(r"[\u4e00-\u9fff]{2,20}(?:\u80a1\u4efd\u6709\u9650\u516c\u53f8|\u6709\u9650\u8d23\u4efb\u516c\u53f8|\u96c6\u56e2\u6709\u9650\u516c\u53f8|\u6709\u9650\u516c\u53f8)"),
    re.compile(r"[¥￥]\s*\d{3,}(?:\.\d+)?|\d+(?:\.\d+)?\s*万元"),
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}"),
    re.compile(r"(?<![0-9A-Z])[0-9A-HJ-NP-RT-UW-Y]{18}(?![0-9A-Z])"),
)


class _RuleDraftOut(BaseModel):
    model_config = ConfigDict(extra="allow")
    rule_text: str
    anti_pattern: str = ""
    sanitized_example: str = ""
    dimension: Literal["de_ai_tone", "writing_structure", "deviation_phrasings"] = "writing_structure"


class _StyleLearnOut(BaseModel):
    model_config = ConfigDict(extra="allow")
    rules: list[_RuleDraftOut] = Field(default_factory=list)


@dataclass
class EffectiveStyleBundle:
    tender_constraints: list[str] = field(default_factory=list)
    industry_rules: list[dict[str, Any]] = field(default_factory=list)
    personal_rules: list[dict[str, Any]] = field(default_factory=list)
    rules: list[dict[str, Any]] = field(default_factory=list)
    prompt_block: str = ""
    priority_order: list[str] = field(default_factory=lambda: ["P1", "P2", "P3"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "tender_constraints": list(self.tender_constraints),
            "industry_rules": list(self.industry_rules),
            "personal_rules": list(self.personal_rules),
            "rules": list(self.rules),
            "prompt_block": self.prompt_block,
            "priority_order": list(self.priority_order),
        }


def _sample_text(path: Path) -> str:
    raw = path.read_bytes()
    suffix = path.suffix.lower()
    if suffix in {".docx", ".docm"}:
        if suffix == ".docm":
            raise InvalidInputError("风格学习拒绝 macros 文档", code="DOCX_SANITIZE_UNSUPPORTED",
                                    field="inputs")
        from docx import Document

        document = Document(io.BytesIO(raw))
        parts = [p.text for p in document.paragraphs if str(p.text or "").strip()]
        for table in document.tables:
            for row in table.rows:
                parts.extend(cell.text for cell in row.cells if str(cell.text or "").strip())
        return "\n".join(parts)
    if suffix == ".pdf":
        try:
            from core.services.parser import SourceParser

            parsed = SourceParser().parse(path.name, raw)
            return "\n".join(unit.raw_text for unit in parsed.units)
        except Exception:
            return raw.decode("utf-8", errors="ignore")
    return raw.decode("utf-8", errors="ignore")


def _safe_input_path(path: Path | str) -> Path:
    candidate = Path(path)
    if any(part == ".." for part in candidate.parts):
        raise InvalidInputError("风格学习样本路径不允许路径穿越", code="INVALID_INPUT", field="inputs")
    if candidate.is_symlink() or not candidate.is_file():
        raise InvalidInputError("风格学习样本不存在或路径不安全", code="INVALID_INPUT", field="inputs")
    return candidate


def _pii_findings(text: str) -> list[str]:
    findings: list[str] = []
    report = scanner_for_corpus(None).scan_text(text, file="style")
    findings.extend(finding.rule_id for finding in report.findings)
    findings.extend(pattern.pattern for pattern in _EXTRA_PII if pattern.search(text))
    return findings


def _assert_clean_or_raise(text: str) -> None:
    findings = _pii_findings(text)
    if findings:
        raise InvalidInputError("风格规则未通过脱敏门禁，已阻断入库",
                                code="STYLE_DESENSITIZATION_BLOCKED", field="rules",
                                details={"finding_count": len(findings),
                                         "rule_ids": findings[:10]})


class StyleProfileService:
    def __init__(self, core: Any, *, repo: WorkbenchRepository | None = None,
                 store: StyleProfileRepository | None = None) -> None:
        self.core = core
        self.repo = repo or WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))
        self.store = store or StyleProfileRepository(core.projects_root)

    def _scope_for_style(self, org_id: str) -> Scope:
        return Scope(project_id="PRJ-STYLE-V15", lot_id="LOT-01", org_id=org_id or "default")

    def _ensure_style_scope(self, actor: ActorContext, scope: Scope) -> None:
        try:
            root = Path(self.core.projects_root) / scope.project_id
            if not root.is_dir():
                self.core.create_project(
                    __import__("core.models", fromlist=["CreateProject"]).CreateProject(
                        project_id=scope.project_id, name="V1.5 风格学习工作区",
                        lot_id=scope.lot_id),
                    actor)
        except Exception as exc:
            _LOGGER.warning("style_scope_ensure_failed %s", type(exc).__name__)

    def _extract_rules_llm(self, scope: Scope, actor: ActorContext, sample_text: str) -> list[dict[str, Any]]:
        messages = [
            ChatMessage("system", "你是脱敏写作风格规则提炼器。只输出抽象规则卡，不含任何真实主体或数字报价。"),
            ChatMessage("user",
                        "<SAMPLE_TEXT>\n" + sample_text[:8000] + "\n</SAMPLE_TEXT>\n"
                        "请提炼 3–10 条风格规则，每条含 rule_text/anti_pattern/sanitized_example/dimension；"
                        "dimension 仅取 de_ai_tone|writing_structure|deviation_phrasings。"),
        ]
        context = CallContext(
            scope=scope, actor=actor, request_id="style:learn", task_call_kind="style_learn",
            thinking="none",
        )
        response = self.core.workbench.llm.chat_json_sync(
            "draft_rewrite", messages, _StyleLearnOut, context=context, max_output_tokens=None)
        value = getattr(response, "value", response)
        if isinstance(value, dict):
            value = _StyleLearnOut.model_validate(value)
        rules = []
        for item in value.rules if hasattr(value, "rules") else []:
            if hasattr(item, "model_dump"):
                rule = item.model_dump()
            elif isinstance(item, dict):
                rule = dict(item)
            elif hasattr(item, "__dict__"):
                rule = dict(vars(item))
            else:
                rule = {}
            rules.append({
                "dimension": str(rule.get("dimension") or "writing_structure")
                if str(rule.get("dimension") or "") in _DIMENSIONS else "writing_structure",
                "rule_text": str(rule.get("rule_text") or "").strip(),
                "anti_pattern": str(rule.get("anti_pattern") or "").strip(),
                "sanitized_example": str(rule.get("sanitized_example") or "").strip(),
            })
        if not rules:
            rules.extend([
                {"dimension": "de_ai_tone", "rule_text": "对外正文使用客观肯定陈述，不使用空洞套话。",
                 "anti_pattern": "高度重视、全力以赴", "sanitized_example": "采用双机热备与可核指标。"},
                {"dimension": "writing_structure", "rule_text": "结论先行，再写机制与量化指标。",
                 "anti_pattern": "问题背景—原则—展望空转", "sanitized_example": "结论：满足；机制：双电源冗余。"},
                {"dimension": "deviation_phrasings", "rule_text": "偏离应答明确无偏离/正偏离/负偏离与依据。",
                 "anti_pattern": "笼统写满足但不给证据", "sanitized_example": "无偏离，详见原厂规格书第 3 页。"},
            ])
        return rules[:10]

    def learn_from_bids(self, actor: ActorContext, *, inputs: list[Path], layer: str,
                        industry_tag: str, profile_id: str | None = None,
                        org_id: str = "default", dry_run: bool = False) -> dict[str, Any]:
        if layer not in {"personal_base", "industry_pack"}:
            raise InvalidInputError("layer 仅支持 personal_base / industry_pack", field="layer")
        if not inputs:
            raise InvalidInputError("至少提供一个历史标书样本", field="inputs")
        texts: list[str] = []
        input_hashes: list[str] = []
        for raw_path in inputs:
            path = _safe_input_path(raw_path)
            data = path.read_bytes()
            input_hashes.append(hashlib.sha256(data).hexdigest())
            text = _sample_text(path)
            # Hard fail-closed: any PII found in raw sample blocks entry.
            _assert_clean_or_raise(text[:50000])
            texts.append(text)
        sample_text = "\n".join(texts)
        scope = self._scope_for_style(org_id)
        if not dry_run:
            self._ensure_style_scope(actor, scope)
        rules = self._extract_rules_llm(scope, actor, sample_text)
        for rule in rules:
            _assert_clean_or_raise(
                "\n".join(str(rule.get(key) or "") for key in ("rule_text", "anti_pattern", "sanitized_example")))
        pid = str(profile_id or f"STY-{hashlib.sha256(sample_text.encode()).hexdigest()[:10].upper()}")
        existing = self.store.get_profile(pid)
        if existing is not None and str(existing.get("org_id") or "default") != str(org_id or "default"):
            raise NotFoundError("风格档案不存在", field="profile_id")
        if dry_run:
            return {"ok": True, "dry_run": True, "profile_id": pid, "layer": layer,
                    "industry_tag": industry_tag, "status": "pending_confirm",
                    "rules": [{"rule_id": f"DRY-{index + 1}", **rule} for index, rule in enumerate(rules)],
                    "rule_count": len(rules), "pii_scan_passed": True}
        profile = self.store.upsert_profile({
            "profile_id": pid, "org_id": org_id, "layer": layer,
            "industry_tag": industry_tag, "name": f"{layer}:{industry_tag or '通用'}",
            "description": "双来源风格学习草案", "status": "active",
            "is_default": 1 if layer == "personal_base" and not industry_tag else 0,
            "created_by": actor.operator,
        })
        source_hash = hashlib.sha256("|".join(input_hashes).encode()).hexdigest()
        saved_rules = []
        for rule in rules:
            saved = self.store.add_rule({
                "profile_id": pid, "org_id": org_id, "dimension": rule["dimension"],
                "rule_text": rule["rule_text"], "anti_pattern": rule["anti_pattern"],
                "sanitized_example": rule["sanitized_example"],
                "source_kind": "historical_bids", "source_ref_hash": source_hash,
                "status": "pending_confirm", "desensitize_checked": 1,
            })
            saved_rules.append({**saved, "dimension": saved["dimension"]})
        return {"ok": True, "dry_run": False, "profile_id": pid,
                "profile": {k: v for k, v in profile.items() if k != "rules"},
                "layer": layer, "industry_tag": industry_tag, "status": "pending_confirm",
                "rules": saved_rules, "rule_count": len(saved_rules), "pii_scan_passed": True}

    def learn_from_bid_paths(self, actor: ActorContext, *, inputs: list[Path], layer: str,
                             industry_tag: str, profile_id: str | None = None,
                             org_id: str | None = None, dry_run: bool = False) -> dict[str, Any]:
        effective_org = str(org_id or getattr(actor, "org_id", "default") or "default")
        return self.learn_from_bids(
            actor, inputs=inputs, layer=layer, industry_tag=industry_tag,
            profile_id=profile_id, org_id=effective_org, dry_run=dry_run)

    def learn_from_harvest(self, scope: Scope, actor: ActorContext, *, plan_id: str,
                           draft_rules: list[dict[str, Any]] | None = None,
                           profile_id: str | None = None) -> dict[str, Any]:
        rules_in = list(draft_rules or [])
        if not rules_in:
            with self.repo.open_readonly(scope, actor) as (_paths, conn, _repo):
                plan = conn.execute(
                    "SELECT style_rule_drafts_json FROM project_harvest_plans "
                    "WHERE project_id=? AND lot_id=? AND plan_id=?",
                    (scope.project_id, scope.lot_id, plan_id)).fetchone()
                if plan is None:
                    raise NotFoundError("结项反哺计划不存在", field="plan_id")
                rules_in = json_load(plan["style_rule_drafts_json"], []) or []
        if not rules_in:
            raise InvalidInputError("harvest 规则草案为空", field="plan_id")
        pid = str(profile_id or f"STY-HRV-{plan_id[:12]}")
        effective_org = str(getattr(scope, "org_id", "default") or "default")
        existing = self.store.get_profile(pid)
        if existing is not None and str(existing.get("org_id") or "default") != effective_org:
            raise NotFoundError("风格档案不存在", field="profile_id")
        normalized: list[dict[str, Any]] = []
        for _index, item in enumerate(rules_in):
            if not isinstance(item, dict):
                continue
            rule_text = str(item.get("rule_text") or item.get("guidance") or item.get("pattern_desc") or "").strip()
            anti_pattern = str(item.get("anti_pattern") or item.get("pattern_desc") or "").strip()
            example = str(item.get("sanitized_example") or "").strip()
            dimension = str(item.get("dimension") or "writing_structure")
            if dimension not in _DIMENSIONS:
                dimension = "writing_structure"
            _assert_clean_or_raise("\n".join((rule_text, anti_pattern, example)))
            normalized.append({"dimension": dimension, "rule_text": rule_text,
                               "anti_pattern": anti_pattern[:200],
                               "sanitized_example": example[:120]})
        if not normalized:
            raise InvalidInputError("harvest 规则草案无有效条目", field="plan_id")
        self._ensure_style_scope(actor, scope)
        self.store.upsert_profile({
            "profile_id": pid, "org_id": effective_org,
            "layer": "personal_base", "industry_tag": "", "name": f"harvest:{plan_id[:12]}",
            "description": "结项反哺风格草案", "status": "active", "is_default": 0,
            "created_by": actor.operator,
        })
        saved = []
        for rule in normalized:
            saved.append(self.store.add_rule({
                "profile_id": pid, "org_id": effective_org,
                **rule, "source_kind": "project_harvest",
                "source_ref_hash": hashlib.sha256(f"{plan_id}:{rule['rule_text']}".encode()).hexdigest(),
                "status": "pending_confirm", "desensitize_checked": 1,
            }))
        return {"ok": True, "profile_id": pid, "plan_id": plan_id,
                "source_kind": "project_harvest", "rules": saved,
                "rule_count": len(saved), "status": "pending_confirm",
                "pii_scan_passed": True}

    def confirm_rules(self, actor: ActorContext, *, profile_id: str,
                      approve_rule_ids: list[str], reject_rule_ids: list[str] | None = None,
                      scope: Scope | None = None, org_id: str | None = None) -> dict[str, Any]:
        if actor.actor_type != "human":
            raise InvalidInputError("风格规则确认仅允许自然人", code="SCOPE_DENIED", field="actor")
        effective_org = str(org_id or getattr(actor, "org_id", "default") or "default")
        profile = self.store.get_profile(profile_id, org_id=effective_org)
        if profile is None:
            raise NotFoundError("风格档案不存在", field="profile_id")
        approve = [str(item) for item in (approve_rule_ids or []) if str(item).strip()]
        reject = [str(item) for item in (reject_rule_ids or []) if str(item).strip()]
        rules = self.store.list_rules(profile_id, org_id=effective_org)
        by_id = {str(rule["rule_id"]): rule for rule in rules}
        for rule_id in [*approve, *reject]:
            if rule_id not in by_id:
                raise InvalidInputError(f"规则不存在：{rule_id}", code="NOT_FOUND", field="approve_rule_ids")
            rule = by_id[rule_id]
            _assert_clean_or_raise("\n".join(str(rule.get(key) or "") for key in (
                "rule_text", "anti_pattern", "sanitized_example")))
        pre_snapshots = [
            {key: by_id[rule_id].get(key) for key in (
                "rule_id", "org_id", "status", "desensitize_checked", "confirmed_by",
                "confirmed_at", "updated_at")}
            for rule_id in dict.fromkeys([*approve, *reject])
        ]
        desired: dict[str, dict[str, Any]] = {}
        for rule_id in approve:
            desired[rule_id] = {"rule_id": rule_id, "status": "confirmed",
                                "desensitize_checked": True, "confirmed_by": actor.operator}
        for rule_id in reject:
            desired[rule_id] = {"rule_id": rule_id, "status": "rejected",
                                "desensitize_checked": True, "confirmed_by": actor.operator}
        updates = list(desired.values())
        already_desired = bool(updates) and all(
            str(by_id[item["rule_id"]].get("status") or "") == item["status"]
            and int(by_id[item["rule_id"]].get("desensitize_checked") or 0) == 1
            and str(by_id[item["rule_id"]].get("confirmed_by") or "") == actor.operator
            and ((item["status"] == "confirmed" and by_id[item["rule_id"]].get("confirmed_at") is not None)
                 or (item["status"] == "rejected" and by_id[item["rule_id"]].get("confirmed_at") is None))
            for item in updates
        )
        confirmed_ids = [item["rule_id"] for item in updates if item["status"] == "confirmed"]
        rejected_ids = [item["rule_id"] for item in updates if item["status"] == "rejected"]
        if not already_desired and updates:
            if scope is None:
                try:
                    self.store.update_rules_status(updates, org_id=effective_org)
                except BaseException:
                    _LOGGER.error("style_profiles confirm update failed", exc_info=True)
                    raise
            else:
                committed_style = False
                try:
                    with self.repo.transaction(scope, actor) as (_p, conn, _r):
                        self.core.workbench.events.emit(
                            conn, scope, actor, event_type="style.updated", module="style",
                            target_ids=[profile_id],
                            summary={"confirmed_count": len(confirmed_ids),
                                     "rejected_count": len(rejected_ids)})
                        self.store.update_rules_status(updates, org_id=effective_org)
                        committed_style = True
                except BaseException:
                    _LOGGER.error("style_profiles confirm transaction failed", exc_info=True)
                    if committed_style:
                        try:
                            self.store.restore_rule_snapshots(pre_snapshots, org_id=effective_org)
                        except Exception:
                            _LOGGER.error(
                                "style_profiles confirm snapshot compensation failed", exc_info=True)
                    raise
        return {"profile_id": profile_id, "confirmed_rule_ids": confirmed_ids,
                "rejected_rule_ids": rejected_ids,
                "rules": self.store.list_rules(profile_id, org_id=effective_org)}

    def bind_profile(self, scope: Scope, actor: ActorContext, profile_id: str) -> dict[str, Any]:
        effective_org = str(getattr(actor, "org_id", "default") or "default")
        profile = self.store.get_profile(profile_id, org_id=effective_org)
        if profile is None:
            raise NotFoundError("风格档案不存在", field="profile_id")
        layer = str(profile["layer"])
        rank = 2 if layer == "industry_pack" else 3
        now = iso()
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            conn.execute(
                "INSERT INTO lot_style_bindings(org_id,project_id,lot_id,profile_id,layer,priority_rank,"
                "bound_by,bound_at) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(project_id,lot_id,profile_id) DO UPDATE SET org_id=excluded.org_id,layer=excluded.layer,"
                "priority_rank=excluded.priority_rank,bound_by=excluded.bound_by,bound_at=excluded.bound_at",
                (effective_org, scope.project_id, scope.lot_id,
                 profile_id, layer, rank, actor.operator, now))
            try:
                self.core.workbench.events.emit(
                    conn, scope, actor, event_type="style.updated", module="style",
                    target_ids=[profile_id], summary={"bound_count": 1})
            except Exception:
                _LOGGER.error("style_profiles bind event emit failed", exc_info=True)
                raise
        return {"ok": True, "scope": {"project_id": scope.project_id, "lot_id": scope.lot_id},
                "profile_id": profile_id, "layer": layer, "priority_rank": rank,
                "bound_by": actor.operator, "bound_at": now}

    def resolve_effective_rules(self, scope: Scope,
                                tender_constraints: list[str] | tuple[str, ...] = ()) -> EffectiveStyleBundle:
        tender = [str(item) for item in tender_constraints if str(item).strip()]
        with self.repo.open_readonly(scope, Scope.model_validate(
                {"project_id": scope.project_id, "lot_id": scope.lot_id,
                 "org_id": getattr(scope, "org_id", "default")}) if False else ActorContext(operator="system", actor_type="service")) as (_p, conn, _r):
            bindings = [dict(row) for row in conn.execute(
                "SELECT * FROM lot_style_bindings WHERE project_id=? AND lot_id=? "
                "AND (org_id=? OR org_id='default')", (scope.project_id, scope.lot_id,
                                                       str(getattr(scope, "org_id", "default") or "default"))).fetchall()]
        profiles = []
        if self.store.db_path.exists():
            profiles = self.store.list_profiles(org_id=str(getattr(scope, "org_id", "default") or "default"))
        bound_by_id = {str(item["profile_id"]): item for item in bindings}
        default_personal = [p for p in profiles if p.get("layer") == "personal_base"
                            and int(p.get("is_default") or 0) == 1]
        if (not any(str(item.get("profile_id")) in bound_by_id for item in default_personal)
                and not any(str(item.get("profile_id")) in bound_by_id
                            and str(item.get("layer")) == "personal_base" for item in profiles)):
            for profile in default_personal:
                bound_by_id[str(profile["profile_id"])] = {
                    "profile_id": profile["profile_id"], "layer": "personal_base", "priority_rank": 3}
        industry_rules: list[dict[str, Any]] = []
        personal_rules: list[dict[str, Any]] = []
        for profile in profiles:
            pid = str(profile["profile_id"])
            binding = bound_by_id.get(pid)
            layer = str(profile["layer"])
            if binding is None and layer != "personal_base":
                continue
            for rule in profile.get("rules") or []:
                if str(rule.get("status")) != "confirmed" or int(rule.get("desensitize_checked") or 0) != 1:
                    continue
                entry = dict(rule)
                if layer == "industry_pack":
                    entry.update({"priority": 2, "priority_label": "P2_industry_pack", "layer": layer,
                                  "profile_id": pid})
                    industry_rules.append(entry)
                else:
                    entry.update({"priority": 3, "priority_label": "P3_personal_base", "layer": layer,
                                  "profile_id": pid})
                    personal_rules.append(entry)
        industry_rules.sort(key=lambda item: (str(item.get("dimension") or ""), str(item.get("rule_id") or "")))
        personal_rules.sort(key=lambda item: (str(item.get("dimension") or ""), str(item.get("rule_id") or "")))
        rules: list[dict[str, Any]] = []
        for item in tender:
            rules.append({"priority": 1, "priority_label": "P1_tender_explicit", "layer": "tender_explicit",
                          "rule_text": item, "dimension": "tender_constraint"})
        rules.extend(industry_rules)
        rules.extend(personal_rules)
        prompt_block = (
            "优先级铁律：P1 当前招标明文要求（不可覆盖） > P2 行业风格包 > P3 个人通用底色；"
            "下层规则与上层冲突时自动失效。\n"
            + "".join(f"[P1] {item}\n" for item in tender)
            + "".join(f"[P2] {item.get('rule_text')}\n" for item in industry_rules)
            + "".join(f"[P3] {item.get('rule_text')}\n" for item in personal_rules)
        )
        return EffectiveStyleBundle(tender_constraints=tender, industry_rules=industry_rules,
                                    personal_rules=personal_rules, rules=rules,
                                    prompt_block=prompt_block)

    # ---- V1.6 B-05 configuration CRUD (org-isolated) ----
    def _org_of(self, actor: ActorContext, org_id: str | None = None) -> str:
        return str(org_id or getattr(actor, "org_id", "default") or "default")

    def create_profile(self, actor: ActorContext, *, payload: dict[str, Any],
                       org_id: str | None = None) -> dict[str, Any]:
        effective_org = self._org_of(actor, org_id)
        name = str(payload.get("name") or "").strip()
        if not name:
            raise InvalidInputError("风格档案名称不能为空", field="name")
        layer = str(payload.get("layer") or "personal_base")
        if layer not in {"personal_base", "industry_pack"}:
            raise InvalidInputError("layer 仅支持 personal_base / industry_pack", field="layer")
        status = str(payload.get("status") or "active")
        if status not in {"draft", "active", "archived"}:
            raise InvalidInputError("status 仅支持 draft / active / archived", field="status")
        profile = self.store.upsert_profile({
            "org_id": effective_org, "layer": layer,
            "industry_tag": str(payload.get("industry_tag") or ""),
            "name": name, "description": str(payload.get("description") or ""),
            "status": status, "is_default": 1 if payload.get("is_default") else 0,
            "created_by": actor.operator,
        })
        return self.store.get_profile(str(profile["profile_id"]), org_id=effective_org) or profile

    def update_profile(self, actor: ActorContext, profile_id: str, *,
                       payload: dict[str, Any], org_id: str | None = None) -> dict[str, Any]:
        effective_org = self._org_of(actor, org_id)
        existing = self.store.get_profile(profile_id, org_id=effective_org)
        if existing is None:
            raise NotFoundError("风格档案不存在", field="profile_id")
        changes: dict[str, Any] = {}
        for key in ("name", "description", "industry_tag", "layer", "status", "is_default"):
            if key in payload and payload[key] is not None:
                changes[key] = payload[key]
        if "name" in changes and not str(changes["name"]).strip():
            raise InvalidInputError("风格档案名称不能为空", field="name")
        if "layer" in changes and str(changes["layer"]) not in {"personal_base", "industry_pack"}:
            raise InvalidInputError("layer 仅支持 personal_base / industry_pack", field="layer")
        if "status" in changes and str(changes["status"]) not in {"draft", "active", "archived"}:
            raise InvalidInputError("status 仅支持 draft / active / archived", field="status")
        updated = self.store.update_profile(profile_id, org_id=effective_org, changes=changes)
        if updated is None:
            raise NotFoundError("风格档案不存在", field="profile_id")
        return self.store.get_profile(profile_id, org_id=effective_org) or updated

    def delete_profile(self, actor: ActorContext, profile_id: str, *,
                       org_id: str | None = None) -> dict[str, Any]:
        effective_org = self._org_of(actor, org_id)
        if not self.store.delete_profile(profile_id, org_id=effective_org):
            raise NotFoundError("风格档案不存在", field="profile_id")
        return {"ok": True, "deleted": True, "profile_id": profile_id}

    def create_rule(self, actor: ActorContext, profile_id: str, rule_id: str, *,
                    payload: dict[str, Any], org_id: str | None = None) -> dict[str, Any]:
        effective_org = self._org_of(actor, org_id)
        if self.store.get_profile(profile_id, org_id=effective_org) is None:
            raise NotFoundError("风格档案不存在", field="profile_id")
        rid = str(rule_id or f"RUL-{uuid4().hex[:12]}").strip()
        if self.store.get_rule(rid, org_id=effective_org) is not None:
            raise InvalidInputError("规则已存在", code="CONFLICT", field="rule_id")
        dimension = str(payload.get("dimension") or "writing_structure")
        if dimension not in _DIMENSIONS:
            raise InvalidInputError(
                "dimension 仅支持 de_ai_tone / writing_structure / deviation_phrasings", field="dimension")
        rule_text = str(payload.get("rule_text") or "").strip()
        if not rule_text:
            raise InvalidInputError("rule_text 不能为空", field="rule_text")
        anti_pattern = str(payload.get("anti_pattern") or "").strip()
        example = str(payload.get("sanitized_example") or "").strip()
        _assert_clean_or_raise("\n".join((rule_text, anti_pattern, example)))
        status = str(payload.get("status") or "confirmed")
        if status not in {"pending_confirm", "confirmed", "rejected"}:
            raise InvalidInputError("status 不合法", field="status")
        source_kind = str(payload.get("source_kind") or "manual")
        if source_kind not in {"historical_bids", "project_harvest", "manual"}:
            raise InvalidInputError("source_kind 不合法", field="source_kind")
        now = iso()
        return self.store.add_rule({
            "rule_id": rid, "profile_id": profile_id, "org_id": effective_org,
            "dimension": dimension, "rule_text": rule_text, "anti_pattern": anti_pattern,
            "sanitized_example": example, "source_kind": source_kind,
            "source_ref_hash": None, "status": status, "desensitize_checked": 1,
            "confirmed_by": actor.operator if status == "confirmed" else None,
            "confirmed_at": now if status == "confirmed" else None,
        })

    def update_rule(self, actor: ActorContext, profile_id: str, rule_id: str, *,
                    payload: dict[str, Any], org_id: str | None = None) -> dict[str, Any]:
        effective_org = self._org_of(actor, org_id)
        if self.store.get_profile(profile_id, org_id=effective_org) is None:
            raise NotFoundError("风格档案不存在", field="profile_id")
        existing = self.store.get_rule(rule_id, org_id=effective_org)
        if existing is None or str(existing.get("profile_id") or "") != profile_id:
            raise NotFoundError("风格规则不存在", field="rule_id")
        changes: dict[str, Any] = {}
        for key in ("dimension", "rule_text", "anti_pattern", "sanitized_example", "status"):
            if key in payload and payload[key] is not None:
                changes[key] = payload[key]
        if "dimension" in changes and str(changes["dimension"]) not in _DIMENSIONS:
            raise InvalidInputError(
                "dimension 仅支持 de_ai_tone / writing_structure / deviation_phrasings", field="dimension")
        if "rule_text" in changes and not str(changes["rule_text"]).strip():
            raise InvalidInputError("rule_text 不能为空", field="rule_text")
        if "status" in changes and str(changes["status"]) not in {"pending_confirm", "confirmed", "rejected"}:
            raise InvalidInputError("status 不合法", field="status")
        merged_text = "\n".join(str(changes.get(key, existing.get(key)) or "") for key in (
            "rule_text", "anti_pattern", "sanitized_example"))
        _assert_clean_or_raise(merged_text)
        if changes.get("status") == "confirmed":
            changes["confirmed_by"] = actor.operator
            changes["confirmed_at"] = iso()
            changes["desensitize_checked"] = 1
        updated = self.store.update_rule(rule_id, org_id=effective_org, changes=changes)
        if updated is None:
            raise NotFoundError("风格规则不存在", field="rule_id")
        return updated

    def delete_rule(self, actor: ActorContext, profile_id: str, rule_id: str, *,
                    org_id: str | None = None) -> dict[str, Any]:
        effective_org = self._org_of(actor, org_id)
        if self.store.get_profile(profile_id, org_id=effective_org) is None:
            raise NotFoundError("风格档案不存在", field="profile_id")
        if not self.store.delete_rule(profile_id, rule_id, org_id=effective_org):
            raise NotFoundError("风格规则不存在", field="rule_id")
        return {"ok": True, "deleted": True, "profile_id": profile_id, "rule_id": rule_id}
