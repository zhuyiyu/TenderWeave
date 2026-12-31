"""Unified low-entropy receipt contract shared by Core services and CLI adapters."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

EXIT_OK = 0
EXIT_WARNINGS = 5
EXIT_VERIFY_FAILED = 6
QUALITY_PASS = "PASS"
QUALITY_WARN = "WARN"
QUALITY_FAIL = "FAIL"
QualityGate = Literal["PASS", "WARN", "FAIL"]
_QUALITY_RANK = {"PASS": 0, "WARN": 1, "FAIL": 2}

RECEIPT_KEYS: tuple[str, ...] = (
    "ok",
    "exit_code",
    "error_code",
    "message",
    "data",
    "quality_gate",
    "anomalies",
    "next_actions",
    "bound",
)
BOUND_FIELDS: tuple[str, ...] = (
    "project",
    "lot",
    "baseline_revision",
    "scope",
    "confirmation_id",
    "input_hash",
    "artifact_id",
)

ANOMALY_CATALOG: dict[str, dict[str, Any]] = {
    "CHAPTER_COLLAPSED_SINGLE_BODY": {"severity": "blocking", "auto_fixable": True},
    "TECH_DOMAIN_EMPTY": {"severity": "blocking", "auto_fixable": True},
    "EXTERNAL_TECH_SPEC_ATTACHMENT_REQUIRED": {"severity": "blocking", "auto_fixable": False},
    "SCANNED_PDF_NEEDS_OCR": {"severity": "blocking", "auto_fixable": True},
    "DEVIATION_INEQUALITY_REMAINING": {"severity": "blocking", "auto_fixable": True},
    "INTERNAL_ID_LEAK": {"severity": "blocking", "auto_fixable": True},
    "WORK_ORDER_TONE_LEAK": {"severity": "blocking", "auto_fixable": True},
    "HUMAN_LOCKED_CONFLICT": {"severity": "warning", "auto_fixable": False},
    "STAR_CLAUSE_UNCOVERED": {"severity": "blocking", "auto_fixable": True},
    "OFFICE_SCHEMA_ERROR": {"severity": "blocking", "auto_fixable": True},
    "THIRD_PARTY_TRACE_LEAK": {"severity": "blocking", "auto_fixable": False},
    "RED_PLACEHOLDERS_REMAINING": {"severity": "warning", "auto_fixable": False},
    "RUBRIC_SHALLOW_OR_MISSING": {"severity": "warning", "auto_fixable": True},
    "TEMPLATE_MAPPING_UNCONFIRMED": {"severity": "blocking", "auto_fixable": False},
    "CHAPTER_SLOT_MISSING": {"severity": "blocking", "auto_fixable": False},
    "ASSEMBLY_LAYOUT_DRIFT": {"severity": "blocking", "auto_fixable": False},
    "FRESH_REVIEW_HUMAN_DECISION_REQUIRED": {"severity": "warning", "auto_fixable": False},
    "STYLE_DESENSITIZATION_BLOCKED": {"severity": "blocking", "auto_fixable": False},
    "TENDER_UNMATCHED_LINES": {"severity": "blocking", "auto_fixable": False},
    "TENDER_SYMBOL_COUNT_MISMATCH": {"severity": "blocking", "auto_fixable": False},
    "TENDER_DECLARED_COUNT_MISMATCH": {"severity": "warning", "auto_fixable": False},
    "VENDOR_EVIDENCE_CONFLICT": {"severity": "blocking", "auto_fixable": False},
    "CALIBRATION_UNIT_MISMATCH": {"severity": "blocking", "auto_fixable": False},
    "CALIBRATION_CERT_EXPIRED": {"severity": "blocking", "auto_fixable": False},
    "CALIBRATION_CERT_EXPIRING_SOON": {"severity": "warning", "auto_fixable": False},
    "CALIBRATION_ENTITY_MISMATCH": {"severity": "blocking", "auto_fixable": False},
    "CROSS_BIDDER_ENTITY_LEAK": {"severity": "blocking", "auto_fixable": False},
    "ASSEMBLY_VISUAL_PAGE_OVERFLOW": {"severity": "warning", "auto_fixable": False},
    "EVIDENCE_CLASS_MISMATCH": {"severity": "blocking", "auto_fixable": False},
    "UNACCEPTED_TRACK_CHANGES": {"severity": "blocking", "auto_fixable": False},
    "HIDDEN_NEGATIVE_DEVIATION": {"severity": "blocking", "auto_fixable": False},
}
_BLOCKING = {"blocking", "critical", "fail", "failed", "fatal", "error", "disqualify", "disqualified"}
_WARNING = {"warning", "warn", "medium", "pending", "new", "unreviewed_scope", "open", "attention", "needs_review"}


def normalize_quality_gate(value: Any) -> QualityGate:
    """Convert legacy lowercase kernel gates into canonical uppercase values."""
    text = value.strip().upper() if isinstance(value, str) else ""
    if text in {"PASS", "OK"}:
        return "PASS"
    if text in {"WARN", "WARNING"}:
        return "WARN"
    if text in {"FAIL", "FAILED", "BLOCKING"}:
        return "FAIL"
    return "PASS"


def _severity_gate(item: Mapping[str, Any]) -> QualityGate:
    for field in ("severity", "level", "quality_gate"):
        raw = str(item.get(field) or "").strip().lower()
        if raw in _BLOCKING:
            return "FAIL"
        if raw in _WARNING and (field == "severity" or raw in {"warning", "warn"}):
            return "WARN"
    if item.get("blocking") is True or item.get("is_disqualifier") is True:
        return "FAIL"
    return "PASS"


def worst_quality_gate(*values: Any, anomalies: Sequence[Mapping[str, Any]] | None = None) -> QualityGate:
    """Return the most severe gate among explicit values and anomalies (never downgrade)."""
    gate: QualityGate = "PASS"
    for value in values:
        candidate = normalize_quality_gate(value)
        if _QUALITY_RANK[candidate] > _QUALITY_RANK[gate]:
            gate = candidate
    for item in anomalies or []:
        if isinstance(item, Mapping):
            severity_gate = _severity_gate(item)
            if _QUALITY_RANK[severity_gate] > _QUALITY_RANK[gate]:
                gate = severity_gate
    return gate


def canonical_quality_gate_for(anomalies: Sequence[Mapping[str, Any]]) -> QualityGate:
    return worst_quality_gate(anomalies=anomalies)


def quality_gate_for(anomalies: Sequence[Mapping[str, Any]]) -> str:
    """Legacy lowercase kernel gate helper kept for backward-compatible callers."""
    return canonical_quality_gate_for(anomalies).lower()


def anomaly(
    code: str,
    *,
    target_id: str | None = None,
    evidence: str = "",
    severity: str | None = None,
    auto_fixable: bool | None = None,
    **extra: Any,
) -> dict[str, Any]:
    catalog = ANOMALY_CATALOG.get(code, {"severity": "warning", "auto_fixable": False})
    item: dict[str, Any] = {
        "code": code,
        "severity": severity or catalog["severity"],
        "target_id": target_id,
        "evidence": evidence,
        "auto_fixable": catalog["auto_fixable"] if auto_fixable is None else bool(auto_fixable),
    }
    item.update(extra)
    return item


def normalize_next_action(item: Mapping[str, Any]) -> dict[str, Any]:
    """Ensure actor/reason/suggested_command exist without inventing confirmations."""
    action = dict(item)
    action["actor"] = str(action.get("actor") or action.get("owner") or "human")
    action["reason"] = str(action.get("reason") or action.get("next_action") or "")
    action["suggested_command"] = str(action.get("suggested_command") or action.get("command") or "")
    return action


def normalize_next_actions(actions: Any) -> list[dict[str, Any]]:
    if not isinstance(actions, Sequence) or isinstance(actions, (str, bytes)):
        return []
    return [normalize_next_action(item) for item in actions if isinstance(item, Mapping)]


def normalize_bound(source: Any = None) -> dict[str, Any]:
    """Return the explicit bind context, with unbound fields represented as None."""
    raw: Any = source.model_dump() if source is not None and hasattr(source, "model_dump") else source
    data: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    bound: Mapping[str, Any] = data["bound"] if isinstance(data.get("bound"), Mapping) else {}

    def pick(*keys: str) -> Any:
        for container in (bound, data):
            for key in keys:
                value = container.get(key)
                if value is not None and value != "":
                    return value
        return None

    baseline = pick("baseline_revision")
    if baseline is not None:
        try:
            baseline = int(baseline)
        except (TypeError, ValueError):
            baseline = None
    return {
        "project": pick("project", "project_id"),
        "lot": pick("lot", "lot_id"),
        "baseline_revision": baseline,
        "scope": pick("scope"),
        "confirmation_id": pick("confirmation_id"),
        "input_hash": pick("input_hash"),
        "artifact_id": pick("artifact_id"),
    }


class ReceiptBound(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: str | None = None
    lot: str | None = None
    baseline_revision: int | None = None
    scope: Any = None
    confirmation_id: str | None = None
    input_hash: str | None = None
    artifact_id: str | None = None


class NextAction(BaseModel):
    model_config = ConfigDict(extra="allow")
    actor: str = "human"
    reason: str = ""
    suggested_command: str = ""


class Receipt(BaseModel):
    model_config = ConfigDict(extra="allow")
    ok: bool = True
    exit_code: int = EXIT_OK
    error_code: str | None = None
    message: str = ""
    data: Any = None
    quality_gate: QualityGate = QUALITY_PASS
    anomalies: list[dict[str, Any]] = Field(default_factory=list)
    next_actions: list[NextAction] = Field(default_factory=list)
    bound: ReceiptBound = Field(default_factory=ReceiptBound)

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        data["quality_gate"] = normalize_quality_gate(data.get("quality_gate"))
        raw = data.get("anomalies")
        data["anomalies"] = (
            [dict(item) for item in raw if isinstance(item, Mapping)]
            if (isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)))
            else []
        )
        data["next_actions"] = normalize_next_actions(data.get("next_actions"))
        bound = data.get("bound")
        if isinstance(bound, Mapping):
            data["bound"] = normalize_bound(bound)
        elif isinstance(bound, ReceiptBound):
            data["bound"] = bound.model_dump()
        else:
            data["bound"] = {}
        return data

    @model_validator(mode="after")
    def _finalize(self) -> Receipt:
        if self.exit_code == EXIT_VERIFY_FAILED:
            gate = worst_quality_gate(self.quality_gate, "FAIL", anomalies=self.anomalies)
        elif self.exit_code == EXIT_WARNINGS:
            gate = worst_quality_gate(self.quality_gate, "WARN", anomalies=self.anomalies)
        else:
            gate = worst_quality_gate(self.quality_gate, anomalies=self.anomalies)
        if gate == "FAIL" and self.exit_code in {EXIT_OK, EXIT_WARNINGS}:
            self.exit_code = EXIT_VERIFY_FAILED
        elif gate == "WARN" and self.exit_code == EXIT_OK:
            self.exit_code = EXIT_WARNINGS
        self.quality_gate = gate
        self.ok = self.exit_code == EXIT_OK
        return self

    @classmethod
    def from_payload(cls, payload: Any) -> Receipt:
        if hasattr(payload, "model_dump"):
            payload = payload.model_dump(mode="json")
        if not isinstance(payload, Mapping):
            return cls(data=payload)
        anomalies = payload.get("anomalies") if isinstance(payload.get("anomalies"), list) else []
        gate = worst_quality_gate(payload.get("quality_gate"), anomalies=anomalies)
        exit_code = payload.get("exit_code")
        if exit_code not in {EXIT_OK, 2, 3, 4, EXIT_WARNINGS, EXIT_VERIFY_FAILED}:
            exit_code = EXIT_VERIFY_FAILED if gate == "FAIL" else (EXIT_WARNINGS if gate == "WARN" else EXIT_OK)
        return cls.model_validate({
            "ok": bool(payload.get("ok", exit_code == EXIT_OK)), "exit_code": int(exit_code),
            "error_code": payload.get("error_code") or payload.get("code"),
            "message": str(payload.get("message") or ""), "data": payload.get("data"),
            "quality_gate": gate, "anomalies": anomalies,
            "next_actions": normalize_next_actions(payload.get("next_actions")),
            "bound": normalize_bound(payload),
        })
