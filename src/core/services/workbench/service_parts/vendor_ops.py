"""Vendor and asset operations delegation methods (S2.07)."""

from __future__ import annotations

from typing import Any, cast

from core.errors import InvalidInputError, ScopeDeniedError
from core.models import ActorContext, Scope
from core.security.desensitize import verify_office_artifact_clean
from core.services.workbench.repository import json_load, new_id
from core.services.workbench.service_parts.export_content import _export_sanitize_ctx


class VendorOpsMixin:
    _ai_gate: Any
    _fallback_receipt: Any
    _sync_rag_index: Any
    artifacts: Any
    assets: Any
    core: Any
    overrides: Any
    repo: Any
    vendors: Any

    def enqueue_vendor_batch(
        self,
        scope: Scope,
        actor: ActorContext,
        vendor_id: str,
        *,
        files: list[tuple[str, bytes]],
        replaces_file_id: str | None,
        expected_intake_revision: int,
        operation_key: str,
        allow_rule_fallback: bool = False,
        limits: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        limits = cast(dict[str, int], limits or self.core.settings.document_limits() or {})
        import base64
        import hashlib
        import json
        import os
        from core.storage.worldirs import ensure_storage_quota, write_work_bytes_atomic, open_work_lot_fds

        request = {
            "vendor_id": vendor_id,
            "replaces": replaces_file_id,
            "expected": expected_intake_revision,
            "allow_rule_fallback": allow_rule_fallback,
            "sha256": hashlib.sha256(b"".join(data for _, data in files)).hexdigest(),
        }
        blob = f"async-{new_id('BLOB')}.json"
        paths = None
        try:
            with self.repo.transaction(scope, actor) as (paths, conn, _repo):
                previous = self.repo.idempotent(conn, scope, actor, "vendors.batch.async", operation_key, request)
                if previous:
                    return previous
                manifest = json.dumps(
                    {"files": [{"name": name, "data": base64.b64encode(data).decode("ascii")} for name, data in files]}
                ).encode("utf-8")
                ensure_storage_quota(paths, scope.lot_id, len(manifest))
                write_work_bytes_atomic(paths, scope.lot_id, blob, manifest)
                receipt = self.repo.create_task(
                    conn,
                    scope,
                    actor,
                    kind="vendor_verify",
                    zone_id=f"vendors:{vendor_id}",
                    operation_key=operation_key,
                    subject=None,
                    state="queued",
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
                        "vendor_verify",
                        blob,
                        blob,
                        hashlib.sha256(manifest).hexdigest(),
                        len(manifest),
                        json.dumps(
                            {
                                "vendor_id": vendor_id,
                                "replaces_file_id": replaces_file_id,
                                "expected_intake_revision": expected_intake_revision,
                                "operation_key": operation_key,
                                "allow_rule_fallback": allow_rule_fallback,
                            }
                        ),
                        limits["large_upload_bytes"],
                        limits["expanded_bytes"],
                        __import__("core.services.workbench.repository", fromlist=["iso"]).iso(),
                    ),
                )
                self.repo.remember(
                    conn, scope, actor, "vendors.batch.async", operation_key, request, receipt, receipt["task_id"]
                )
                return receipt
        except BaseException:
            if paths is not None:
                try:
                    with open_work_lot_fds(paths, scope.lot_id) as (_w, lot_fd):
                        os.unlink(blob, dir_fd=lot_fd)
                except Exception:
                    pass
            raise

    def vendor_view(self, scope: Scope, actor: ActorContext, **kwargs) -> dict[str, Any]:
        out = self.vendors.view(scope, actor, **kwargs)
        from core.services.outbound_http import active_engine
        if active_engine() == "agent":
            from core.services.workbench.vendor_parts.agent import lot_evidence_ledger
            with self.repo.open_readonly(scope, actor) as (_, conn, _):
                led = lot_evidence_ledger(conn, scope, vendor_id=kwargs.get("vendor_id"))
            out["evidence_ledger"] = led
        return out

    def create_vendor(self, scope: Scope, actor: ActorContext, *, name: str, operation_key: str) -> dict[str, Any]:
        return self.vendors.create_vendor(scope, actor, name=name, operation_key=operation_key)

    def vendor_batch(
        self,
        scope: Scope,
        actor: ActorContext,
        vendor_id: str,
        *,
        allow_rule_fallback: bool = False,
        limits: dict[str, int] | None = None,
        **kwargs,
    ) -> dict[str, Any]:
        from core.services.outbound_http import active_engine
        if active_engine() == "agent":
            return self.vendors.register_batch(scope, actor, vendor_id, files=kwargs["files"], replaces_file_id=kwargs.get("replaces_file_id"),
                                               expected_intake_revision=kwargs.get("expected_intake_revision"), operation_key=kwargs["operation_key"], limits=limits)
        if not allow_rule_fallback:
            self._ai_gate("vendor_verify", scope, actor, "classification")
        with self.repo.heavy():
            result = self.vendors.add_batch(
                scope, actor, vendor_id, allow_rule_fallback=allow_rule_fallback, limits=limits, **kwargs
            )
        self._sync_rag_index(scope, actor, f"vendor:{kwargs.get('operation_key', '')}")
        return self._fallback_receipt(scope, actor, "vendor_verify", result) if allow_rule_fallback else result

    def register_vendor_batch(
        self, scope: Scope, actor: ActorContext, vendor_id: str, *, files: list[tuple[str, bytes]],
        replaces_file_id: str | None = None, expected_intake_revision: int | None = None,
        operation_key: str, current_brand: str = "", current_project_code: str = "", current_bidder: str = "",
    ) -> dict[str, Any]:
        return self.vendors.register_batch(
            scope, actor, vendor_id, files=files, replaces_file_id=replaces_file_id,
            expected_intake_revision=expected_intake_revision, operation_key=operation_key,
            current_brand=current_brand, current_project_code=current_project_code, current_bidder=current_bidder,
        )

    def dispose_vendor_file(self, scope: Scope, actor: ActorContext, file_id: str, body) -> dict[str, Any]:
        prepared = None
        if body.action == "qualify":
            with self.repo.open(scope, actor) as (_, conn, _repo):
                row = conn.execute(
                    "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND file_id=? "
                    "ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, file_id),
                ).fetchone()
                risks = json_load(row["risks_json"], []) if row else []
                visual_manual = bool(row["needs_manual_visual_review"]) if row else False
                current_revision = int(row["revision"]) if row else body.expected_revision
            if visual_manual and not risks:
                risks = [
                    {"code": "VENDOR_VISUAL_MANUAL_REVIEW", "summary": "扫描件/图片未完成视觉核验，需人工核对原件预览"}
                ]
            if row is not None and row["state"] == "returned":
                if actor.actor_type != "human":
                    raise ScopeDeniedError("只有人工操作者可以确认已打回文件合格", field="actor")
                if len((body.reason or "").strip()) < 2:
                    raise InvalidInputError("人工确认已打回文件合格必须填写确认原因", field="reason")
            if risks:
                prepared = self.overrides.challenge(
                    scope,
                    actor,
                    action="qualify_risky_vendor_material",
                    target_type="vendor_file",
                    target_id=file_id,
                    target_revision=current_revision,
                    risk_summary="该原厂材料仍有未解除风险，确认后将标记为合格并写入不可篡改记录。",
                    risks=risks,
                    operation_key=body.operation_key,
                    request=body.model_dump(mode="json"),
                    confirmation=body.confirmation,
                )
                reason_text = (body.reason or "").strip()
                if prepared is not None and not (prepared.get("note") or "").strip() and reason_text:
                    prepared["note"] = reason_text
        with self.repo.transaction(scope, actor):
            result = self.vendors.disposition(scope, actor, file_id, body)
            self.overrides.commit(prepared, scope, actor)
        return result

    def confirm_assignments(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        out = self.vendors.confirm_assignments(scope, actor, body)
        from core.services.outbound_http import active_engine
        if active_engine() == "agent":
            from core.services.workbench.vendor_parts.agent import run_stale_sweep_tx
            out["stale_sweep"] = run_stale_sweep_tx(self.repo, scope, actor)
        return out

    def vendor_checklist(
        self,
        scope: Scope,
        actor: ActorContext,
        vendor_id: str,
        operation_key: str,
        expected_assignment_revision: int = 0,
        expected_baseline_revision: int | None = None,
    ) -> dict[str, Any]:
        return self.vendors.checklist(
            scope, actor, vendor_id, operation_key, expected_assignment_revision, expected_baseline_revision
        )

    def vendor_returns(
        self, scope: Scope, actor: ActorContext, vendor_id: str, cursor: str | None = None, limit: int = 50
    ) -> dict[str, Any]:
        return self.vendors.returns(scope, actor, vendor_id, cursor=cursor, limit=limit)

    def export_vendor_pack(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        mode: str = "request",
        scope_filter: str = "all",
        vendor_id: str | None = None,
        product_group: str | None = None,
        expected_intake_revision: int | None = None,
        operation_key: str | None = None,
    ) -> dict[str, Any]:
        from core.services.workbench.repository import StaleRevisionError
        from core.services.workbench.vendor_pack import SECTION_TITLES, build_pack_docx, build_pack_model

        if mode not in {"request", "rectify"}:
            raise InvalidInputError("导出模式仅支持 request / rectify", field="mode")
        if scope_filter not in {"all", "vendor", "product_group"}:
            raise InvalidInputError("导出范围仅支持 all / vendor / product_group", field="scope")
        if scope_filter == "vendor" and not vendor_id:
            raise InvalidInputError("--scope vendor 需要指定 --vendor", field="vendor_id")
        if scope_filter == "product_group" and not product_group:
            raise InvalidInputError("--scope product_group 需要指定 --product-group", field="product_group")
        op_key = operation_key or new_id("OP")
        request = {
            "mode": mode,
            "scope": scope_filter,
            "vendor_id": vendor_id,
            "product_group": product_group,
            "expected_intake_revision": expected_intake_revision,
        }
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            state = self.repo.state(conn, scope)
            if expected_intake_revision is not None and int(state["intake_revision"]) != int(expected_intake_revision):
                raise StaleRevisionError(
                    "回稿版本已更新，请刷新后重试", details={"current_revision": int(state["intake_revision"])}
                )
            previous = self.repo.idempotent(conn, scope, actor, "vendors.vendor_pack", op_key, request, strict=False)
            if previous:
                return previous
            model = build_pack_model(
                self.core,
                conn,
                scope,
                vendor_id=vendor_id,
                mode=mode,
                scope_filter=scope_filter,
                product_group=product_group,
                actor_name=actor.operator,
            )
            payload = build_pack_docx(model, self.core)
            filename = "需厂商提供材料需求清单.docx" if mode == "request" else "原厂材料整改清单.docx"
            _san_ctx = _export_sanitize_ctx()
            if _san_ctx is not None:
                _terms, _scanner = _san_ctx
                payload = build_pack_docx(model, self.core)
                verify_office_artifact_clean(payload, suffix=".docx", scanner=_scanner, label=filename)
            artifact = self.artifacts.persist(scope, actor, paths, conn, payload, name=filename)
            result = {
                "artifact_id": artifact["artifact_id"],
                "mode": mode,
                "scope": scope_filter,
                "vendor_id": vendor_id,
                "product_group": product_group,
                "deducted_assets": int(model.get("deducted") or 0),
                "sections": list(SECTION_TITLES),
                "row_count": len(model.get("rows") or []),
            }
            receipt = self.repo.create_task(
                conn,
                scope,
                actor,
                kind="vendor_pack_export",
                zone_id=f"vendors:{vendor_id or 'all'}",
                operation_key=op_key,
                subject=("vendor", vendor_id or "all"),
                result=result,
            )
            receipt["result"] = result
            receipt["artifact_id"] = artifact["artifact_id"]
            self.repo.remember(conn, scope, actor, "vendors.vendor_pack", op_key, request, receipt, receipt["task_id"])
            return receipt

    def export_returns(self, scope: Scope, actor: ActorContext, vendor_id: str, body) -> dict[str, Any]:
        return self.export_vendor_pack(
            scope,
            actor,
            mode="rectify",
            scope_filter="vendor",
            vendor_id=vendor_id,
            expected_intake_revision=int(body.expected_intake_revision),
            operation_key=str(body.operation_key),
        )

    def export_vendor_tracker(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        vendor_id: str | None = None,
        scope_filter: str = "all",
        product_group: str | None = None,
    ) -> bytes:
        from core.services.workbench.vendor_pack import build_tracker_xlsx

        with self.repo.open(scope, actor) as (_paths, conn, _repo):
            return build_tracker_xlsx(
                self.core, conn, scope, vendor_id=vendor_id, scope_filter=scope_filter, product_group=product_group
            )

    def assets_add(self, **kwargs: Any) -> dict[str, Any]:
        return self.assets.add(**kwargs)

    def assets_list(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self.assets.list(**kwargs)

    def assets_bind(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.assets.bind(scope, actor, **kwargs)

    def assets_audit_reuse(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.assets.audit_reuse(scope, actor, **kwargs)

    def patch_vendor(self, scope: Scope, actor: ActorContext, vendor_id: str, body) -> dict[str, Any]:
        return self.vendors.patch_vendor(
            scope,
            actor,
            vendor_id,
            name=body.name,
            expected_revision=body.expected_revision,
            operation_key=body.operation_key,
        )

    def delete_vendor(
        self, scope: Scope, actor: ActorContext, vendor_id: str, *, expected_revision: int, operation_key: str
    ) -> None:
        return self.vendors.delete_vendor(
            scope, actor, vendor_id, expected_revision=expected_revision, operation_key=operation_key
        )

    def bulk_assign(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        out = self.vendors.bulk_assign(scope, actor, body)
        from core.services.outbound_http import active_engine
        if active_engine() == "agent":
            from core.services.workbench.vendor_parts.agent import run_stale_sweep_tx
            out["stale_sweep"] = run_stale_sweep_tx(self.repo, scope, actor)
        return out

    def verify_vendor_file(
        self,
        scope: Scope,
        actor: ActorContext,
        file_id: str,
        *,
        operation_key: str,
        expected_file_revision: int | None = None,
        allow_rule_fallback: bool = False,
    ) -> dict[str, Any]:
        from core.services.outbound_http import active_engine
        if active_engine() == "agent":
            raise InvalidInputError(
                "零 API 模式回稿核验请用宿主驱动任务包：tw work prepare --kind vendors.verify（或 workbench 核验任务包），当前 verify_file 单文件 LLM 核验需显式 --engine api",
                code="AGENT_VERIFY_USE_WORK", field="file_id",
                details={"kind": "vendors.verify", "next_actions": [
                    {"type": "work_prepare", "command": f"tw --json work prepare -p {scope.project_id} -l {scope.lot_id} --kind vendors.verify --source-doc-id <已登记DOC>"}]},
            )
        return self.vendors.verify_file(
            scope,
            actor,
            file_id,
            expected_file_revision=expected_file_revision,
            operation_key=operation_key,
            allow_rule_fallback=allow_rule_fallback,
        )

    def vendor_file_view(self, scope: Scope, actor: ActorContext, file_id: str, revision: int | None = None):
        out = self.vendors.file_view(scope, actor, file_id, revision)
        from core.services.outbound_http import active_engine
        if active_engine() == "agent":
            from core.services.workbench.vendor_parts.agent import lot_evidence_ledger
            with self.repo.open_readonly(scope, actor) as (_, conn, _):
                led = lot_evidence_ledger(conn, scope, file_id=file_id)
            out.update({"evidence_ids": led["active_evidence_ids"], "active_evidence": led["active_evidence"],
                        "stale_evidence": led["stale_evidence"], "invalidated_evidence": led["invalidated_evidence"],
                        "evidence_ledger": led})
        return out
