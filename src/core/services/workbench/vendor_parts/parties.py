"""Vendor party CRUD and returned-file disposition writes."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from core.contracts.workbench_documents import normalize_vendor_kind
from core.errors import InvalidInputError, InvalidStateError, NotFoundError, ScopeDeniedError
from core.models import ActorContext, Scope
from core.services.workbench.repository import StaleRevisionError, iso, json_dump, json_load, new_id
from core.services.workbench.vendor_parts.read_model import VendorReadModelMixin


class VendorPartiesMixin(VendorReadModelMixin):
    def create_vendor(self, scope: Scope, actor: ActorContext, *, name: str, operation_key: str) -> dict[str, Any]:
        normalized = re.sub(r"\s+", "", name).casefold()
        with self.repo.open(scope, actor) as (_, conn, _repo):
            row = conn.execute(
                "SELECT * FROM vendor_parties WHERE project_id=? AND lot_id=? AND normalized_name=?",
                (scope.project_id, scope.lot_id, normalized),
            ).fetchone()
            if row:
                return {"vendor_id": row["vendor_id"], "name": row["display_name"], "revision": int(row["revision"])}
            vendor_id = new_id("VEN")
            conn.execute(
                "INSERT INTO vendor_parties(project_id,lot_id,vendor_id,display_name,normalized_name,operator,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (scope.project_id, scope.lot_id, vendor_id, name.strip(), normalized, actor.operator, iso()),
            )
            return {"vendor_id": vendor_id, "name": name.strip(), "revision": 1}

    def patch_vendor(
        self,
        scope: Scope,
        actor: ActorContext,
        vendor_id: str,
        *,
        name: str,
        expected_revision: int,
        operation_key: str,
    ) -> dict[str, Any]:
        normalized = re.sub(r"\s+", "", name).casefold()
        if not name.strip() or normalized.startswith("@deleted:"):
            raise InvalidInputError("原厂名称不合法", field="name")
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            previous = self.repo.idempotent(
                conn,
                scope,
                actor,
                "vendor.patch",
                operation_key,
                {"vendor_id": vendor_id, "name": name, "expected": expected_revision},
            )
            if previous:
                return previous
            row = conn.execute(
                "SELECT * FROM vendor_parties WHERE project_id=? AND lot_id=? AND vendor_id=?",
                (scope.project_id, scope.lot_id, vendor_id),
            ).fetchone()
            if row is None or row["deleted_at"]:
                raise NotFoundError("原厂不存在", field="vendor_id")
            if int(row["revision"]) != expected_revision:
                raise StaleRevisionError(
                    "原厂信息已更新，请刷新后重试", details={"current_revision": int(row["revision"])}
                )
            other = conn.execute(
                "SELECT 1 FROM vendor_parties WHERE project_id=? AND lot_id=? AND normalized_name=? AND vendor_id!=?",
                (scope.project_id, scope.lot_id, normalized, vendor_id),
            ).fetchone()
            if other:
                raise InvalidInputError("同名原厂已存在", field="name")
            revision = int(row["revision"]) + 1
            conn.execute(
                "UPDATE vendor_parties SET display_name=?,normalized_name=?,revision=? WHERE project_id=? AND lot_id=? AND vendor_id=?",
                (name.strip(), normalized, revision, scope.project_id, scope.lot_id, vendor_id),
            )
            result = {"vendor_id": vendor_id, "name": name.strip(), "revision": revision}
            self.repo.remember(
                conn,
                scope,
                actor,
                "vendor.patch",
                operation_key,
                {"vendor_id": vendor_id, "name": name, "expected": expected_revision},
                result,
            )
            return result

    def delete_vendor(
        self, scope: Scope, actor: ActorContext, vendor_id: str, *, expected_revision: int, operation_key: str
    ) -> None:
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            previous = self.repo.idempotent(
                conn,
                scope,
                actor,
                "vendor.delete",
                operation_key,
                {"vendor_id": vendor_id, "expected": expected_revision},
            )
            if previous:
                return
            row = conn.execute(
                "SELECT * FROM vendor_parties WHERE project_id=? AND lot_id=? AND vendor_id=?",
                (scope.project_id, scope.lot_id, vendor_id),
            ).fetchone()
            if row is None or row["deleted_at"]:
                raise NotFoundError("原厂不存在", field="vendor_id")
            if int(row["revision"]) != expected_revision:
                raise StaleRevisionError(
                    "原厂信息已更新，请刷新后重试", details={"current_revision": int(row["revision"])}
                )
            if conn.execute(
                "SELECT 1 FROM vendor_batches_v11 WHERE project_id=? AND lot_id=? AND vendor_id=? "
                "AND state IN ('received','verifying')",
                (scope.project_id, scope.lot_id, vendor_id),
            ).fetchone():
                raise InvalidStateError(
                    "原厂仍有核验中的回稿，暂不能删除", code="VENDOR_HAS_VERIFYING_FILES", field="vendor_id"
                )
            if conn.execute(
                "SELECT 1 FROM vendor_assignments_v11 WHERE project_id=? AND lot_id=? AND vendor_id=? "
                "AND state!='needs_sync'",
                (scope.project_id, scope.lot_id, vendor_id),
            ).fetchone():
                raise InvalidStateError("原厂仍有有效分派，请先改派", code="VENDOR_HAS_ASSIGNMENTS", field="vendor_id")
            conn.execute(
                "UPDATE vendor_parties SET normalized_name=?,deleted_at=?,revision=revision+1 "
                "WHERE project_id=? AND lot_id=? AND vendor_id=?",
                (f"@deleted:{vendor_id}", iso(), scope.project_id, scope.lot_id, vendor_id),
            )
            self.repo.remember(
                conn,
                scope,
                actor,
                "vendor.delete",
                operation_key,
                {"vendor_id": vendor_id, "expected": expected_revision},
                {"vendor_id": vendor_id},
            )

    def disposition(self, scope: Scope, actor: ActorContext, file_id: str, body) -> dict[str, Any]:
        request = body.model_dump(mode="json")
        request.pop("confirmation", None)
        request["file_id"] = file_id
        with self.repo.transaction(scope, actor) as (_, conn, repo):
            previous = self.repo.idempotent(
                conn,
                scope,
                actor,
                "vendors.disposition",
                body.operation_key,
                request,
            )
            if previous:
                return previous
            current = conn.execute(
                "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND file_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, file_id),
            ).fetchone()
            if current is None:
                raise NotFoundError("回稿文件不存在", field="file_id")
            if int(current["revision"]) != body.expected_revision:
                raise StaleRevisionError(
                    "文件版本已更新，请刷新后重试", details={"current_revision": int(current["revision"])}
                )
            risks = json_load(current["risks_json"], [])
            if body.action == "return" and not (body.reason or risks):
                raise InvalidInputError("打回必须填写可核原因", field="reason")
            human_override = body.action == "qualify" and current["state"] == "returned"
            reason_text = (body.reason or "").strip()
            if human_override:
                if actor.actor_type != "human":
                    raise ScopeDeniedError("只有人工操作者可以确认已打回文件合格", field="actor")
                if len(reason_text) < 2:
                    raise InvalidInputError("人工确认已打回文件合格必须填写确认原因", field="reason")
            state_file = "returned" if body.action == "return" else "qualified"
            revision = int(current["revision"]) + 1
            risk_summary = current["risk_summary"]
            if human_override:
                risk_summary = f"人工确认合格（覆写原打回）：{reason_text}"
            conn.execute(
                """INSERT INTO vendor_files_v11(
                       project_id,lot_id,vendor_id,file_id,batch_id,revision,display_name,source_doc_id,
                       source_sha256,material_kind,requirement_ids_json,state,risks_json,risk_summary,
                       return_reason,replaces_file_id,preview_id,verification_json,operator,approver,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    current["vendor_id"],
                    file_id,
                    current["batch_id"],
                    revision,
                    current["display_name"],
                    current["source_doc_id"],
                    current["source_sha256"],
                    normalize_vendor_kind(current["material_kind"], allow_none=False),
                    current["requirement_ids_json"],
                    state_file,
                    current["risks_json"],
                    risk_summary,
                    body.reason if body.action == "return" else None,
                    current["replaces_file_id"],
                    current["preview_id"],
                    current["verification_json"],
                    actor.operator,
                    actor.approver,
                    iso(),
                ),
            )
            if human_override:
                repo.append_audit(
                    scope=scope,
                    event_type="vendor_file_human_override_qualify",
                    target_type="vendor_file",
                    target_id=file_id,
                    operator=actor.operator,
                    operation_key=body.operation_key,
                    request_digest=hashlib.sha256(
                        json_dump(
                            {"action": body.action, "expected_revision": body.expected_revision, "reason": reason_text}
                        ).encode("utf-8")
                    ).hexdigest(),
                    details={
                        "previous_state": "returned",
                        "new_revision": revision,
                        "reason": reason_text,
                        "original_return_reason": current["return_reason"],
                    },
                )
            result = self._file(
                conn.execute(
                    "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND file_id=? AND revision=?",
                    (scope.project_id, scope.lot_id, file_id, revision),
                ).fetchone(),
                conn,
                scope,
            )
            self.repo.remember(
                conn,
                scope,
                actor,
                "vendors.disposition",
                body.operation_key,
                request,
                result,
            )
            return result
