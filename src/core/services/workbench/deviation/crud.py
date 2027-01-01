from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
from pathlib import Path
from typing import Any
from core.errors import InvalidInputError, InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.services.workbench.common import LEVELS, _naturalize_pipe_text, _requirement
from core.services.workbench.repository import StaleRevisionError, iso, json_dump, json_load, new_id
from .risk import _DeviationBase, _FLAG_VERDICT, _RANK, _VERDICT_FLAG, _build_rich_spans, _has_col, _level, _norm, _parse_dt, _sanitize_pipe_artifacts, _strip_response_style

# 与 tender.schemas.OWNER_ALLOWED 对齐（vendor/bidder/shared/commercial_team），兼容历史 business 映射为 commercial_team。
_DEV_OWNER_CANONICAL = {
    "vendor": "vendor", "supplier": "vendor", "manufacturer": "vendor", "原厂": "vendor", "厂商": "vendor",
    "bidder": "bidder", "tenderer": "bidder", "投标人": "bidder",
    "shared": "shared", "joint": "shared", "共同": "shared",
    "commercial_team": "commercial_team", "commercialteam": "commercial_team", "commercial": "commercial_team",
    "business": "commercial_team", "商务": "commercial_team", "商务部": "commercial_team",
}


def _canonical_dev_owner(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    compact = re.sub(r"[\s_\-]+", "", text.casefold())
    return _DEV_OWNER_CANONICAL.get(text) or _DEV_OWNER_CANONICAL.get(text.casefold()) or _DEV_OWNER_CANONICAL.get(compact)


class _DeviationCrudMixin(_DeviationBase):
    def _latest_requirement(self, conn, scope: Scope, req_id: str | None, revision: int | None = None) -> Any:
        if not req_id:
            return None
        if revision is not None:
            row = conn.execute(
                "SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=? AND revision=? LIMIT 1",
                (scope.project_id, scope.lot_id, req_id, revision),
            ).fetchone()
            if row is not None:
                return row
        return conn.execute(
            "SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=? "
            "ORDER BY revision DESC LIMIT 1",
            (scope.project_id, scope.lot_id, req_id),
        ).fetchone()

    @staticmethod
    def _search_text(row: dict[str, Any], requirement: Any | None, body: dict[str, Any]) -> str:
        values = [
            body.get("section_path", ""),
            body.get("requirement_text", ""),
            body.get("concise_item_name", ""),
            body.get("response_text", ""),
            body.get("deviation_note", ""),
            row.get("response_text", ""),
        ]
        if requirement is not None:
            values.extend(
                [
                    requirement["req_id"],
                    requirement["title"],
                    requirement["clause_label"] or "",
                    requirement["source_quote"],
                ]
            )
        return _norm(" ".join(str(value) for value in values if value is not None))

    def _refresh_projection(
        self, conn, scope: Scope, row_id: str, history: Any, body: dict[str, Any], *, renumber: bool = True
    ) -> None:
        requirement = self._latest_requirement(conn, scope, history["req_id"], history["requirement_revision"])
        level = _level(None, conn, scope, requirement, body)
        marker = body.get("original_marker")
        if marker is None and requirement is not None:
            quote = requirement["source_quote"] or ""
            marker = next((item for item in ("★", "▲") if item in quote), None)
        owner = _canonical_dev_owner(body.get("owner"))
        if owner is None and requirement is not None:
            owner = _canonical_dev_owner(json_load(requirement["body_json"], {}).get("owner"))
        if owner is None:
            owner = "bidder"
        verdict = body.get("verdict") or history["verdict"] or "unfilled"
        readiness = body.get("readiness_color") or (
            "black_ready" if history["evidence_ids_json"] not in {"", "[]"} else "red_pending"
        )
        deleted_at = body.get("deleted_at")
        is_deleted = bool(deleted_at or body.get("merged_into"))
        display_order = int(body.get("display_order") or 999999)
        search = self._search_text(
            {"response_text": history["response_text"]},
            requirement,
            {**body, "response_text": history["response_text"]},
        )
        domain = body.get("domain")
        if domain not in {"technical", "commercial"}:
            domain = (requirement["requirement_domain"] if requirement is not None else None) or "technical"
        try:
            rich_spans_raw = history["rich_spans_json"]
        except (KeyError, IndexError, TypeError):
            rich_spans_raw = json_dump(body.get("rich_spans") or [])
        conn.execute(
            """INSERT INTO deviation_current(
                   project_id,lot_id,row_id,current_revision,level_rank,owner,readiness,verdict,
                   is_deleted,display_order,search_text,deleted_batch_id,merged_into,domain,
                   rich_spans_json)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(project_id,lot_id,row_id) DO UPDATE SET
                   current_revision=excluded.current_revision, level_rank=excluded.level_rank,
                   owner=excluded.owner, readiness=excluded.readiness, verdict=excluded.verdict,
                   is_deleted=excluded.is_deleted, display_order=excluded.display_order,
                   search_text=excluded.search_text, deleted_batch_id=excluded.deleted_batch_id,
                   merged_into=excluded.merged_into, domain=excluded.domain,
                   rich_spans_json=excluded.rich_spans_json""",
            (
                scope.project_id,
                scope.lot_id,
                row_id,
                int(history["revision"]),
                _RANK[level],
                owner,
                readiness,
                verdict,
                1 if is_deleted else 0,
                display_order,
                search,
                body.get("deleted_batch_id"),
                body.get("merged_into"),
                domain,
                rich_spans_raw,
            ),
        )
        if renumber:
            self._renumber(conn, scope)

    def _renumber(self, conn, scope: Scope) -> None:
        rows = conn.execute(
            "SELECT row_id,level_rank,display_order FROM deviation_current "
            "WHERE project_id=? AND lot_id=? AND is_deleted=0 "
            "ORDER BY display_order,row_id COLLATE BINARY",
            (scope.project_id, scope.lot_id),
        ).fetchall()
        for index, row in enumerate(rows, start=1):
            if int(row["display_order"]) != index:
                conn.execute(
                    "UPDATE deviation_current SET display_order=? WHERE project_id=? AND lot_id=? AND row_id=?",
                    (index, scope.project_id, scope.lot_id, row["row_id"]),
                )

    def _sync_projection(self, conn, scope: Scope) -> None:
        exists = conn.execute(
            "SELECT 1 FROM deviation_current WHERE project_id=? AND lot_id=? LIMIT 1",
            (scope.project_id, scope.lot_id),
        ).fetchone()
        if exists is not None:
            return
        rows = conn.execute(
            """SELECT h.* FROM deviation_rows_v11 h JOIN (
                   SELECT row_id,MAX(revision) AS revision FROM deviation_rows_v11
                   WHERE project_id=? AND lot_id=? GROUP BY row_id
               ) x ON x.row_id=h.row_id AND x.revision=h.revision
               WHERE h.project_id=? AND h.lot_id=? ORDER BY h.row_id""",
            (scope.project_id, scope.lot_id, scope.project_id, scope.lot_id),
        ).fetchall()
        for index, row in enumerate(rows, start=1):
            body = json_load(row["body_json"], {}) or {}
            body.setdefault("display_order", index)
            self._refresh_projection(conn, scope, row["row_id"], row, body, renumber=False)
        self._renumber(conn, scope)

    def _row(self, conn, scope: Scope, row_id: str) -> dict[str, Any] | None:
        current = conn.execute(
            "SELECT * FROM deviation_current WHERE project_id=? AND lot_id=? AND row_id=?",
            (scope.project_id, scope.lot_id, row_id),
        ).fetchone()
        if current is None:
            return None
        history = conn.execute(
            "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? AND revision=?",
            (scope.project_id, scope.lot_id, row_id, int(current["current_revision"])),
        ).fetchone()
        if history is None:
            return None
        body = json_load(history["body_json"], {}) or {}
        requirement = self._latest_requirement(conn, scope, history["req_id"], history["requirement_revision"])
        req = _requirement(requirement) if requirement is not None else None
        level = _level(None, conn, scope, requirement, body)
        refs = body.get("requirement_refs")
        if not refs and requirement is not None:
            refs = [{"req_id": requirement["req_id"], "revision": int(requirement["revision"])}]
        flag = body.get("deviation_flag")
        if flag not in _FLAG_VERDICT and flag is not None:
            flag = _VERDICT_FLAG.get(history["verdict"])
        display_no = None
        if not bool(current["is_deleted"]):
            display_no = int(
                conn.execute(
                    "SELECT COUNT(*) FROM deviation_current WHERE project_id=? AND lot_id=? AND is_deleted=0 "
                    "AND domain=? AND (display_order < ? OR (display_order = ? AND row_id <= ? COLLATE BINARY))",
                    (
                        scope.project_id,
                        scope.lot_id,
                        current["domain"],
                        int(current["display_order"]),
                        int(current["display_order"]),
                        row_id,
                    ),
                ).fetchone()[0]
            )
        return {
            "row_id": row_id,
            "revision": int(history["revision"]),
            "requirement": req,
            "response_text": history["response_text"],
            "verdict": history["verdict"],
            "evidence_ids": json_load(history["evidence_ids_json"], []),
            "vendor_anchors": json_load(history["vendor_anchors_json"], []),
            "needs_sync": bool(history["needs_sync"]),
            "display_order": int(current["display_order"]),
            "display_no": display_no or None,
            "section_path": _naturalize_pipe_text(
                body.get("section_path")
                or (requirement["clause_label"] if requirement is not None else "")
                or ""
            ),
            "requirement_text": _naturalize_pipe_text(
                body.get("requirement_text")
                or (requirement["source_quote"] if requirement is not None else "")
                or ""
            ),
            "concise_item_name": _naturalize_pipe_text(
                body.get("concise_item_name")
                or (requirement["title"] if requirement is not None else "")
                or ""
            ),
            "original_marker": body.get("original_marker")
            or next(
                (m for m in ("★", "▲") if requirement is not None and m in (requirement["source_quote"] or "")), None
            ),
            "owner": current["owner"] or "bidder",
            "importance_level": level,
            "deviation_flag": flag,
            "deviation_note": body.get("deviation_note", ""),
            "readiness_color": current["readiness"] or "red_pending",
            "red_reason": body.get("red_reason"),
            "deleted_at": _parse_dt(body.get("deleted_at")),
            "deleted_batch_id": current["deleted_batch_id"],
            "requirement_refs": refs or [],
            "domain": (current["domain"]),
            "mergeable_undo": bool(
                conn.execute(
                    "SELECT 1 FROM deviation_rows_v11 h WHERE h.project_id=? AND h.lot_id=? AND h.row_id!=? "
                    "AND h.revision=(SELECT MAX(r2.revision) FROM deviation_rows_v11 r2 WHERE r2.project_id=h.project_id "
                    "AND r2.lot_id=h.lot_id AND r2.row_id=h.row_id) AND json_extract(h.body_json,'$.merged_into')=? LIMIT 1",
                    (scope.project_id, scope.lot_id, row_id, row_id),
                ).fetchone()
            ),
            "bid_section_ref": body.get("bid_section_ref"),
            "draft_issue": body.get("draft_issue"),
            "rich_spans": json_load(
                current["rich_spans_json"]
                if _has_col(current, "rich_spans_json")
                else (history["rich_spans_json"] if _has_col(history, "rich_spans_json") else "[]"),
                [],
            ),
            "product_group": _naturalize_pipe_text(
                body.get("product_group")
                or (json_load(requirement["body_json"], {}).get("product_group") if requirement is not None else None)
                or ""
            ),
            "human_locked": bool(current["human_locked"]) if _has_col(current, "human_locked") else False,
        }

    def _secret(self) -> bytes:
        configured = os.environ.get("GAW_CURSOR_SECRET")
        if configured:
            return configured.encode("utf-8")
        path = Path(self.repo.projects_root) / ".gaw-cursor-secret"
        try:
            if path.is_symlink():
                raise OSError("cursor secret must not be a symlink")
            if path.is_file():
                data = path.read_bytes()
                if len(data) >= 32:
                    os.chmod(path, 0o600)
                    return data[:32]
            key = secrets.token_bytes(32)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(path, flags, 0o600)
            except FileExistsError:
                data = path.read_bytes()
                if len(data) >= 32:
                    return data[:32]
                key = secrets.token_bytes(32)
                fd = os.open(path, os.O_WRONLY | os.O_TRUNC, 0o600)
            try:
                os.write(fd, key)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.chmod(path, 0o600)
            return key
        except OSError:
            # Never derive a predictable key from a filesystem path.
            return secrets.token_bytes(32)

    def _cursor(
        self, scope: Scope, actor: ActorContext, filters: dict[str, Any], baseline: int, revision: int, row: Any
    ) -> str:
        import json

        payload = {
            "s": [scope.project_id, scope.lot_id],
            "a": actor.operator,
            "f": filters,
            "b": baseline,
            "r": revision,
            "l": [int(row["level_rank"]), int(row["display_order"]), row["row_id"]],
        }
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        sig = hmac.new(self._secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{body}.{sig}"

    def _decode_cursor(
        self, cursor: str, scope: Scope, actor: ActorContext, filters: dict[str, Any], baseline: int, revision: int
    ) -> list[Any] | None:
        import json

        if not isinstance(cursor, str) or not cursor.isascii() or len(cursor) > 2048:
            raise InvalidInputError("分页游标无效", field="cursor")
        if "." in cursor:
            body, sig = cursor.rsplit(".", 1)
            expected = hmac.new(self._secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig.encode("ascii"), expected.encode("ascii")):
                raise InvalidInputError("分页游标无效", field="cursor")
            try:
                payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            except Exception as exc:
                raise InvalidInputError("分页游标无效", field="cursor") from exc
            if (
                payload.get("s") != [scope.project_id, scope.lot_id]
                or payload.get("a") != actor.operator
                or payload.get("f") != filters
            ):
                raise InvalidInputError("分页游标与当前筛选不匹配", field="cursor")
            if payload.get("b") != baseline or payload.get("r") != revision:
                raise InvalidStateError("分页游标已过期，请刷新后重试", code="CURSOR_STALE")
            return list(payload.get("l") or [])
        # Legacy row-id cursor is accepted only while it still denotes an active row.
        self._row_scope_row(None, scope, cursor) if False else None
        return None

    def _row_scope_row(self, conn, scope: Scope, row_id: str) -> Any:
        return conn.execute(
            "SELECT * FROM deviation_current WHERE project_id=? AND lot_id=? AND row_id=?",
            (scope.project_id, scope.lot_id, row_id),
        ).fetchone()

    def unlock_row(self, scope: Scope, actor: ActorContext, row_id: str) -> dict[str, Any]:
        """Explicit human unlock endpoint: release human_locked and emit SSE event."""
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            current = self._row(conn, scope, row_id)
            if current is None:
                raise NotFoundError("偏离行不存在", field="row_id")
            body = self._body_of(
                conn.execute(
                    "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                    "ORDER BY revision DESC LIMIT 1", (scope.project_id, scope.lot_id, row_id),
                ).fetchone()
            )
            body["human_locked"] = False
            conn.execute(
                "UPDATE deviation_current SET human_locked=0 WHERE project_id=? AND lot_id=? AND row_id=?",
                (scope.project_id, scope.lot_id, row_id),
            )
            self._write_row(conn, scope, actor, row_id, current["req_id"], 0, body,
                            response_text=current.get("response_text") or "",
                            verdict=current.get("verdict") or "needs_review", needs_sync=False)
            self._audit(conn, scope, actor, row_id, "row.unlock", {"outcome": "human_unlocked"})
            revision = self.repo.bump(conn, scope, "deviation_revision")
            try:
                self.core.workbench.events.emit(
                    conn, scope, actor, event_type="human_lock.changed", module="deviation",
                    target_ids=[row_id], summary={"action_id": "deviation.unlock", "module": "deviation",
                                                  "revision": revision},
                )
            except Exception:
                pass
            return {"row_id": row_id, "human_locked": False, "deviation_revision": revision}

    def view(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        level: str | None = None,
        verdict: str | None = None,
        readiness: str | None = None,
        owner: str | None = None,
        search: str | None = None,
        include_deleted: bool = False,
        domain: str = "all",
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        level = level or "all"
        readiness = readiness or "all"
        if domain not in {"all", "technical", "commercial"}:
            raise InvalidInputError("领域筛选条件不对，本次查询未执行；请选择技术、商务或全部后重新查询。", field="domain",
                                    details={"user_message": "领域筛选条件不对，本次没有查询；请改选技术、商务或全部。"})
        if level not in {"all", "important", *LEVELS}:
            raise InvalidInputError("条款档位筛选条件不对，本次查询未执行；请重新选择档位后查询。", field="level",
                                    details={"user_message": "条款档位筛选条件不对，本次没有查询；请重新选择档位。"})
        if readiness not in {"all", "red_pending", "black_ready", "needs_vendor_confirm"}:
            raise InvalidInputError("就绪状态筛选条件不对，本次查询未执行；请重新选择状态后查询。", field="readiness",
                                    details={"user_message": "就绪状态筛选条件不对，本次没有查询；请重新选择标红或已就绪状态。"})
        if owner and owner not in {"vendor", "bidder", "shared", "commercial_team", "business"}:
            raise InvalidInputError(
                "责任方筛选值不对，本次查询没有按错误条件执行；请改选投标人、原厂、共同或商务团队后重新查询。",
                field="owner",
                details={"user_message": "责任方筛选值不对，本次查询未执行；请改选投标人、原厂、共同或商务团队后重新查询。"},
            )
        search = (search or "").strip()[:200]
        if include_deleted and not self.core.access.allowed(actor, scope, "lot.mutate"):
            from core.errors import ScopeDeniedError

            raise ScopeDeniedError("当前身份无权查看已删除行")
        with self.repo.open(scope, actor) as (_, conn, _repo):
            self._sync_projection(conn, scope)
            state = self.repo.state(conn, scope)
            baseline, revision = int(state["baseline_revision"]), int(state["deviation_revision"])
            filters = {
                "level": level,
                "readiness": readiness,
                "owner": owner,
                "verdict": verdict,
                "search": _norm(search),
                "include_deleted": bool(include_deleted),
                "domain": domain,
            }

            def where(
                include_level: bool = True, include_readiness: bool = True, include_cursor: bool = True
            ) -> tuple[str, list[Any]]:
                parts = ["project_id=?", "lot_id=?"]
                params: list[Any] = [scope.project_id, scope.lot_id]
                if not include_deleted:
                    parts.append("is_deleted=0")
                    parts.append(
                        "EXISTS (SELECT 1 FROM deviation_rows_v11 hh "
                        "WHERE hh.project_id=deviation_current.project_id "
                        "AND hh.lot_id=deviation_current.lot_id "
                        "AND hh.row_id=deviation_current.row_id "
                        "AND hh.revision=deviation_current.current_revision "
                        "AND (hh.req_id IS NULL OR EXISTS (SELECT 1 FROM v11_requirements rr "
                        "WHERE rr.project_id=hh.project_id AND rr.lot_id=hh.lot_id "
                        "AND rr.req_id=hh.req_id AND rr.is_current=1)))"
                    )
                if domain != "all":
                    parts.append("domain=?")
                    params.append(domain)
                if owner:
                    parts.append("owner=?")
                    params.append(owner)
                if verdict:
                    parts.append("verdict=?")
                    params.append(verdict)
                if include_level and level != "all":
                    ranks = [0, 1, 2] if level == "important" else [_RANK[level]]
                    parts.append("level_rank IN ({})".format(",".join("?" for _ in ranks)))
                    params.extend(ranks)
                if include_readiness and readiness != "all":
                    parts.append("readiness=?")
                    params.append(readiness)
                if search:
                    parts.append("instr(lower(search_text), lower(?)) > 0")
                    params.append(search)
                return " AND ".join(parts), params

            cursor_row = None
            if cursor:
                cursor_row = self._decode_cursor(cursor, scope, actor, filters, baseline, revision)
                if cursor_row is None:
                    legacy = self._row_scope_row(conn, scope, cursor)
                    if legacy is None:
                        raise InvalidInputError("分页游标无效", field="cursor")
                    cursor_row = [int(legacy["level_rank"]), int(legacy["display_order"]), legacy["row_id"]]
            sql, params = where()
            if cursor_row is not None:
                sql += " AND (display_order > ? OR (display_order = ? AND row_id > ? COLLATE BINARY))"
                params.extend([cursor_row[1], cursor_row[1], cursor_row[2]])
            sql += " ORDER BY display_order,row_id COLLATE BINARY LIMIT ?"
            params.append(limit + 1)
            selected = conn.execute(f"SELECT * FROM deviation_current WHERE {sql}", tuple(params)).fetchall()
            has_more = len(selected) > limit
            selected = selected[:limit]
            items = []
            for current in selected:
                row = self._row(conn, scope, current["row_id"])
                if row is not None:
                    row["deviation_revision"] = revision
                    items.append(row)
            next_cursor = self._cursor(scope, actor, filters, baseline, revision, selected[-1]) if has_more else None

            # Counts: each dimension excludes its own filter, never cursor/limit.
            def grouped(include_level: bool, include_readiness: bool, column: str) -> dict[Any, int]:
                sql2, params2 = where(include_level, include_readiness, False)
                rows = conn.execute(
                    f"SELECT {column},COUNT(*) AS n FROM deviation_current WHERE {sql2} GROUP BY {column}",
                    tuple(params2),
                ).fetchall()
                return {row[column]: int(row["n"]) for row in rows}

            level_counts = grouped(False, True, "level_rank")
            ready_counts = grouped(True, False, "readiness")
            sql2, params2 = where(False, False, False)
            all_count = int(
                conn.execute(f"SELECT COUNT(*) FROM deviation_current WHERE {sql2}", tuple(params2)).fetchone()[0]
            )
            matched_sql = sql2 + (
                " AND EXISTS (SELECT 1 FROM deviation_rows_v11 h WHERE h.project_id=deviation_current.project_id "
                "AND h.lot_id=deviation_current.lot_id AND h.row_id=deviation_current.row_id "
                "AND h.revision=deviation_current.current_revision AND h.req_id IS NOT NULL)"
            )
            matched = int(
                conn.execute(f"SELECT COUNT(*) FROM deviation_current WHERE {matched_sql}", tuple(params2)).fetchone()[
                    0
                ]
            )
            counts = {
                "all": all_count,
                "important": sum(level_counts.get(i, 0) for i in range(3)),
                "star_disqualify": level_counts.get(0, 0),
                "triangle_key": level_counts.get(1, 0),
                "scoring": level_counts.get(2, 0),
                "normal": level_counts.get(3, 0),
                "red_pending": ready_counts.get("red_pending", 0),
                "black_ready": ready_counts.get("black_ready", 0),
                "matched": matched,
            }
            needs_sync = int(
                conn.execute(
                    "SELECT COUNT(*) FROM deviation_rows_v11 h JOIN (SELECT row_id,MAX(revision) AS revision "
                    "FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? GROUP BY row_id) x "
                    "ON x.row_id=h.row_id AND x.revision=h.revision "
                    "JOIN deviation_current c ON c.project_id=h.project_id AND c.lot_id=h.lot_id "
                    "AND c.row_id=h.row_id AND c.is_deleted=0 "
                    "WHERE h.project_id=? AND h.lot_id=? AND h.needs_sync=1 "
                    "AND (h.req_id IS NULL OR EXISTS (SELECT 1 FROM v11_requirements rr "
                    "WHERE rr.project_id=h.project_id AND rr.lot_id=h.lot_id AND rr.req_id=h.req_id "
                    "AND rr.is_current=1))",
                    (scope.project_id, scope.lot_id, scope.project_id, scope.lot_id),
                ).fetchone()[0]
            )
            counts["needs_sync"] = needs_sync
            domain_rows = conn.execute(
                "SELECT domain,COUNT(*) AS n FROM deviation_current WHERE project_id=? AND lot_id=? "
                "AND is_deleted=0 GROUP BY domain",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            domain_counts = {row["domain"]: int(row["n"]) for row in domain_rows}
            groups = [{"level": key, "count": counts[key]} for key in LEVELS]
            return {
                "baseline_revision": baseline,
                "revision": revision,
                "groups": groups,
                "items": items,
                "next_cursor": next_cursor,
                "counts": counts,
                "needs_sync": needs_sync,
                "domain": domain,
                "domain_counts": {
                    "technical": domain_counts.get("technical", 0),
                    "commercial": domain_counts.get("commercial", 0),
                },
            }

    def _check_revision(self, conn, scope: Scope, expected: int | None) -> int:
        current = int(self.repo.state(conn, scope)["deviation_revision"])
        if expected is not None and expected != current:
            raise StaleRevisionError("偏离表已更新，请刷新后重试", details={"current_revision": current})
        return current

    @staticmethod
    def _body_of(row: Any) -> dict[str, Any]:
        return json_load(row["body_json"], {}) if row is not None else {}

    def _write_row(
        self,
        conn,
        scope: Scope,
        actor: ActorContext,
        row_id: str,
        req_id: str | None,
        requirement_revision: int | None,
        body: dict[str, Any],
        *,
        response_text: str,
        verdict: str,
        evidence_ids: list[str] | None = None,
        vendor_anchors: list[dict[str, Any]] | None = None,
        needs_sync: bool = False,
        normalize_response: bool = True,
    ) -> Any:
        prior = conn.execute(
            "SELECT COALESCE(MAX(revision),0) FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=?",
            (scope.project_id, scope.lot_id, row_id),
        ).fetchone()[0]
        revision = int(prior) + 1
        domain = body.get("domain")
        if domain not in {"technical", "commercial"}:
            requirement = self._latest_requirement(conn, scope, req_id, requirement_revision)
            domain = (requirement["requirement_domain"] if requirement is not None else None) or "technical"
        if normalize_response:
            response_text = _strip_response_style(_sanitize_pipe_artifacts(response_text))
        raw_spans = body.get("rich_spans")
        if (
            isinstance(raw_spans, list)
            and raw_spans
            and all(isinstance(item, dict) and isinstance(item.get("text"), str) for item in raw_spans)
            and "".join(item["text"] for item in raw_spans) == response_text
        ):
            rich_spans = raw_spans
        else:
            requirement = self._latest_requirement(conn, scope, req_id, requirement_revision)
            quote = str(requirement["source_quote"] if requirement is not None else body.get("requirement_text") or "")
            rich_spans = _build_rich_spans(
                response_text,
                quote=quote,
                verified_specs=body.get("verified_specs") or body.get("vendor_verified_specs"),
                asset_id=body.get("asset_id"),
                vendor_id=body.get("vendor_id"),
            )
        body = {**body, "domain": domain, "rich_spans": rich_spans}
        conn.execute(
            """INSERT INTO deviation_rows_v11(project_id,lot_id,row_id,revision,req_id,
                   requirement_revision,response_text,verdict,evidence_ids_json,vendor_anchors_json,
                   needs_sync,body_json,operator,created_at,domain,rich_spans_json)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                scope.project_id,
                scope.lot_id,
                row_id,
                revision,
                req_id,
                requirement_revision,
                response_text,
                verdict,
                json_dump(evidence_ids or []),
                json_dump(vendor_anchors or []),
                1 if needs_sync else 0,
                json_dump(body),
                actor.operator,
                iso(),
                domain,
                json_dump(rich_spans),
            ),
        )
        history = conn.execute(
            "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? AND revision=?",
            (scope.project_id, scope.lot_id, row_id, revision),
        ).fetchone()
        self._refresh_projection(conn, scope, row_id, history, body)
        return history

    def _audit(
        self, conn, scope: Scope, actor: ActorContext, row_id: str | None, event_type: str, payload: dict[str, Any]
    ) -> None:
        from core.security.audit_envelope import build_audit_envelope

        audit_env = build_audit_envelope(actor, scope=scope)
        conn.execute(
            "INSERT INTO deviation_audit_events(project_id,lot_id,event_id,row_id,event_type,payload_json,operator,created_at,"
            "org_id,actor_id,actor_type,trace_id,delegated_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                scope.project_id,
                scope.lot_id,
                new_id("DEV-EVT"),
                row_id,
                event_type,
                json_dump(payload),
                actor.operator,
                iso(),
                audit_env["org_id"], audit_env["actor_id"], audit_env["actor_type"],
                audit_env["trace_id"], audit_env["delegated_by"],
            ),
        )

    def _batch(
        self,
        conn,
        scope: Scope,
        actor: ActorContext,
        kind: str,
        operation_key: str,
        base: int,
        target: int,
        members: list[dict[str, Any]],
        reason: str | None = None,
    ) -> str:
        batch_id = new_id("DEL" if kind == "delete" else "BATCH")
        conn.execute(
            """INSERT INTO deviation_edit_batches(project_id,lot_id,batch_id,kind,actor,operation_key,
                   base_revision,target_revision,reason,members_json,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                scope.project_id,
                scope.lot_id,
                batch_id,
                kind,
                actor.operator,
                operation_key,
                base,
                target,
                reason,
                json_dump(members),
                iso(),
            ),
        )
        return batch_id

    @staticmethod
    def _default_order(conn, scope: Scope) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(display_order),0)+1 FROM deviation_current WHERE project_id=? AND lot_id=?",
            (scope.project_id, scope.lot_id),
        ).fetchone()
        return int(row[0]) if row is not None else 1

    @staticmethod
    def _flag(value: Any, verdict: Any = None) -> tuple[str | None, str]:
        if value in _FLAG_VERDICT:
            mapped = _FLAG_VERDICT[value]
        elif value is None:
            mapped = _VERDICT_FLAG.get(verdict or "unfilled")
        else:
            mapped = None
        if verdict and value is not None and _FLAG_VERDICT.get(value) != verdict:
            raise InvalidInputError("偏离结论与偏离标记不一致", field="deviation_flag")
        return value if value in _FLAG_VERDICT else None, mapped or "unfilled"

    def _black_allowed(self, requirement_text: str, response_text: str, evidence_ids: list[str] | None) -> bool:
        if evidence_ids:
            return True
        product = any(
            word in requirement_text for word in ("设备", "产品", "参数", "型号", "授权", "BOM", "彩页", "检测", "原厂")
        )
        return bool(response_text.strip()) and not product

    def create_row(self, scope: Scope, actor: ActorContext, body: Any) -> dict[str, Any]:
        request = body.model_dump(mode="json") if hasattr(body, "model_dump") else dict(body)
        op = request.get("operation_key")
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            if op:
                previous = self.repo.idempotent(conn, scope, actor, "deviation.row.create", op, request)
                if previous:
                    return previous
            self._check_revision(conn, scope, request.get("expected_deviation_revision"))
            text = str(request.get("requirement_text") or "").strip()
            if not text:
                raise InvalidInputError("手工偏离行必须填写招标要求", field="requirement_text")
            readiness = request.get("readiness_color") or "red_pending"
            evidence = request.get("evidence_ids") or []
            if readiness == "black_ready" and not self._black_allowed(text, request.get("response_text", ""), evidence):
                raise InvalidInputError("该行缺少可复核证据，不能直接标为黑字已坐实", field="readiness_color")
            flag, verdict = self._flag(request.get("deviation_flag"), request.get("verdict"))
            if request.get("verdict") and not request.get("deviation_flag"):
                flag = _VERDICT_FLAG.get(request["verdict"])
            if request.get("response_text", "").strip() and flag is None:
                flag = "pending_evidence"
                verdict = "needs_review"
            if readiness == "black_ready" and verdict in {"unfilled", "needs_review"}:
                if flag in {None, "pending_evidence"}:
                    flag = "none"
                verdict = _FLAG_VERDICT.get(flag or "none", "no_deviation")
            row_id = new_id("ROW")
            body_json = {
                "section_path": request.get("section_path", ""),
                "requirement_text": text,
                "concise_item_name": request.get("concise_item_name", ""),
                "original_marker": request.get("original_marker"),
                "owner": request.get("owner", "bidder"),
                "importance_level": request.get("importance_level", "normal"),
                "deviation_flag": flag,
                "deviation_note": request.get("deviation_note", ""),
                "readiness_color": readiness,
                "red_reason": None if readiness == "black_ready" else "手工新增，待核证据",
                "display_order": self._default_order(conn, scope),
                "requirement_refs": [],
                "domain": request.get("domain", "technical"),
                "bid_section_ref": request.get("bid_section_ref"),
            }
            self._write_row(
                conn,
                scope,
                actor,
                row_id,
                None,
                None,
                body_json,
                response_text=request.get("response_text", ""),
                verdict=verdict,
                evidence_ids=evidence,
            )
            revision = self.repo.bump(conn, scope, "deviation_revision")
            self._audit(conn, scope, actor, row_id, "row.create", {"after": body_json})
            result = {"deviation_revision": revision, "row": self._row(conn, scope, row_id)}
            if op:
                self.repo.remember(conn, scope, actor, "deviation.row.create", op, request, result)
            return result

    def set_readiness(self, scope: Scope, actor: ActorContext, body: Any) -> dict[str, Any]:
        request = body.model_dump(mode="json") if hasattr(body, "model_dump") else dict(body)
        if actor.actor_type != "human" or actor.request_id == "mcp":
            raise InvalidInputError("只有人工操作者可以调整偏离就绪度", field="actor")
        self.core.access.authorize(actor, scope, "lot.mutate")
        rows = request.get("rows") or []
        if not rows or len(rows) > 200:
            raise InvalidInputError("就绪度行数必须在 1 到 200 之间", field="rows")
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            previous = self.repo.idempotent(
                conn, scope, actor, "deviation.readiness", request["operation_key"], request
            )
            if previous:
                return previous
            self._check_revision(conn, scope, request.get("expected_deviation_revision"))
            candidates = []
            for item in rows:
                current = self._row(conn, scope, item["row_id"])
                if current is None or current["domain"] != request.get("domain", "technical"):
                    raise NotFoundError("偏离行不存在或不属于当前领域", field="row_id")
                if current["revision"] != item["expected_revision"]:
                    raise StaleRevisionError("偏离行已被修改，请刷新后重试")
                if not (current.get("response_text") or "").strip():
                    raise InvalidInputError("空应答不能转为已核实", field="row_id")
                candidates.append((current, item))
            if (
                request.get("readiness_color") == "black_ready"
                and not str(request.get("readiness_reason") or "").strip()
            ):
                raise InvalidInputError("转黑必须填写核实说明", field="readiness_reason")
            for current, _item in candidates:
                last = conn.execute(
                    "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                    "ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, current["row_id"]),
                ).fetchone()
                body_json = self._body_of(last)
                body_json.update(
                    {
                        "readiness_color": request["readiness_color"],
                        "red_reason": None
                        if request["readiness_color"] == "black_ready"
                        else request.get("readiness_reason"),
                    }
                )
                self._write_row(
                    conn,
                    scope,
                    actor,
                    current["row_id"],
                    last["req_id"],
                    last["requirement_revision"],
                    body_json,
                    response_text=last["response_text"],
                    verdict=last["verdict"],
                    evidence_ids=self._json_list(last["evidence_ids_json"]),
                    vendor_anchors=self._json_dict_list(last["vendor_anchors_json"]),
                )
                self._audit(
                    conn,
                    scope,
                    actor,
                    current["row_id"],
                    "row.readiness",
                    {
                        "before": current["readiness_color"],
                        "after": request["readiness_color"],
                        "reason": request.get("readiness_reason"),
                    },
                )
            revision = self.repo.bump(conn, scope, "deviation_revision")
            result = {
                "revision": revision,
                "deviation_revision": revision,
                "row_ids": [item["row_id"] for item, _ in candidates],
            }
            self.repo.remember(conn, scope, actor, "deviation.readiness", request["operation_key"], request, result)
            return result

    @staticmethod
    def _json_list(value: str) -> list[str]:
        loaded = json_load(value, []) if value else []
        return [str(item) for item in loaded]

    @staticmethod
    def _json_dict_list(value: str) -> list[dict[str, Any]]:
        loaded = json_load(value, []) if value else []
        return [item for item in loaded if isinstance(item, dict)]
