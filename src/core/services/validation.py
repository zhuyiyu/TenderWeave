"""Build validation context and execute the registered pack rule set."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path, PurePosixPath

from core.errors import DomainError
from core.models import CheckReport, Finding, Scope
from core.packs.loader import LoadedPack
from core.storage.db import ProjectPaths
from core.storage.originals import OriginalsStore
from core.storage.worldirs import read_section_index, read_work_bytes
from core.storage.repository import Repository
from core.validation import ValidationContext, ValidationEvidence, ValidationItem, ValidationSource

_INLINE_EVID_RE = re.compile(r"\[(EVID-[A-Z0-9_-]+)\]")


def _date_or_none(raw: object) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def build_validation_context(
    repo: Repository,
    paths: ProjectPaths,
    scope: Scope,
    *,
    stage: int | None = None,
    max_stage: int | None = None,
    item_ids: list[str] | None = None,
) -> ValidationContext:
    rows = repo.current_items(scope, stage=stage, item_ids=item_ids or None)
    if max_stage is not None:
        rows = [row for row in rows if row["stage"] <= max_stage]
    items = [
        ValidationItem(
            item_id=row["item_id"],
            item_kind=row["item_kind"],
            revision=row["revision"],
            status=row["status"],
            body=json.loads(row["body_json"]),
            ext=json.loads(row["ext_json"]),
            source_doc_id=row["source_doc_id"],
            source_unit_id=row["source_unit_id"],
            evidence_id=row["evidence_id"],
            approved_at=row["approved_at"],
        )
        for row in rows
    ]
    evidences = [
        ValidationEvidence(
            evidence_id=row["evidence_id"],
            source_doc_id=row["source_doc_id"],
            unit_id=row["unit_id"],
            source_quote=row["source_quote"],
            locator=json.loads(row["locator_json"]),
        )
        for row in repo.list_evidences(scope)
    ]
    sources: dict[str, ValidationSource] = {}
    hash_ok: dict[str, bool] = {}
    store = OriginalsStore(paths)
    for row in repo.list_sources(scope, include_history=True):
        sources[row["source_doc_id"]] = ValidationSource(
            source_doc_id=row["source_doc_id"],
            sha256=row["sha256"],
            version_label=row["version_label"],
            relative_path=row["relative_path"],
            ext=json.loads(row["ext_json"]),
        )
        if row["source_doc_id"] not in hash_ok:
            relative_path = str(row["relative_path"])
            parts = PurePosixPath(relative_path).parts
            try:
                if parts and parts[0] == "01_originals":
                    hash_ok[row["source_doc_id"]] = store.verify_hash(
                        scope.lot_id, relative_path, row["sha256"]
                    )
                elif (
                    len(parts) == 3
                    and parts[0] == "02_work"
                    and parts[1] == scope.lot_id
                ):
                    data = read_work_bytes(paths, scope.lot_id, parts[2])
                    hash_ok[row["source_doc_id"]] = (
                        data is not None
                        and hashlib.sha256(data).hexdigest() == row["sha256"]
                    )
                else:
                    hash_ok[row["source_doc_id"]] = False
            except (DomainError, OSError):
                hash_ok[row["source_doc_id"]] = False
    lot = repo.get_lot(scope)
    lot_ext = json.loads(lot["ext_json"])
    section_index: dict[str, str] | None = read_section_index(paths, scope.lot_id)
    binding_errors: list[tuple[str, str, str]] = []

    def _binding_error(item_id: str, evidence_id: str, code: str) -> None:
        entry = (item_id, evidence_id, code)
        if entry not in binding_errors:
            binding_errors.append(entry)

    for item in items:
        if item.item_kind not in {"evidence_link", "draft"}:
            continue
        if item.item_kind == "evidence_link":
            expected = list(item.body.get("evidence_ids") or [])
        else:
            expected = list(item.body.get("cited_evidence_ids") or [])
            for inline_id in _INLINE_EVID_RE.findall(str(item.body.get("response_text", ""))):
                if inline_id not in expected:
                    expected.append(inline_id)
        expected_ids = [str(value) for value in expected]
        if len(expected_ids) != len(set(expected_ids)):
            for evidence_id in sorted(
                {value for value in expected_ids if expected_ids.count(value) > 1}
            ):
                _binding_error(item.item_id, evidence_id, "EVIDENCE_BINDING_DUPLICATE")
        expected_set = set(expected_ids)
        raw_bound = item.ext.get("bound_evidences")
        if raw_bound is None:
            raw_bound = []
        if not isinstance(raw_bound, list):
            _binding_error(item.item_id, "bound_evidences", "EVIDENCE_BINDING_MALFORMED")
            raw_bound = []
        bound_ids: list[str] = []
        for bound in raw_bound:
            if not isinstance(bound, dict):
                _binding_error(item.item_id, str(bound), "EVIDENCE_BINDING_MALFORMED")
                continue
            try:
                evidence_id = str(bound["evidence_id"])
                revision = int(bound["evidence_revision"])
                digest = str(bound["evidence_digest"])
            except (KeyError, TypeError, ValueError):
                _binding_error(
                    item.item_id, str(bound.get("evidence_id", "?")), "EVIDENCE_BINDING_MALFORMED"
                )
                continue
            bound_ids.append(evidence_id)
            if not re.fullmatch(r"EVID-\d{3,}", evidence_id):
                _binding_error(item.item_id, evidence_id, "EVIDENCE_BINDING_MALFORMED")
                continue
            if evidence_id not in expected_set:
                _binding_error(item.item_id, evidence_id, "EVIDENCE_BINDING_EXTRA")
            if bound.get("binding_error"):
                _binding_error(item.item_id, evidence_id, str(bound["binding_error"]))
            snapshot = repo.evidence_snapshot_at(scope, evidence_id, revision)
            if revision <= 0 or snapshot is None:
                _binding_error(item.item_id, evidence_id, "EVIDENCE_REVISION_MISSING")
                continue
            if not repo.evidence_binding_consistent(scope, evidence_id, revision, digest):
                _binding_error(item.item_id, evidence_id, "EVIDENCE_BINDING_MISMATCH")
        if len(bound_ids) != len(set(bound_ids)):
            _binding_error(item.item_id, "bound_evidences", "EVIDENCE_BINDING_DUPLICATE")
        for evidence_id in sorted(expected_set - set(bound_ids)):
            _binding_error(item.item_id, evidence_id, "EVIDENCE_BINDING_MISSING")
    return ValidationContext(
        scope=scope,
        items=items,
        evidences=evidences,
        sources=sources,
        bid_deadline=_date_or_none(lot_ext.get("bid_deadline")),
        section_index=section_index,
        hash_ok=hash_ok,
        approved_item_ids=repo.approved_item_ids(scope),
        evidence_binding_errors=binding_errors,
    )


def run_checks(
    repo: Repository,
    paths: ProjectPaths,
    scope: Scope,
    pack: LoadedPack,
    *,
    stage: int | None = None,
    max_stage: int | None = None,
    item_ids: list[str] | None = None,
) -> CheckReport:
    context = build_validation_context(
        repo, paths, scope, stage=stage, max_stage=max_stage, item_ids=item_ids
    )
    validators = pack.validators_module()
    findings, rule_results = validators.run_all(context)
    binding_findings = [
        Finding(
            rule_id="DET-009",
            severity="blocker",
            blocking=True,
            target_id=item_id,
            code=code,
            message=f"证据版本绑定不一致: {item_id} → {evidence_id}",
            details={"item_id": item_id, "evidence_id": evidence_id, "code": code},
        )
        for item_id, evidence_id, code in context.evidence_binding_errors
    ]
    if binding_findings:
        findings = [*binding_findings, *findings]
        rule_results["DET-009"] = False
    return CheckReport(
        scope=scope, stage=stage, findings=list(findings), rule_results=rule_results
    )
