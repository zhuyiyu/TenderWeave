"""`【待填写：…】` placeholder scan and per-item audited batch fill."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from core.errors import InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.contracts.workflow import (
    BatchFillRequest,
    BatchFillResult,
    BatchFillResultItem,
    PlaceholderView,
)
from core.services.common import find_idempotent, load_repo, request_digest
from core.storage.business import insert_placeholder_if_absent
from core.storage.db import transaction, utc_now

_PLACEHOLDER = re.compile(r"【待填写：([^】]*)】")


class PlaceholderService:
    def __init__(self, projects_root: Path) -> None:
        self.projects_root = projects_root.resolve()

    def scan(self, scope: Scope, actor: ActorContext, *, item_id: str | None = None) -> list[PlaceholderView]:
        paths, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            rows = repo.current_items(scope, item_kind="draft")
            if item_id:
                rows = [row for row in rows if row["item_id"] == item_id]
            with transaction(conn):
                for row in rows:
                    body = json.loads(row["body_json"])
                    text = str(body.get("response_text", ""))
                    for index, match in enumerate(_PLACEHOLDER.finditer(text), start=1):
                        label = match.group(1).strip() or "未命名缺项"
                        field_id = f"response_text_{index}"
                        key = hashlib.sha1(
                            f"{row['item_id']}|{field_id}|{label}".encode("utf-8")
                        ).hexdigest()[:16]
                        placeholder_id = f"PH-{key}"
                        insert_placeholder_if_absent(conn, scope, placeholder_id, row["item_id"], field_id, label)
            return self.list(scope, actor, item_id=item_id)
        finally:
            conn.close()

    def list(
        self, scope: Scope, actor: ActorContext, *, item_id: str | None = None
    ) -> list[PlaceholderView]:
        paths, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            sql = "SELECT * FROM placeholders WHERE project_id=? AND lot_id=?"
            params: list[object] = [scope.project_id, scope.lot_id]
            if item_id:
                sql += " AND item_id=?"
                params.append(item_id)
            sql += " ORDER BY item_id, field_id"
            return [
                PlaceholderView(
                    scope=scope,
                    placeholder_id=row["placeholder_id"],
                    item_id=row["item_id"],
                    field_id=row["field_id"],
                    label=row["label"],
                    value=row["value"],
                    state=row["state"],
                    revision=int(row["revision"]),
                )
                for row in conn.execute(sql, params).fetchall()
            ]
        finally:
            conn.close()

    def batch_fill(
        self, req: BatchFillRequest, actor: ActorContext
    ) -> BatchFillResult:
        results: list[BatchFillResultItem] = []
        paths, conn, repo = load_repo(self.projects_root, req.scope, actor)
        try:
            for item in req.items:
                item_digest = request_digest(item.model_dump(mode="json"))
                existing = find_idempotent(
                    repo,
                    req.scope,
                    event_type="placeholder_filled",
                    operation_key=item.operation_key,
                    actor=actor,
                    digest=item_digest,
                )
                if existing is not None:
                    details = json.loads(existing["details_json"])
                    results.append(
                        BatchFillResultItem(
                            placeholder_id=item.placeholder_id,
                            ok=True,
                            revision=details.get("revision"),
                        )
                    )
                    continue
                row = conn.execute(
                    "SELECT * FROM placeholders WHERE project_id=? AND lot_id=? AND placeholder_id=?",
                    (req.scope.project_id, req.scope.lot_id, item.placeholder_id),
                ).fetchone()
                if row is None:
                    results.append(
                        BatchFillResultItem(
                            placeholder_id=item.placeholder_id, ok=False,
                            code="NOT_FOUND", message="缺项不存在",
                        )
                    )
                    continue
                if int(row["revision"]) != item.expected_revision:
                    results.append(
                        BatchFillResultItem(
                            placeholder_id=item.placeholder_id, ok=False,
                            code="INVALID_STATE", message="缺项 revision 冲突",
                        )
                    )
                    continue
                if row["state"] == "filled":
                    results.append(
                        BatchFillResultItem(
                            placeholder_id=item.placeholder_id, ok=True,
                            revision=int(row["revision"]),
                        )
                    )
                    continue
                ledger_row = repo.current_item(req.scope, row["item_id"])
                if ledger_row is None:
                    results.append(
                        BatchFillResultItem(
                            placeholder_id=item.placeholder_id, ok=False,
                            code="NOT_FOUND", message="草稿条目不存在",
                        )
                    )
                    continue
                body = json.loads(ledger_row["body_json"])
                text = str(body.get("response_text", ""))
                token = f"【待填写：{row['label']}】"
                if token not in text:
                    results.append(
                        BatchFillResultItem(
                            placeholder_id=item.placeholder_id, ok=False,
                            code="STALE_PLACEHOLDER", message="草稿中已不存在该占位",
                        )
                    )
                    continue
                body["response_text"] = text.replace(token, item.value)
                with transaction(conn):
                    new_revision = repo.add_item(
                        scope=req.scope,
                        item_id=row["item_id"],
                        item_kind="draft",
                        stage=int(ledger_row["stage"]),
                        body=body,
                        operator=actor.operator,
                        pack_id=ledger_row["pack_id"],
                        pack_version=ledger_row["pack_version"],
                        status="candidate",
                        ext_json=json.loads(ledger_row["ext_json"]),
                    )
                    conn.execute(
                        """UPDATE placeholders SET value=?, state='filled', revision=revision+1,
                               operator=?, source=?, updated_at=? WHERE project_id=? AND lot_id=?
                               AND placeholder_id=?""",
                        (
                            item.value, actor.operator, item.source, utc_now(),
                            req.scope.project_id, req.scope.lot_id, item.placeholder_id,
                        ),
                    )
                    repo.append_audit(
                        scope=req.scope, event_type="placeholder_filled",
                        target_type="placeholder", target_id=item.placeholder_id,
                        operator=actor.operator, operation_key=item.operation_key,
                        request_digest=item_digest,
                        details={
                            "placeholder_id": item.placeholder_id,
                            "item_id": row["item_id"],
                            "draft_revision": new_revision,
                            "revision": item.expected_revision + 1,
                        },
                    )
                results.append(
                    BatchFillResultItem(
                        placeholder_id=item.placeholder_id,
                        ok=True,
                        revision=item.expected_revision + 1,
                    )
                )
            return BatchFillResult(items=results)
        finally:
            conn.close()
