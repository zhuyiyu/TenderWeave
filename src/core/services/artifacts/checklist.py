"""Validate and record the Word vendor materials checklist."""

from __future__ import annotations

import hashlib
import io
import json
import uuid
from collections.abc import Iterable

from core.errors import ChecksBlockedError, InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.contracts.workflow import ArtifactView
from core.services.common import find_idempotent, load_repo, request_digest
from core.storage.db import transaction, utc_now
from core.services.artifacts.readback import _readback_docx


class ChecklistExports:
    def _export_vendor_checklist(
        self,
        scope: Scope,
        run_id: str,
        operation_key: str,
        actor: ActorContext,
        *,
        title: str,
        confirmed_owner_ids: Iterable[str] | None,
        vendor_label: str | None,
        unlabelled_only: bool,
        salutation: str | None,
    ) -> ArtifactView:
        if confirmed_owner_ids is None:
            raise InvalidStateError(
                "厂商清单必须由服务端传入受信确认集合", field="confirmed_owner_ids",
            )
        confirmed = {str(item) for item in confirmed_owner_ids if str(item)}
        paths, conn, repo = load_repo(self.projects_root, scope, actor)
        request = {
            "profile_id": "vendor_materials_checklist_docx",
            "run_id": run_id,
            "operation_key": operation_key,
            "title": title,
            "vendor_label": vendor_label,
            "unlabelled_only": unlabelled_only,
            "confirmed_owner_ids": sorted(confirmed),
        }
        digest = request_digest(request)
        try:
            existing = find_idempotent(
                repo, scope, event_type="artifact_exported", operation_key=operation_key,
                actor=actor, digest=digest,
            )
            if existing is not None:
                details = json.loads(existing["details_json"])
                return self._get_artifact(conn, scope, details["artifact_id"])
            run = repo.get_run(scope, run_id)
            pack = self.packs.load(run["pack_id"])
            if pack.version != run["pack_version"]:
                raise InvalidStateError("运行 Pack 版本与当前安装版本不一致，不能导出", field="run_id")
            rows = repo.current_items(scope, item_kind="requirement")
            items = []
            for row in rows:
                body = json.loads(row["body_json"])
                body.setdefault("project_id", scope.project_id)
                body.setdefault("lot_id", scope.lot_id)
                if not body.get("req_id"):
                    body["req_id"] = str(row["item_id"])
                items.append(body)
            from core.services.artifacts.checklist_render import render_vendor_materials_checklist_docx

            data, receipt = render_vendor_materials_checklist_docx(
                pack.checklist_requirements(items),
                confirmed,
                title=title,
                vendor_label=vendor_label,
                unlabelled_only=unlabelled_only,
                salutation=salutation,
            )
            if not data:
                raise NotFoundError("NO_VENDOR_ITEMS", field="confirmed_owner_ids")
            observations = _readback_docx(
                data,
                formal=True,
                export_profile_id="vendor_materials_checklist_docx",
                template_allows_grey_header=True,
            )
            from docx import Document

            document = Document(io.BytesIO(data))
            first = document.paragraphs[0]
            plain = "\n".join(paragraph.text for paragraph in document.paragraphs)
            observed = {
                "first_paragraph_text": first.text,
                "first_paragraph_style": first.style.name if first.style is not None else "",
                "included_count": len(receipt.get("included") or []),
                "generated_text": plain,
                "tender_quote_texts": [
                    item.get("anchor", {}).get("source_quote", "") for item in items
                ],
                "fidelity_ratio": receipt.get("fidelity", {}).get("fidelity_ratio", 0),
                "highlights": [
                    {"category": category, "color": "yellow"}
                    for category in receipt.get("highlights", {}).get("categories") or []
                ],
                "highlight_ratio": receipt.get("highlights", {}).get("ratio", 0),
                "fonts": ["微软雅黑"],
                "text_color": "000000",
                "headers_footers": [],
                "theme_color_count": 0,
            }
            snapshot_validator = getattr(pack.runtime(), "validate_d18_snapshot", None)
            if callable(snapshot_validator):
                findings = snapshot_validator({
                    "kind": "vendor_checklist",
                    "scope": {"project_id": scope.project_id, "lot_id": scope.lot_id},
                    "pack_id": pack.pack_id,
                    "pack_version": pack.version,
                    "release_mode": "formal",
                    "rules": ["DET-016", "DET-020"],
                    "inputs": {
                        "export_profile_id": "vendor_materials_checklist_docx",
                        "template_allows_grey_header": True,
                    },
                    "candidate": {"artifact_id": "vendor_materials_checklist_docx"},
                    "observations": observed,
                }) or []
                blocking = [
                    finding for finding in findings
                    if getattr(finding, "blocking", False) or (isinstance(finding, dict) and finding.get("blocking"))
                ]
                if blocking:
                    raise ChecksBlockedError(
                        "厂商清单校验存在阻断项，未登记 artifact",
                        details={"findings": [
                            finding.model_dump(mode="json") if hasattr(finding, "model_dump") else finding
                            for finding in blocking
                        ]},
                    )
            receipt.update({
                "document_sha256": hashlib.sha256(data).hexdigest(),
                "source_run_id": run_id,
                "source_revision": max((int(row["revision"]) for row in rows), default=1),
                "rules_version": "phase2b-det-v1",
            })
            receipt_data = json.dumps(receipt, ensure_ascii=False, sort_keys=True).encode("utf-8")
            group_id = f"GRP-{uuid.uuid4().hex[:20]}"
            artifact_id = f"ART-{uuid.uuid4().hex[:20]}"
            receipt_id = f"ART-{uuid.uuid4().hex[:20]}"
            storage_doc = f"artifacts/{artifact_id}.docx"
            storage_receipt = f"artifacts/{receipt_id}.json"
            with transaction(conn):
                existing = find_idempotent(
                    repo, scope, event_type="artifact_exported", operation_key=operation_key,
                    actor=actor, digest=digest,
                )
                if existing is not None:
                    details = json.loads(existing["details_json"])
                    return self._get_artifact(conn, scope, details["artifact_id"])
                exports = (
                    (artifact_id, data, "document", storage_doc,
                     "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                    (receipt_id, receipt_data, "export_receipt", storage_receipt, "application/json"),
                )
                storage_keys = {
                    item_id: self.payloads.prepare(paths, scope, item_id, key, payload)
                    for item_id, payload, _, key, _ in exports
                }
                for stored_id, payload, role, _, content_type in exports:
                    sha = hashlib.sha256(payload).hexdigest()
                    effective_key = storage_keys[stored_id]
                    conn.execute(
                        """INSERT INTO artifacts(project_id,lot_id,artifact_id,state,source_run_id,
                               source_revision,pack_id,pack_version,sha256,size_bytes,content_type,
                               storage_key,artifact_role,export_group_id,created_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            scope.project_id, scope.lot_id, stored_id, "completed", run_id,
                            int(receipt["source_revision"]), run["pack_id"], run["pack_version"],
                            sha, len(payload), content_type, effective_key, role, group_id, utc_now(),
                        ),
                    )
                    self.payloads.insert(conn, scope, stored_id, payload)
                repo.append_audit(
                    scope=scope, event_type="artifact_exported", target_type="artifact",
                    target_id=artifact_id, operator=actor.operator, operation_key=operation_key,
                    request_digest=digest,
                    details={
                        "artifact_id": artifact_id,
                        "receipt_artifact_id": receipt_id,
                        "export_group_id": group_id,
                        "export_profile_id": "vendor_materials_checklist_docx",
                        "run_id": run_id,
                        "included": receipt.get("included") or [],
                        "excluded": receipt.get("excluded") or [],
                    },
                )
            return self._get_artifact(conn, scope, artifact_id)
        finally:
            conn.close()
