"""Tender intake, queueing and index sync methods (S2.05)."""

from __future__ import annotations

import json
import logging
from typing import Any, cast

from core.models import ActorContext, Scope
from core.services.workbench.repository import new_id

_LOGGER = logging.getLogger(__name__)


class TenderIngestMixin:
    _emit_workspace_event: Any
    _fallback_receipt: Any
    _require_model: Any
    assembly: Any
    core: Any
    deviations: Any
    repo: Any
    tender: Any

    def tender_view(self, scope: Scope, actor: ActorContext, **kwargs) -> dict[str, Any]:
        return self.tender.view(scope, actor, **kwargs)

    def compare_tender_external(self, scope: Scope, actor: ActorContext, *, pack: Any, operation_key: str, dry_run: bool = True) -> dict[str, Any]:
        from core.services.workbench.tender.external_compare import compare_external_facts_with_ledger

        return compare_external_facts_with_ledger(self.repo, scope, actor, pack=pack, operation_key=operation_key, dry_run=dry_run)

    def patch_tender_chapters(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        result = self.tender.patch_chapters(scope, actor, body)
        self._emit_workspace_event(scope, actor, "tender.updated", "tender", [], {"changed_count": 1})
        return result

    def patch_tender_requirement(self, scope: Scope, actor: ActorContext, req_id: str, body) -> dict[str, Any]:
        result = self.tender.patch_requirement(scope, actor, req_id, body)
        self._emit_workspace_event(scope, actor, "tender.updated", "tender", [req_id], {"changed_count": 1})
        return result

    def patch_timeline(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        result = self.tender.patch_timeline(scope, actor, body)
        self._emit_workspace_event(scope, actor, "tender.updated", "tender", [], {"changed_count": 1})
        return result

    def _sync_rag_index(self, scope: Scope, actor: ActorContext, operation_id: str) -> None:
        try:
            from core.services.workbench.rag_sync import sync_workbench_rag_index

            sync_workbench_rag_index(
                self.repo,
                scope,
                actor,
                settings=self.core.settings,
                operation_id=f"{operation_id}:rag",
                units_only=True,
            )
        except Exception as exc:  # index sync must never block ingestion
            _LOGGER.warning("workbench_rag_hook_failed %s", type(exc).__name__)

    def ingest_tender(
        self, scope: Scope, actor: ActorContext, *, allow_rule_fallback: bool = True, **kwargs
    ) -> dict[str, Any]:
        if not allow_rule_fallback:
            self._require_model("tender_parse")
        inline_state = {"ok": False}

        def _on_inline_rag(ok: bool) -> None:
            inline_state["ok"] = bool(ok)

        kwargs.pop("on_inline_rag", None)
        with self.repo.heavy():
            result = self._ingest_tender(
                scope,
                actor,
                allow_rule_fallback=allow_rule_fallback,
                on_inline_rag=_on_inline_rag,
                **kwargs,
            )
        from core.services.context_assembly import resolve_retrieval_settings

        retrieval = resolve_retrieval_settings(self.core.settings)
        if not inline_state["ok"] or retrieval.get("embedding_config") is not None:
            self._sync_rag_index(scope, actor, f"tender:{kwargs.get('operation_key', '')}")
        self._emit_workspace_event(scope, actor, "tender.updated", "tender", [], {"changed_count": 1})
        return self._fallback_receipt(scope, actor, "tender_parse", result) if allow_rule_fallback else result

    def enqueue_tender(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        filename: str,
        data: bytes,
        kind: str,
        expected_baseline_revision: int,
        operation_key: str,
        allow_rule_fallback: bool = False,
        companion: tuple[str, bytes] | None = None,
        limits: dict[str, int] | None = None,
        bypass_cache: bool = False,
    ) -> dict[str, Any]:
        limits = cast(dict[str, int], limits or self.core.settings.document_limits() or {})
        from core.storage.worldirs import ensure_storage_quota, write_work_bytes_atomic, open_work_lot_fds
        import hashlib
        import os

        request = {
            "filename": filename,
            "kind": kind,
            "expected": expected_baseline_revision,
            "allow_rule_fallback": allow_rule_fallback,
            "sha256": hashlib.sha256(data).hexdigest(),
            "bypass_cache": bypass_cache,
            "companion_sha256": hashlib.sha256(companion[1]).hexdigest() if companion else None,
        }
        blob = f"async-{new_id('BLOB')}.bin"
        companion_blob = f"async-{new_id('BLOB')}.docx" if companion else None
        paths = None
        try:
            with self.repo.transaction(scope, actor) as (paths, conn, _repo):
                previous = self.repo.idempotent(conn, scope, actor, "tender.ingest.async", operation_key, request)
                if previous:
                    return previous
                ensure_storage_quota(paths, scope.lot_id, len(data) + (len(companion[1]) if companion else 0))
                write_work_bytes_atomic(paths, scope.lot_id, blob, data)
                if companion and companion_blob:
                    write_work_bytes_atomic(paths, scope.lot_id, companion_blob, companion[1])
                receipt = self.repo.create_task(
                    conn,
                    scope,
                    actor,
                    kind="tender_ingest",
                    zone_id="tender:ingest",
                    operation_key=operation_key,
                    subject=None,
                    state="queued",
                )
                if companion and companion_blob:
                    conn.execute(
                        """INSERT INTO workbench_task_input_parts(project_id,lot_id,task_id,part_role,
                               blob_id,blob_path,size_bytes,sha256,created_at)
                           VALUES(?,?,?,?,?,?,?,?,?)""",
                        (
                            scope.project_id,
                            scope.lot_id,
                            receipt["task_id"],
                            "companion_docx",
                            companion_blob,
                            companion_blob,
                            len(companion[1]),
                            hashlib.sha256(companion[1]).hexdigest(),
                            __import__("core.services.workbench.repository", fromlist=["iso"]).iso(),
                        ),
                    )
                conn.execute(
                    """INSERT INTO workbench_task_inputs(project_id,lot_id,task_id,actor_subject,kind,
                           blob_id,blob_path,sha256,size_bytes,command_json,max_bytes,max_expanded_bytes,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        scope.project_id,
                        scope.lot_id,
                        receipt["task_id"],
                        actor.operator,
                        "tender_ingest",
                        blob,
                        blob,
                        hashlib.sha256(data).hexdigest(),
                        len(data),
                        json.dumps(
                            {
                                **request,
                                "filename": filename,
                                "kind": kind,
                                "expected_baseline_revision": expected_baseline_revision,
                                "operation_key": operation_key,
                                "bypass_cache": bypass_cache,
                                "companion_filename": companion[0] if companion else None,
                                "companion_blob": companion_blob,
                            }
                        ),
                        limits["large_upload_bytes"],
                        limits["expanded_bytes"],
                        __import__("core.services.workbench.repository", fromlist=["iso"]).iso(),
                    ),
                )
                self.repo.remember(
                    conn, scope, actor, "tender.ingest.async", operation_key, request, receipt, receipt["task_id"]
                )
                return receipt
        except BaseException:
            if paths is not None:
                try:
                    with open_work_lot_fds(paths, scope.lot_id) as (_w, lot_fd):
                        for candidate in (blob, companion_blob):
                            if not candidate:
                                continue
                            try:
                                os.unlink(candidate, dir_fd=lot_fd)
                            except FileNotFoundError:
                                continue
                            except Exception:
                                pass
                except Exception:
                    pass
            raise

    def _ingest_tender(
        self, scope: Scope, actor: ActorContext, allow_rule_fallback: bool = True, **kwargs
    ) -> dict[str, Any]:
        receipt = self.tender.ingest(scope, actor, allow_rule_fallback=allow_rule_fallback, **kwargs)
        if kwargs.get("kind") == "procurement":
            # V1.1 submits an initial deviation frame and an editable V0
            # skeleton in the same logical intake; historical snapshots stay.
            try:
                if not self.deviations.view(scope, actor)["items"]:
                    self.deviations.generate_frame(scope, actor)
            except Exception:
                pass
            try:
                if not self.assembly.list_assemblies(scope, actor)["items"]:
                    from core.contracts.workbench_documents import (
                        AssemblyCreateBody,
                        AssemblyRef,
                        ModuleRef,
                    )

                    modules = self.assembly.list_modules(scope, actor)["items"]
                    self.assembly.create_assembly(
                        scope,
                        actor,
                        AssemblyCreateBody(
                            mode="new",
                            base=AssemblyRef(assembly_id="ASM-NONE", version_no=0, revision=1),
                            selected=[
                                ModuleRef(module_id=item["module_id"], revision=item["revision"]) for item in modules
                            ],
                            expected_baseline_revision=int(self.repo_open_baseline(scope, actor)),
                            operation_key=f"{kwargs.get('operation_key')}-v0",
                        ),
                    )
            except Exception:
                pass
        return receipt

    def is_v11(self, scope: Scope, actor: ActorContext) -> bool:
        return self.repo.state_mode_if_exists(scope, actor) == "v11"

    def repo_open_baseline(self, scope: Scope, actor: ActorContext) -> int:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            return int(self.repo.state(conn, scope)["baseline_revision"])
