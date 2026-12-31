"""Deterministic 0-LLM comparison of host-supplied external fact packs (no network, no writes)."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import ValidationError

from core.contracts.external_facts import EVIDENCE_LOCAL_REGISTERED, ExternalFactItem, ExternalFactsPack
from core.errors import (
    DomainError,
    InvalidStateError,
    NotFoundError,
    OriginalsHashMismatchError,
)
from core.models import ActorContext, Scope
from core.services.ledger import persist_evidence_in_tx, validate_source_anchor
from core.services.workbench.deviation.calibration import normalize_quantity
from core.services.workbench.events import SqliteWorkspaceEventBus, sanitize_summary
from core.services.workbench.repository import WorkbenchRepository, digest, iso, json_dump, new_id

EXIT_ALL_MATCHED, EXIT_INVALID_SOURCE, EXIT_BASELINE_MUTATION, EXIT_NEEDS_REVIEW = 0, 2, 3, 5
Conclusion = Literal["matched", "conflict", "not_found", "undetermined"]
RECEIPT_VERSION = 1
COMPARE_COMMAND = "tender.compare_external"
_AUDIT_EVENT = "external_facts_compared"
_TIMELINE_FACT_FIELDS = (
    "bid_deadline",
    "clarification_deadline",
    "submission_mode",
    "presentation_required",
    "bid_validity_days",
)


@dataclass(frozen=True)
class CurrentFact:
    """One existing project anchor fact (tender/addendum/deviation/bid draft)."""

    lot_id: str | None
    field: str
    value: str
    anchor: str
    clause_id: str | None = None
    device_key: str | None = None
    unit: str | None = None
    comparator: str | None = None
    affected_ids: tuple[str, ...] = ()


def _words(text: str) -> set[str]:
    return set(text.split())


_DATE_FIELDS = _words(
    "bid_deadline clarification_deadline deadline deadline_at delivery_date bid_open_time sign_date effective_date expiry_date"
)
_DATE_SUFFIXES = ("_deadline", "_date", "_time", "_at")
_NUMERIC_FIELDS = _words(
    "delivery_days warranty_months delivery_weeks warranty_years lead_time_days duration_days spec_param param_value capacity throughput latency_ms mtbf_hours weight power price quantity"
)
_FREE_TEXT_FIELDS = _words(
    "project_scope scope description summary requirement_text spec_text clause_text remark remarks notes content text"
)
_OP_NORMAL = {}
for _tokens, _op in (
    (("≥", ">=", "不少于", "不低于", "不小于", "至少"), ">="),
    (("≤", "<=", "不超过", "不高于", "不大于", "至多"), "<="),
    (("＞", ">", "大于", "超过", "高于"), ">"),
    (("＜", "<", "小于", "低于"), "<"),
    (("＝", "=", "==", "等于"), "=="),
):
    for _token in _tokens:
        _OP_NORMAL[_token] = _op
_OP_RE = re.compile(
    r"(>=|<=|==|≥|≤|＞|＜|＝|不少于|不低于|不小于|不超过|不高于|不大于|至少|至多|大于|超过|高于|小于|低于|等于|>|<|=)"
)
_QUANTITY_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:%|℃|[A-Za-zμ]+(?:/[A-Za-z]+)?|千兆|万兆|百兆|百g|万元|万|亿|小时|工作日|年|月|日|天)", re.I
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_COMPARATOR_NEG_RE = re.compile(
    r"(?:不得|不能|不可)(?=(?:低于|高于|少于|大于|超过|小于))"
    r"|(?<![A-Za-z])(?:not|no)\s+(?:less|more|greater|lower|bigger|smaller|fewer)\s+than(?![A-Za-z])"
    r"|(?<![A-Za-z])not\s+exceed(?:ing)?(?![A-Za-z])",
    re.I,
)
_NEGATION_RE = re.compile(
    r"不含|不包含|不支持|不具备|不具有|不提供|不接受|不满足|不符合|不适用|不允许"
    r"|未(?:含|包含|支持|具备|具有|提供|配置|满足|符合|采用|配备|内置)"
    r"|禁止|不得|不能|不可|禁用|排除|拒绝|免除|无(?!(?:线|源|损|缝|尘|故障|需|须|偿|铅|纸|人|比|限))"
    r"|(?<![A-Za-z])(?:not|no|without|exclud(?:e|es|ed|ing)|except|forbid(?:s|den)?"
    r"|prohibit(?:s|ed)?|ban(?:s|ned)?|none|never)(?![A-Za-z])",
    re.I,
)


def _opt_str(value: Any) -> str | None:
    return None if value is None else str(value).strip() or None


def _coerce_current_fact(raw: CurrentFact | Mapping[str, Any]) -> CurrentFact:
    if isinstance(raw, CurrentFact):
        return raw
    affected = raw.get("affected_ids") or ()
    if isinstance(affected, str):
        affected = (affected,)
    return CurrentFact(
        _opt_str(raw.get("lot_id")),
        str(raw.get("field") or ""),
        str(raw.get("value") or ""),
        str(raw.get("anchor") or ""),
        _opt_str(raw.get("clause_id")),
        _opt_str(raw.get("device_key")),
        _opt_str(raw.get("unit")),
        _opt_str(raw.get("comparator")),
        tuple(str(item) for item in affected),
    )


def _rejected_report(
    dry_run: bool, reasons: list[str], exit_code: int, br: Any = None, cbr: Any = None
) -> dict[str, Any]:
    out: dict[str, Any] = {"accepted": False, "dry_run": bool(dry_run), "rejected_reasons": reasons}
    out.update(recommended_exit_code=exit_code, baseline_revision=br, current_baseline_revision=cbr, comparisons=[])
    out.update(writes_performed=[], has_conflicts=False, pending_verify_count=0)
    out["summary"] = {"matched": 0, "conflict": 0, "not_found": 0, "undetermined": 0}
    return out


def _is_free_text(field: str, value: str) -> bool:
    stripped = value.strip()
    if (
        field in _FREE_TEXT_FIELDS
        or len(stripped) > 80
        or any(mark in stripped for mark in ("。", "；", ";", "！", "!", "？", "?", "\n"))
    ):
        return True
    cjk_count = len(_CJK_RE.findall(stripped))
    return cjk_count >= 12 or (any(mark in stripped for mark in ("，", "、", ",")) and cjk_count >= 6)


def _has_numeric_signal(field: str, fact: ExternalFactItem, current: CurrentFact) -> bool:
    if fact.unit or fact.comparator or current.unit or current.comparator or field in _NUMERIC_FIELDS:
        return True
    return bool(_QUANTITY_RE.search(fact.value) or _QUANTITY_RE.search(current.value))


def _parse_aware_datetime(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _resolve_comparator(fact: ExternalFactItem, current: CurrentFact) -> tuple[str | None, str | None]:
    resolved: list[str] = []
    for raw_value, explicit in ((fact.value, fact.comparator), (current.value, current.comparator)):
        match = _OP_RE.search(raw_value)
        text_op = _OP_NORMAL.get(match.group(1)) if match else None
        field_op = _OP_NORMAL.get(str(explicit).strip()) if explicit else None
        if (match and text_op is None) or (explicit and field_op is None):
            return None, "comparator_unsupported"
        if text_op and field_op and text_op != field_op:
            return None, "comparator_conflict"
        resolved.append(field_op or text_op or "==")
    return f"{resolved[0]}|{resolved[1]}", None


def _locate_anchor(
    fact: ExternalFactItem, current_facts: list[CurrentFact]
) -> tuple[CurrentFact | None, str | None, Conclusion]:
    lot_id = _opt_str(fact.lot_id)
    if lot_id is None:
        return None, "missing_lot_anchor", "undetermined"
    same_lot_field = [c for c in current_facts if c.field == fact.field and c.lot_id == lot_id]
    ext_device, ext_clause = _opt_str(fact.device_key), _opt_str(fact.clause_id)
    if not (ext_device or ext_clause):
        unkeyed = [c for c in same_lot_field if not (_opt_str(c.device_key) or _opt_str(c.clause_id))]
        keyed = [c for c in same_lot_field if _opt_str(c.device_key) or _opt_str(c.clause_id)]
        if keyed and not unkeyed:
            return None, "missing_device_key_anchor", "undetermined"
        if len(unkeyed) == 1:
            return unkeyed[0], None, "matched"
        if len(unkeyed) > 1:
            return None, "ambiguous_anchor_multiple_candidates", "undetermined"
        cross_lot = any(c.field == fact.field and c.lot_id != lot_id for c in current_facts)
        return None, ("cross_lot_or_package_mismatch" if cross_lot else "field_not_found_in_baseline"), "not_found"
    matched = [
        c
        for c in same_lot_field
        if (ext_device is None or c.device_key == ext_device) and (ext_clause is None or c.clause_id == ext_clause)
    ]
    if len(matched) == 1:
        return matched[0], None, "matched"
    if len(matched) > 1:
        return None, "ambiguous_anchor_multiple_candidates", "undetermined"
    if any(c.field == fact.field and c.lot_id != lot_id for c in current_facts) and not same_lot_field:
        return None, "cross_lot_or_package_mismatch", "not_found"
    return None, ("device_or_clause_key_not_found" if same_lot_field else "field_not_found_in_baseline"), "not_found"


def _has_negation(text: str) -> bool:
    return bool(_NEGATION_RE.search(_COMPARATOR_NEG_RE.sub(" ", text)))


def _compare_values(
    fact: ExternalFactItem, current: CurrentFact
) -> tuple[Conclusion, str | None, dict[str, Any] | None, dict[str, Any] | None]:
    field = fact.field
    if field in _DATE_FIELDS or field.endswith(_DATE_SUFFIXES):
        ext_dt, cur_dt = _parse_aware_datetime(fact.value), _parse_aware_datetime(current.value)
        if ext_dt is None or cur_dt is None:
            return "undetermined", "date_parse_or_timezone_unavailable", None, None
        norm_ext, norm_cur = {"utc": ext_dt.isoformat()}, {"utc": cur_dt.isoformat()}
        if ext_dt == cur_dt:
            return "matched", None, norm_ext, norm_cur
        return "conflict", "deadline_datetime_mismatch", norm_ext, norm_cur
    if _has_numeric_signal(field, fact, current):
        pair, error = _resolve_comparator(fact, current)
        if error or pair is None:
            return "undetermined", error or "comparator_unsupported", None, None
        ext_comp, cur_comp = pair.split("|", 1)
        try:
            ext_qty, cur_qty = (
                normalize_quantity(fact.value, fact.unit),
                normalize_quantity(current.value, current.unit),
            )
        except ValueError:
            return "undetermined", "quantity_parse_failed", None, None
        norm_ext = {"value": ext_qty.value, "unit": ext_qty.unit, "family": ext_qty.family, "comparator": ext_comp}
        norm_cur = {"value": cur_qty.value, "unit": cur_qty.unit, "family": cur_qty.family, "comparator": cur_comp}
        if _has_negation(fact.value) != _has_negation(current.value):
            return "conflict", "polarity_mismatch", norm_ext, norm_cur
        if ext_qty.family != cur_qty.family:
            return "undetermined", "unit_family_mismatch", norm_ext, norm_cur
        tolerance = max(1e-9, abs(ext_qty.value) * 1e-9)
        if ext_comp == cur_comp and abs(ext_qty.value - cur_qty.value) <= tolerance:
            return "matched", None, norm_ext, norm_cur
        reason = "comparator_mismatch" if ext_comp != cur_comp else "numeric_value_mismatch"
        return "conflict", reason, norm_ext, norm_cur
    if _is_free_text(field, fact.value) or _is_free_text(field, current.value):
        return "undetermined", "free_text_not_deterministically_comparable", None, None
    norm_ext = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", fact.value).strip()).casefold()
    norm_cur = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", current.value).strip()).casefold()
    if norm_ext == norm_cur:
        return "matched", None, {"text": norm_ext}, {"text": norm_cur}
    return "conflict", "exact_string_mismatch", {"text": norm_ext}, {"text": norm_cur}


def _compare_one(
    pack: ExternalFactsPack, item: ExternalFactItem, current_facts: list[CurrentFact], status: str
) -> dict[str, Any]:
    source: dict[str, Any] = {
        "publisher": pack.publisher,
        "url": pack.url,
        "published_at": pack.published_at.isoformat(),
    }
    source.update(retrieved_at=pack.retrieved_at.isoformat(), source_doc_id=pack.source_doc_id)
    source.update(locator=item.locator, quote=item.quote, evidence_status=status)
    result: dict[str, Any] = {
        "field": item.field,
        "lot_id": item.lot_id,
        "clause_id": item.clause_id,
        "device_key": item.device_key,
    }
    result.update(
        external_value=item.value, current_value=None, current_anchor=None, affected_ids=[], external_source=source
    )
    result.update(
        conclusion="not_found",
        reason=None,
        verification_status=status,
        normalized_external=None,
        normalized_current=None,
    )
    result["pending_verify"] = status != EVIDENCE_LOCAL_REGISTERED
    anchor, locate_reason, locate_state = _locate_anchor(item, current_facts)
    if anchor is None:
        result["conclusion"], result["reason"] = locate_state, locate_reason
        return result
    if _opt_str(anchor.anchor) is None or _opt_str(anchor.value) is None:
        result["conclusion"], result["reason"] = "undetermined", "missing_current_anchor"
        return result
    result["current_value"], result["current_anchor"] = anchor.value, anchor.anchor
    result["affected_ids"] = list(anchor.affected_ids)
    conclusion, reason, norm_ext, norm_cur = _compare_values(item, anchor)
    result["conclusion"], result["reason"] = conclusion, reason
    result["normalized_external"], result["normalized_current"] = norm_ext, norm_cur
    return result


def compare_external_facts(
    pack: ExternalFactsPack | Mapping[str, Any],
    *,
    current_facts: Iterable[CurrentFact | Mapping[str, Any]],
    current_baseline_revision: str | int,
    registered_source_doc_ids: Iterable[str] | None = None,
    dry_run: bool = True,
    apply_to_baseline: bool = False,
) -> dict[str, Any]:
    """Compare a validated external facts pack against current baseline anchors (pure, offline)."""
    cur = current_baseline_revision
    if isinstance(pack, ExternalFactsPack):
        validated = pack
    elif isinstance(pack, Mapping):
        try:
            validated = ExternalFactsPack.model_validate(dict(pack))
        except ValidationError as exc:
            reasons = [
                f"{'.'.join(str(p) for p in err.get('loc', ())) or 'pack'}: {err.get('msg', 'invalid')}"
                for err in exc.errors()
            ]
            return _rejected_report(
                dry_run, reasons or ["invalid_external_facts_pack"], 2, pack.get("baseline_revision"), cur
            )
    else:
        return _rejected_report(dry_run, ["invalid_external_facts_pack_type"], 2, None, cur)
    if str(validated.baseline_revision) != str(cur):
        return _rejected_report(dry_run, ["stale_baseline_revision"], 2, validated.baseline_revision, cur)
    if validated.apply_to_baseline or apply_to_baseline:
        return _rejected_report(dry_run, ["baseline_mutation_forbidden"], 3, validated.baseline_revision, cur)
    status = validated.evidence_status(set(registered_source_doc_ids or ()))
    current_list = [_coerce_current_fact(raw) for raw in current_facts]
    comparisons = [_compare_one(validated, item, current_list, status) for item in validated.facts]
    counts: dict[str, int] = {"matched": 0, "conflict": 0, "not_found": 0, "undetermined": 0}
    for comparison in comparisons:
        counts[str(comparison["conclusion"])] += 1
    pending_verify_count = sum(1 for c in comparisons if c["pending_verify"])
    exit_code = (
        EXIT_ALL_MATCHED if counts["matched"] == len(comparisons) and not pending_verify_count else EXIT_NEEDS_REVIEW
    )
    out: dict[str, Any] = {
        "accepted": True,
        "dry_run": bool(dry_run),
        "rejected_reasons": [],
        "baseline_revision": validated.baseline_revision,
    }
    out.update(
        current_baseline_revision=cur, has_conflicts=counts["conflict"] > 0, pending_verify_count=pending_verify_count
    )
    out.update(recommended_exit_code=exit_code, comparisons=comparisons, writes_performed=[], summary=counts)
    return out



def _load_current_facts(conn: Any, scope: Scope, baseline_revision: int) -> list[CurrentFact]:
    from .view_and_patch import _TenderViewPatchMixin

    timeline = _TenderViewPatchMixin._timeline(conn, scope, baseline_revision)
    facts: list[CurrentFact] = []
    for field in _TIMELINE_FACT_FIELDS:
        value = timeline.get(field)
        if value is None:
            continue
        text = value.isoformat() if isinstance(value, datetime) else ("true" if value else "false") if isinstance(value, bool) else str(value)
        if text.strip():
            facts.append(CurrentFact(scope.lot_id, field, text, f"tender.timeline:{field}", unit="天" if field == "bid_validity_days" else None))
    return facts


def _rejected_with_meta(dry_run: bool, reasons: list[str], exit_code: int, br: Any = None, cbr: Any = None) -> dict[str, Any]:
    out = _rejected_report(dry_run, reasons, exit_code, br, cbr)
    out.update(receipt_version=RECEIPT_VERSION, evidence_ids=[], next_actions=[])
    return out


def _source_rejection_reason(exc: DomainError) -> str:
    field = str(getattr(exc, "field", "") or "")
    if isinstance(exc, NotFoundError):
        return "source_anchor_not_found" if field == "page_or_section" else "source_doc_id_not_found"
    if isinstance(exc, OriginalsHashMismatchError):
        return "source_hash_mismatch"
    if isinstance(exc, InvalidStateError) and field == "source_quote":
        return "source_quote_mismatch"
    return f"source_validation_failed:{exc.code}"


def _next_actions_for(report: Mapping[str, Any], scope: Scope) -> list[dict[str, Any]]:
    if report.get("has_conflicts"):
        return [
            {"action": "confirm_conflict_and_apply_addendum", "actor": "human", "reason": "外部查证与现行招标基线冲突，请人工确认后另走既有补遗命令更新基线", "suggested_command": f"gaw --json tender addendum-apply -p {scope.project_id} -l {scope.lot_id} --addendum <ADDENDUM_ID>"},
            {"action": "confirm_conflict_and_patch_timeline", "actor": "human", "reason": "外部查证与现行招标时间线冲突，请人工确认后另走既有时间线命令更新基线", "suggested_command": f"gaw --json tender timeline -p {scope.project_id} -l {scope.lot_id} --set-json '<JSON>'"},
        ]
    if int(report.get("pending_verify_count") or 0) > 0:
        return [{"action": "verify_external_excerpt_source", "actor": "human", "reason": "仅网页摘录尚未核验，需人工核验并登记本地来源后复核，不得视为已核验", "suggested_command": f"gaw --json source register --project {scope.project_id} --lot {scope.lot_id} --doc-id <DOC_ID> --source-key <KEY> --path <PATH> --operation-key <KEY>"}]
    if int(report.get("recommended_exit_code") or 0) == EXIT_NEEDS_REVIEW:
        return [{"action": "review_external_compare_findings", "actor": "human", "reason": "存在未匹配或无法确定的查证项，请人工核对后处理", "suggested_command": f"gaw --json tender view -p {scope.project_id} -l {scope.lot_id}"}]
    return []


def _allocate_evidence_id(repo: Any, scope: Scope, operation_key: str, index: int, item: ExternalFactItem) -> str:
    seed = f"{scope.project_id}|{scope.lot_id}|{operation_key}|{index}|{item.field}|{item.locator}|{item.quote}"
    base = int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16], 16) % 10**12
    for offset in range(1000):
        candidate = f"EVID-{(base + offset) % 10**12:012d}"
        if repo.find_evidence(scope, candidate) is None:
            return candidate
    raise InvalidStateError("无法分配唯一证据编号", field="evidence_id")


def _emit_tender_updated_event(workbench_repo: WorkbenchRepository, conn: Any, scope: Scope, actor: ActorContext, *, target_ids: list[str], summary: dict[str, Any]) -> None:
    if not getattr(conn, "is_postgres", False):
        SqliteWorkspaceEventBus(workbench_repo).emit(conn, scope, actor, event_type="tender.updated", module="tender", target_ids=target_ids, summary=summary)
        return
    row = conn.execute("SELECT COALESCE(MAX(revision),0)+1 AS next_revision FROM workspace_events WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)).fetchone()
    revision = int(row["next_revision"] if row is not None else 1)
    targets = [str(item) for item in (target_ids or []) if str(item).strip()][:100]
    actor_type = str(getattr(actor, "actor_type", "human") or "human")
    if actor_type not in {"human", "agent", "service", "worker"}:
        actor_type = "service"
    delegated_by = getattr(actor, "delegated_by", None)
    conn.execute(
        "INSERT INTO workspace_events(org_id,project_id,lot_id,revision,event_id,event_type,module,target_ids_json,summary_json,actor_type,actor_id,delegated_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (str(getattr(scope, "org_id", "default") or "default"), scope.project_id, scope.lot_id, revision, new_id("EVT"), "tender.updated", "tender", json_dump(targets), json_dump(sanitize_summary(summary) or {}), actor_type, str(getattr(actor, "operator", "local_user") or "local_user"), str(delegated_by) if delegated_by else None, iso()),
    )


def _evaluate_and_persist(paths: Any, conn: Any, store_repo: Any, workbench_repo: WorkbenchRepository, scope: Scope, actor: ActorContext, validated: ExternalFactsPack, operation_key: str, request_digest: str, current_revision: int, *, dry_run: bool) -> dict[str, Any]:
    current_facts = _load_current_facts(conn, scope, current_revision)
    report = compare_external_facts(validated, current_facts=current_facts, current_baseline_revision=current_revision, registered_source_doc_ids=[validated.source_doc_id] if validated.source_doc_id else [], dry_run=dry_run, apply_to_baseline=False)
    if not report["accepted"]:
        report.update(receipt_version=RECEIPT_VERSION, evidence_ids=[], next_actions=[])
        return report
    anchors: dict[int, tuple[Any, Any]] = {}
    if validated.source_doc_id:
        try:
            for index, item in enumerate(validated.facts):
                anchors[index] = validate_source_anchor(paths, store_repo, scope, source_doc_id=validated.source_doc_id, source_quote=item.quote, page_or_section=item.locator)
        except DomainError as exc:
            return _rejected_with_meta(dry_run, [_source_rejection_reason(exc)], EXIT_INVALID_SOURCE, validated.baseline_revision, current_revision)
    counts = dict(report.get("summary") or {})
    evidence_ids: list[str] = []
    comparisons = report.get("comparisons") or []
    if dry_run:
        for comparison in comparisons:
            comparison["evidence_id"] = None
    else:
        for index, comparison in enumerate(comparisons):
            evidence_id: str | None = None
            if validated.source_doc_id and index in anchors:
                source, unit = anchors[index]
                item = validated.facts[index]
                evidence_id = _allocate_evidence_id(store_repo, scope, operation_key, index, item)
                persist_evidence_in_tx(store_repo, scope, actor, evidence_id=evidence_id, source_doc_id=validated.source_doc_id, unit_id=int(unit["unit_id"]), source_quote=item.quote, locator_json={"origin": "external_compare", "field": item.field, "publisher": validated.publisher, "url": validated.url, "published_at": validated.published_at.isoformat(), "retrieved_at": validated.retrieved_at.isoformat(), "locator": item.locator, "operation_key": operation_key}, source_sha256=str(source["sha256"]), source_version=str(source["version_label"]), audit_event_type="evidence_registered", operation_key=f"{operation_key}:ev:{index + 1}", request_digest=request_digest, audit_details={"page_or_section": item.locator, "origin": "external_compare", "field": item.field})
                evidence_ids.append(evidence_id)
            comparison["evidence_id"] = evidence_id
        writes = ["workbench_commands", "evidences", "ledger_items", "audit_logs", "workspace_events"] if evidence_ids else ["workbench_commands", "audit_logs", "workspace_events"]
        store_repo.append_audit(scope=scope, event_type=_AUDIT_EVENT, target_type="tender", target_id=evidence_ids[0] if evidence_ids else operation_key, operator=actor.operator, operation_key=operation_key, request_digest=request_digest, details={"receipt_version": RECEIPT_VERSION, "baseline_revision": int(current_revision), "pack_baseline_revision": validated.baseline_revision, "summary": counts, "pending_verify_count": int(report.get("pending_verify_count") or 0), "evidence_ids": evidence_ids, "has_conflicts": bool(report.get("has_conflicts"))})
        status = "conflict" if report.get("has_conflicts") else "needs-review" if int(report.get("recommended_exit_code") or 0) == EXIT_NEEDS_REVIEW else "matched"
        _emit_tender_updated_event(workbench_repo, conn, scope, actor, target_ids=evidence_ids, summary={"command": "tender.compare-external", "status": status, "baseline_revision": int(current_revision), "matched_count": int(counts.get("matched") or 0), "conflict_count": int(counts.get("conflict") or 0), "pending_verify_count": int(report.get("pending_verify_count") or 0), "evidence_count": len(evidence_ids)})
        report["writes_performed"] = writes
    report.update(receipt_version=RECEIPT_VERSION, evidence_ids=evidence_ids, next_actions=_next_actions_for(report, scope))
    return report


def compare_external_facts_with_ledger(workbench_repo: WorkbenchRepository, scope: Scope, actor: ActorContext, *, pack: ExternalFactsPack | Mapping[str, Any], operation_key: str, dry_run: bool = True) -> dict[str, Any]:
    """Compare host-supplied external facts and (outside dry-run) persist a versioned receipt."""
    if isinstance(pack, ExternalFactsPack):
        validated = pack
    elif isinstance(pack, Mapping):
        try:
            validated = ExternalFactsPack.model_validate(dict(pack))
        except ValidationError as exc:
            reasons = [f"{'.'.join(str(p) for p in err.get('loc') or ()) or 'pack'}: {err.get('msg', 'invalid')}" for err in exc.errors()]
            return _rejected_with_meta(dry_run, reasons or ["invalid_external_facts_pack"], EXIT_INVALID_SOURCE, pack.get("baseline_revision"), None)
    else:
        return _rejected_with_meta(dry_run, ["invalid_external_facts_pack_type"], EXIT_INVALID_SOURCE)
    request = {"operation_key": operation_key, "pack": validated.model_dump(mode="json")}
    if dry_run:
        with workbench_repo.open_readonly(scope, actor) as (paths, conn, store_repo):
            row = conn.execute("SELECT baseline_revision FROM lot_workbench_state WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)).fetchone()
            current_revision = int(row["baseline_revision"]) if row is not None else 0
            return _evaluate_and_persist(paths, conn, store_repo, workbench_repo, scope, actor, validated, operation_key, "", current_revision, dry_run=True)
    request_digest = digest(request)
    with workbench_repo.transaction(scope, actor) as (paths, conn, store_repo):
        previous = workbench_repo.idempotent(conn, scope, actor, COMPARE_COMMAND, operation_key, request)
        if previous is not None:
            return previous
        current_revision = int(workbench_repo.state(conn, scope)["baseline_revision"])
        report = _evaluate_and_persist(paths, conn, store_repo, workbench_repo, scope, actor, validated, operation_key, request_digest, current_revision, dry_run=False)
        if report.get("accepted"):
            workbench_repo.remember(conn, scope, actor, COMPARE_COMMAND, operation_key, request, report)
        return report
