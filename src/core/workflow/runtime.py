"""Internal read-only stage context and pack runtime contracts."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from core.models import ActorContext, EvidenceView, Finding, LedgerItemView, Scope, SourceView
from core.packs.loader import LoadedPack
from core.packs.manifest import StageSpec
from core.storage.db import ProjectPaths, utc_now
from core.storage.repository import Repository
from core.storage.worldirs import read_section_index as _read_section_index
from core.storage.worldirs import write_section_index as _write_section_index


@dataclass
class Precheck:
    """Deterministic pre-LLM work performed by a pack."""

    output: BaseModel | None = None
    skip_model: bool = False
    model_req_ids: set[str] | None = None


@dataclass
class PersistOutcome:
    item_revisions: list[tuple[str, int]] = field(default_factory=list)
    source_doc_ids: list[str] = field(default_factory=list)
    summary: str = ""
    findings: list[Finding] = field(default_factory=list)


@dataclass
class StageRuntimeContext:
    """Bound to one trusted (project, lot, run, stage) execution."""

    scope: Scope
    run_id: str
    stage_num: int
    stage: StageSpec
    pack: LoadedPack
    paths: ProjectPaths
    repo: Repository
    operator: str
    rerun_mode: str = "full"
    rerun_ids: set[str] = field(default_factory=set)
    model_name: str = "fixture"
    model_tier: str = "fast"
    precheck_output: BaseModel | None = None
    model_req_ids: set[str] | None = None
    anchor_failures: list[dict[str, Any]] = field(default_factory=list)
    confirmed_addendum_directives: list[dict[str, Any]] = field(default_factory=list)
    settings: Any | None = None
    retrieval_receipts: list[dict[str, Any]] = field(default_factory=list)
    _used_sources: set[str] = field(default_factory=set)

    # -- read-only views -------------------------------------------------

    @property
    def project_id(self) -> str:
        return self.scope.project_id

    @property
    def lot_id(self) -> str:
        return self.scope.lot_id

    def record_source_use(self, source_doc_id: str) -> None:
        self._used_sources.add(source_doc_id)

    @property
    def used_sources(self) -> list[str]:
        return sorted(self._used_sources)

    def current(self, item_kind: str | None = None) -> list[LedgerItemView]:
        rows = self.repo.current_items(self.scope, item_kind=item_kind)
        return self.repo.item_views(self.scope, rows)

    def current_by_id(self, item_id: str) -> LedgerItemView | None:
        row = self.repo.current_item(self.scope, item_id)
        return self.repo.item_views(self.scope, [row])[0] if row else None

    def sources(self, include_history: bool = False) -> list[SourceView]:
        return [
            self.repo.source_view(self.scope, row["source_doc_id"])
            for row in self.repo.list_sources(self.scope, include_history=include_history)
        ]

    def source(self, source_doc_id: str) -> SourceView:
        return self.repo.source_view(self.scope, source_doc_id)

    def units(self, source_doc_id: str) -> list[dict[str, str]]:
        return [
            {"page_or_section": row["page_or_section"], "raw_text": row["raw_text"]}
            for row in self.repo.get_units(self.scope, source_doc_id)
        ]

    def get_source_text(self, source_doc_id: str, page_or_section: str) -> str | None:
        row = self.repo.get_unit_by_page(self.scope, source_doc_id, page_or_section)
        if row is None:
            return None
        self.record_source_use(source_doc_id)
        return row["raw_text"]

    def evidences(self) -> list[EvidenceView]:
        return [self.repo.evidence_view(self.scope, row["evidence_id"]) for row in self.repo.list_evidences(self.scope)]

    def get_verified_evidence_ids(self, req_id: str) -> set[str]:
        allowed: set[str] = set()
        for link in self.repo.current_items(self.scope, item_kind="evidence_link"):
            body = json.loads(link["body_json"])
            if body.get("req_id") != req_id:
                continue
            for evidence_id in body.get("evidence_ids") or []:
                row = self.repo.find_evidence(self.scope, evidence_id)
                if row is None:
                    continue
                locator = json.loads(row["locator_json"])
                if locator.get("integrity_status") == "complete":
                    allowed.add(evidence_id)
        return allowed

    def get_project_bid_deadline(self) -> date | None:
        lot = self.repo.get_lot(self.scope)
        ext = json.loads(lot["ext_json"])
        raw = ext.get("bid_deadline")
        if not raw:
            return None
        try:
            return date.fromisoformat(str(raw)[:10])
        except ValueError:
            return None

    def section_index(self) -> dict[str, str]:
        return _read_section_index(self.paths, self.lot_id)

    def write_section_index(self, mapping: dict[str, str]) -> None:
        _write_section_index(self.paths, self.lot_id, mapping)

    def hash_ok(self, source_doc_id: str) -> bool:
        from core.storage.originals import OriginalsStore

        source = self.repo.get_source(self.scope, source_doc_id)
        store = OriginalsStore(self.paths)
        return store.verify_hash(self.lot_id, source["relative_path"], source["sha256"])

    def assemble_context(
        self,
        *,
        purpose: str,
        query: str,
        source_roles: tuple[str, ...] = ("procurement", "addendum", "response"),
        active_version_only: bool = True,
        top_k: int | None = None,
        max_chars: int = 24000,
        include_reference: bool = False,
        include_unverified_ocr: bool = False,
        source_doc_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Assemble isolated candidate context lanes via unified ContextAssembler."""
        conn = getattr(self.repo, "conn", None)
        if conn is None:
            return None
        from core.services.context_assembly import assemble_context_bundle, bundle_to_prompt_payload

        bundle = assemble_context_bundle(
            conn,
            self.scope,
            ActorContext(operator=self.operator),
            purpose=purpose,
            query=query,
            source_roles=source_roles,
            settings=self.settings,
            active_version_only=active_version_only,
            top_k=top_k,
            max_chars=max_chars,
            include_reference=include_reference,
            include_unverified_ocr=include_unverified_ocr,
            source_doc_id=source_doc_id,
            operation_id=f"{self.run_id}-s{self.stage_num}",
        )
        payload = bundle_to_prompt_payload(bundle)
        for anchor in payload["anchors"]:
            self.record_source_use(str(anchor["source_doc_id"]))
        self.retrieval_receipts.append({"purpose": purpose, **payload["receipt"]})
        return payload

    def deterministic_chapter_batches(
        self,
        *,
        source_roles: tuple[str, ...] = ("procurement", "addendum"),
        max_batch_chars: int = 24000,
        prioritize_doc_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Deterministic full-coverage chapter batches for Stage 2 (zero dropped chapters)."""
        conn = getattr(self.repo, "conn", None)
        if conn is None:
            return []
        from core.services.context_assembly import build_deterministic_chapter_batches

        batches = build_deterministic_chapter_batches(
            conn,
            self.scope,
            source_roles=source_roles,
            max_batch_chars=max_batch_chars,
            prioritize_doc_ids=prioritize_doc_ids,
        )
        for batch in batches:
            for doc_id in batch.get("source_doc_ids", []):
                self.record_source_use(str(doc_id))
        return batches

    # -- writes ----------------------------------------------------------

    def add_item(
        self,
        *,
        item_id: str,
        item_kind: str,
        body: dict[str, Any],
        verification_status: str = "ai_suggested",
        ext_json: dict[str, Any] | None = None,
        source_doc_id: str | None = None,
        source_unit_id: int | None = None,
        evidence_id: str | None = None,
        status: str = "candidate",
    ) -> int:
        ext = dict(ext_json or {})
        ext["verification_status"] = verification_status
        if self.anchor_failures:
            ext["anchor_failures"] = self.anchor_failures
        revision = self.repo.add_item(
            scope=self.scope,
            item_id=item_id,
            item_kind=item_kind,
            stage=self.stage_num,
            body=body,
            operator=self.operator,
            pack_id=self.pack.pack_id,
            pack_version=self.pack.version,
            status=status,
            ext_json=ext,
            source_doc_id=source_doc_id,
            source_unit_id=source_unit_id,
            evidence_id=evidence_id,
        )
        if source_doc_id:
            self.record_source_use(source_doc_id)
        milestone = {
            "requirement": "identified",
            "draft": "drafted",
            "evidence": "evidenced",
        }.get(item_kind)
        if milestone is not None:
            import json as _json

            self.repo.conn.execute(
                """INSERT INTO ledger_milestones(project_id,lot_id,item_id,item_revision,
                    milestone,state,basis_refs_json,recorded_at,actor)
                   VALUES(?,?,?,?,?,'recorded',?,?,?)
                   ON CONFLICT(project_id,lot_id,item_id,item_revision,milestone)
                   DO UPDATE SET state='recorded', basis_refs_json=excluded.basis_refs_json,
                       recorded_at=excluded.recorded_at, actor=excluded.actor""",
                (
                    self.project_id, self.lot_id, item_id, revision, milestone,
                    _json.dumps({"source_doc_id": source_doc_id, "source_unit_id": source_unit_id},
                                ensure_ascii=False),
                    utc_now(),
                    self.operator,
                ),
            )
        return revision

    def add_edge(self, prerequisite_item_id: str, dependent_item_id: str, relation: str) -> None:
        prerequisite = self.repo.current_item(self.scope, prerequisite_item_id)
        dependent = self.repo.current_item(self.scope, dependent_item_id)
        if prerequisite is None or dependent is None:
            return
        self.repo.add_edge(
            scope=self.scope,
            prerequisite_item_id=prerequisite_item_id,
            prerequisite_revision=prerequisite["revision"],
            dependent_item_id=dependent_item_id,
            dependent_revision=dependent["revision"],
            relation=relation,
        )

    def add_evidence(
        self,
        *,
        evidence_id: str,
        source_doc_id: str,
        unit_id: int,
        source_quote: str,
        locator_json: dict[str, Any],
    ) -> None:
        self.repo.upsert_evidence(
            scope=self.scope,
            evidence_id=evidence_id,
            source_doc_id=source_doc_id,
            unit_id=unit_id,
            source_quote=source_quote,
            locator_json=locator_json,
            operator=self.operator,
        )
        self.record_source_use(source_doc_id)

    def find_unit_id(self, source_doc_id: str, page_or_section: str) -> int | None:
        row = self.repo.get_unit_by_page(self.scope, source_doc_id, page_or_section)
        if row is None:
            return None
        self.record_source_use(source_doc_id)
        return int(row["unit_id"])
