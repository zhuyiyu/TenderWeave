"""Envelope v2: quality gate, anomaly catalog, summary/fields context discipline."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from core.contracts.receipt import (
    ANOMALY_CATALOG, BOUND_FIELDS, EXIT_OK, EXIT_WARNINGS, EXIT_VERIFY_FAILED,
    QUALITY_FAIL, QUALITY_PASS, QUALITY_WARN, RECEIPT_KEYS, QualityGate, anomaly,
    canonical_quality_gate_for, normalize_bound, normalize_next_actions,
    normalize_quality_gate, quality_gate_for, worst_quality_gate,
)
from core.errors import InvalidInputError

__all__ = [
    "ANOMALY_CATALOG", "BOUND_FIELDS", "EXIT_OK", "EXIT_WARNINGS", "EXIT_VERIFY_FAILED",
    "EXIT_INPUT", "EXIT_HUMAN", "EXIT_SECURITY", "EXIT_UPSTREAM", "EXIT_INTERNAL",
    "QUALITY_FAIL", "QUALITY_PASS", "QUALITY_WARN", "RECEIPT_KEYS", "QualityGate",
    "anomaly", "canonical_quality_gate_for", "normalize_bound", "normalize_next_actions",
    "normalize_quality_gate", "quality_gate_for", "worst_quality_gate", "configure_envelope",
    "summary_enabled", "fields_projection", "dry_run_enabled", "build_envelope_v2",
    "apply_summary_view", "apply_field_projection", "finalize_payload", "finalize_result",
    "payload_exit_code", "validate_fields",
]

EXIT_INPUT = 2
EXIT_HUMAN = 3
EXIT_SECURITY = 3
EXIT_UPSTREAM = 4
EXIT_INTERNAL = 4
_WARNING_STATES = {"completed_with_warnings", "partial_resume_pending"}
_WARNING_ACTIONS = {"star_disqualify", "blocking"}
_REVIEW_UNVERIFIED_CODES = {"PENDING_VISUAL_VERIFICATION", "TENDER_STAR_WARNINGS_OPEN"}

_SUMMARY_ARRAYS = (
    "chapter_map", "by_status", "dispositions", "rows", "requirements", "items",
    "findings", "blocks", "chapters", "contract_checks", "reconciliation_mismatches",
    "vendor_request_list",
)
_SUMMARY_LIMIT, _FOLD_THRESHOLD = 10, 20
_MANDATORY_FIELDS = (
    "ok", "exit_code", "error_code", "message", "data", "quality_gate", "anomalies",
    "next_actions", "bound", "unreviewed_scope",
)
_BLOCKING = {"blocking", "critical", "fail", "failed", "fatal", "error", "disqualify", "disqualified"}
_WARNING = {"warning", "warn", "medium", "high", "pending", "new", "unreviewed_scope", "open", "attention"}

_SUMMARY_ENABLED, _FIELDS, _DRY_RUN = False, None, False


def configure_envelope(*, summary: bool = False, fields: str | list[str] | None = None,
                       dry_run: bool = False) -> None:
    global _SUMMARY_ENABLED, _FIELDS, _DRY_RUN
    _SUMMARY_ENABLED = bool(summary)
    if fields is None:
        _FIELDS = None
    elif isinstance(fields, str):
        _FIELDS = [item.strip() for item in fields.split(",") if item.strip()] or None
    else:
        _FIELDS = [str(item).strip() for item in fields if str(item).strip()] or None
    _DRY_RUN = bool(dry_run)


def summary_enabled() -> bool:
    return _SUMMARY_ENABLED


def fields_projection() -> list[str] | None:
    return list(_FIELDS) if _FIELDS else None


def dry_run_enabled() -> bool:
    return _DRY_RUN


def _priority(item: Any) -> int:
    if not isinstance(item, Mapping):
        return 2
    if item.get("blocking") is True or item.get("is_disqualifier") is True:
        return 0
    for field in ("severity", "level", "quality_gate", "priority", "status", "disposition", "state",
                  "classification", "result", "verdict"):
        raw = str(item.get(field) or "").strip().lower()
        if raw in _BLOCKING:
            return 0
        if raw in _WARNING:
            return 1
    return 2


def _group_counts(items: Sequence[Any]) -> dict[str, int]:
    for field in ("severity", "disposition", "status", "classification", "state",
                  "quality_gate", "code", "rule", "kind", "domain", "level"):
        if any(isinstance(item, Mapping) and item.get(field) not in (None, "") for item in items):
            counts: dict[str, int] = {}
            for item in items:
                key = str(item.get(field)) if isinstance(item, Mapping) and item.get(field) not in (None, "") else "unspecified"
                counts[key] = counts.get(key, 0) + 1
            return counts
    return {"unspecified": len(items)}


def _hint(key: str, total: int, limit: int) -> str:
    return f"{key} 共 {total} 条，已折叠仅展示前 {limit} 条（阻断项优先）；完整明细请显式读取明细/分页"


def _fold_list(key: str, values: list[Any], limit: int) -> tuple[list[Any], dict[str, Any]]:
    total = len(values)
    return sorted(values, key=_priority)[:limit], {
        f"{key}_total": total, f"{key}_count": total, f"{key}_groups": _group_counts(values),
        f"{key}_truncated": True, f"{key}_detail_hint": _hint(key, total, limit),
    }


def validate_fields(fields: str | Sequence[str]) -> list[str]:
    selectors = ([item.strip() for item in fields.split(",")] if isinstance(fields, str)
                 else [str(item).strip() for item in fields])
    for selector in selectors:
        if selector and (".." in selector or selector.startswith("/") or "\\" in selector
                         or "\x00" in selector):
            raise InvalidInputError("--fields 不允许路径穿越字符", field="fields")
    return selectors


def _collect_receipt_anomalies(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    receipts = payload.get("receipts")
    if not isinstance(receipts, Sequence) or isinstance(receipts, (str, bytes)):
        return collected
    for item in receipts:
        if not isinstance(item, Mapping):
            continue
        raw = item.get("anomalies")
        if not (isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and raw):
            result = item.get("result")
            raw = result.get("anomalies") if isinstance(result, Mapping) else None
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            collected.extend(dict(entry) for entry in raw if isinstance(entry, Mapping))
        collected.extend(_collect_receipt_anomalies(item))
    return collected


def build_envelope_v2(payload: Any, *, anomalies: Sequence[Mapping[str, Any]] | None = None,
                      next_actions: Sequence[Mapping[str, Any]] | None = None,
                      read_only: bool = False) -> dict[str, Any]:
    if hasattr(payload, "model_dump"):
        payload = payload.model_dump(mode="json")
    payload = dict(payload) if isinstance(payload, dict) else {"ok": True, "result": payload}
    existing = payload.get("anomalies")
    combined: list[dict[str, Any]] = []
    for source in (existing if isinstance(existing, list) else [],
                   _collect_receipt_anomalies(payload), anomalies or []):
        combined.extend(dict(item) for item in source if isinstance(item, Mapping))
    # Compute the worst gate from raw, unprojected data before any display folding.
    gate_inputs: list[Any] = [payload.get("quality_gate")]
    if payload.get("exit_code") == EXIT_VERIFY_FAILED:
        gate_inputs.append("FAIL")
    elif payload.get("exit_code") == EXIT_WARNINGS:
        gate_inputs.append("WARN")
    warn_level = (payload.get("exit_code") == EXIT_WARNINGS
                  or normalize_quality_gate(payload.get("quality_gate")) == "WARN")
    if payload.get("ok") is False and not warn_level:
        gate_inputs.append("FAIL")
    payload["quality_gate"] = worst_quality_gate(*gate_inputs, anomalies=combined).lower()
    payload["anomalies"] = combined
    actions = normalize_next_actions(payload.get("next_actions"))
    for item in next_actions or []:
        if isinstance(item, Mapping):
            actions.extend(normalize_next_actions([item]))
    payload["next_actions"] = actions
    payload["bound"] = normalize_bound(payload)
    if read_only:
        payload["_read_only"] = True
    return payload


def apply_summary_view(payload: Mapping[str, Any], *, limit: int = _SUMMARY_LIMIT, force: bool = False) -> dict[str, Any]:
    result = dict(payload)
    threshold = limit if force else _FOLD_THRESHOLD
    for key in _SUMMARY_ARRAYS:
        value = result.get(key)
        if isinstance(value, list):
            if len(value) > threshold:
                preview, meta = _fold_list(key, value, limit)
                result[key] = preview
                result.update(meta)
            else:
                result[f"{key}_count"] = result[f"{key}_total"] = len(value)
        elif isinstance(value, dict):
            buckets = {name: items for name, items in value.items() if isinstance(items, list)}
            if key == "by_status":
                total = sum(len(items) for items in buckets.values())
                if total > threshold:
                    updated = dict(value)
                    for name, items in buckets.items():
                        updated[name] = sorted(items, key=_priority)[:limit]
                    counts = {name: len(items) for name, items in buckets.items()}
                    result.update({
                        key: updated, "by_status_total": total, "by_status_count": total,
                        "by_status_counts": counts, "by_status_groups": counts, "by_status_truncated": True,
                        "by_status_detail_hint": _hint("by_status", total, limit),
                    })
                else:
                    result["by_status_total"] = result["by_status_count"] = total
            elif key == "dispositions":
                items = value.get("items") if isinstance(value.get("items"), list) else (
                    value.get("details") if isinstance(value.get("details"), list) else [])
                total = value.get("total") if isinstance(value.get("total"), int) else len(items)
                big = total > threshold or any(len(sub) > threshold for sub in buckets.values())
                updated = dict(value)
                if big:
                    for subkey, subval in buckets.items():
                        updated[subkey] = sorted(subval, key=_priority)[:limit]
                        updated[f"{subkey}_total"] = len(subval)
                    groups = dict(value.get("counts") or {}) or _group_counts(items)
                    updated.update({"groups": groups, "detail_hint": _hint("dispositions", total, limit)})
                    result.update({
                        key: updated, "dispositions_total": total, "dispositions_count": total,
                        "dispositions_counts": groups, "dispositions_groups": groups,
                        "dispositions_truncated": True, "dispositions_detail_hint": updated["detail_hint"],
                    })
                else:
                    result[key] = updated
                    result["dispositions_total"] = result["dispositions_count"] = total
            else:
                updated = dict(value)
                for nested_key in ("items", "rows", "chapters", "blocks", "findings"):
                    nested = value.get(nested_key)
                    if isinstance(nested, list):
                        if len(nested) > threshold:
                            updated[nested_key] = sorted(nested, key=_priority)[:limit]
                            updated[f"{nested_key}_total"] = len(nested)
                        updated["total" if nested_key in {"items", "rows"} else f"{nested_key}_count"] = len(nested)
                result[key] = updated
    anomalies = result.get("anomalies")
    if isinstance(anomalies, list):
        result["anomalies_total"] = len(anomalies)
        result["anomalies"] = sorted(anomalies, key=_priority)[:20]
    return result


def apply_field_projection(payload: Mapping[str, Any], fields: str | Sequence[str]) -> dict[str, Any]:
    selectors = validate_fields(fields)
    prepared = dict(payload)
    if (prepared.get("quality_gate") is not None or isinstance(prepared.get("anomalies"), list)
            or prepared.get("exit_code") in {EXIT_WARNINGS, EXIT_VERIFY_FAILED}):
        exit_gate = "FAIL" if prepared.get("exit_code") == EXIT_VERIFY_FAILED else (
            "WARN" if prepared.get("exit_code") == EXIT_WARNINGS else None)
        prepared["quality_gate"] = worst_quality_gate(
            prepared.get("quality_gate"), exit_gate,
            anomalies=prepared.get("anomalies") if isinstance(prepared.get("anomalies"), list) else None,
        ).lower()
    result: dict[str, Any] = {}
    for selector in selectors:
        if "." in selector:
            head, _, tail = selector.partition(".")
            if not head or not tail or "." in tail:
                continue
            source = prepared.get(head)
            if isinstance(source, Mapping) and tail in source:
                target = result.get(head)
                if not isinstance(target, dict):
                    target = {}
                    result[head] = target
                target[tail] = source[tail]
        elif selector in prepared:
            result[selector] = prepared[selector]
    for field in _MANDATORY_FIELDS:
        if field in prepared and field not in result:
            result[field] = prepared[field]
    if "unreviewed_scope" not in result:
        boundary = prepared.get("scope_boundary")
        if isinstance(boundary, Mapping) and "unreviewed_scope" in boundary:
            result["unreviewed_scope"] = boundary["unreviewed_scope"]
    return result


def finalize_payload(payload: Any, *, read_only: bool = False,
                     anomalies: Sequence[Mapping[str, Any]] | None = None,
                     next_actions: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    value = build_envelope_v2(payload, anomalies=anomalies, next_actions=next_actions, read_only=read_only)
    if _SUMMARY_ENABLED:
        value = apply_summary_view(value, force=True)
    if _FIELDS:
        value = apply_field_projection(value, _FIELDS)
    return value


def _payload_result(payload: Mapping[str, Any]) -> dict[str, Any]:
    result = payload.get("result")
    return result if isinstance(result, dict) else {}


def _payload_has_open_warnings(payload: Mapping[str, Any]) -> bool:
    """Exit 5 only for *task results*, never for a plain warnings query."""
    result = _payload_result(payload)
    task_kind = str(payload.get("kind") or result.get("kind") or "")
    warnings = payload.get("warnings") if isinstance(payload.get("warnings"), list) else []
    if task_kind != "tender_ingest" and not result and not payload.get("publish_status"):
        return False
    if payload.get("publish_status") == "completed_with_warnings" or \
            result.get("publish_status") == "completed_with_warnings":
        return True
    candidates = list(warnings) + list(result.get("warnings") or [])
    for item in candidates:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("state") or "") == "open":
            return True
        if str(item.get("severity") or "") in _WARNING_ACTIONS:
            return True
        if str(item.get("importance_level") or "") in _WARNING_ACTIONS:
            return True
    return False


def _payload_mentions_review_unverified(payload: Mapping[str, Any]) -> bool:
    if int(_payload_result(payload).get("unverified_embedded_images") or 0) > 0:
        return True
    scope = payload.get("unverified_scope") or _payload_result(payload).get("unverified_scope") or []
    for item in scope:
        if isinstance(item, Mapping) and str(item.get("reason_code") or "") in _REVIEW_UNVERIFIED_CODES:
            return True
    for item in payload.get("findings") or []:
        if isinstance(item, Mapping) and str(item.get("probe_code") or "") in _REVIEW_UNVERIFIED_CODES:
            return True
    return bool(payload.get("tender_star_warnings_open") is True)


def payload_exit_code(payload: Any) -> int:
    """Resolve the single process exit code (0/2/3/4/5/6) from a raw payload."""
    if not isinstance(payload, Mapping):
        return EXIT_OK
    data = dict(payload)
    explicit = data.get("exit_code")
    if explicit in {EXIT_INPUT, EXIT_HUMAN, EXIT_UPSTREAM} and data.get("ok") is False:
        return int(explicit)
    anomalies = data.get("anomalies") if isinstance(data.get("anomalies"), list) else []
    gate = worst_quality_gate(data.get("quality_gate"), anomalies=anomalies)
    worst = EXIT_OK
    if gate == "FAIL" or explicit == EXIT_VERIFY_FAILED:
        worst = EXIT_VERIFY_FAILED
    elif gate == "WARN" or explicit == EXIT_WARNINGS:
        worst = EXIT_WARNINGS
    if worst != EXIT_VERIFY_FAILED and (
        str(data.get("state") or "") in _WARNING_STATES
        or data.get("completed_with_warnings") is True
        or _payload_has_open_warnings(data)
        or int(data.get("unverified_embedded_images") or 0) > 0
        or _payload_mentions_review_unverified(data)
        or data.get("missing_ids") or data.get("missing_items")
    ):
        worst = EXIT_WARNINGS
    for item in data.get("receipts") or []:
        if not isinstance(item, Mapping):
            continue
        nested = payload_exit_code(item)
        if nested == EXIT_VERIFY_FAILED:
            worst = EXIT_VERIFY_FAILED
        elif nested == EXIT_WARNINGS and worst != EXIT_VERIFY_FAILED:
            worst = EXIT_WARNINGS
    return worst


def finalize_result(payload: Any, *, read_only: bool = False,
                    project_fields: bool = True) -> tuple[dict[str, Any], int]:
    """Compute exit code/ok/gate on the raw result, then apply display projections."""
    if hasattr(payload, "model_dump"):
        payload = payload.model_dump(mode="json")
    if not isinstance(payload, dict):
        payload = {"ok": True, "result": payload}
    else:
        payload = dict(payload)
    read_only = read_only or bool(payload.pop("_read_only", False))
    raw = build_envelope_v2(payload, read_only=read_only)
    code = payload_exit_code(raw)
    raw["ok"] = code == EXIT_OK
    raw["exit_code"] = code
    gate = str(raw.get("quality_gate") or "pass").lower()
    if code == EXIT_VERIFY_FAILED:
        gate = "fail"
    elif code == EXIT_WARNINGS and gate != "fail":
        gate = "warn"
    raw["quality_gate"] = gate
    raw.setdefault("error_code", raw.get("code") if not raw["ok"] else None)
    raw.setdefault("message", "")
    existing_data = raw.get("data")
    if code == EXIT_WARNINGS and not read_only:
        data = dict(existing_data) if isinstance(existing_data, Mapping) else {}
        data["completed"] = True
        raw["data"] = data
    else:
        raw.setdefault("data", None)
    result = raw
    if _SUMMARY_ENABLED:
        result = apply_summary_view(result, force=True)
    if _FIELDS and project_fields:
        result = apply_field_projection(result, _FIELDS)
    return result, code
