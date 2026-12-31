"""Shared helpers for the §11 annotation/outline/template/deviation services."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any

from core.errors import (
    AnnotationWindowClosedError,
    InvalidInputError,
    NotFoundError,
    ScopeDeniedError,
    SourceChangedError,
    StaleOutlineRevisionError,
    StaleSourceVersionError,
    StaleRevisionError,
)
from core.models import ActorContext, Scope
from core.storage.contracts import ScopedConnection
from core.storage.db import parse_utc
from core.storage.originals import OriginalsStore
from core.storage.worldirs import read_work_bytes

OUTLINE_REF_RE = r"\[\[REF:(SEC-[A-Za-z0-9_-]{2,48})(?:\|(?:mode=)?(full|number|title))?\]\]"
_OUTLINE_REF = re.compile(OUTLINE_REF_RE)


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def loads(value: Any, default: Any = None) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


def digest(value: Any) -> str:
    return hashlib.sha256(dumps(value).encode("utf-8")).hexdigest()


def new_id(prefix: str) -> str:
    # Pack §11.1 identifiers are uppercase A-Z0-9_- (ANN-/SEC-/TPL-).
    return f"{prefix}-{uuid.uuid4().hex[:20].upper()}"


def lot_state(conn: ScopedConnection, scope: Scope) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM lots WHERE project_id=? AND lot_id=?",
        (scope.project_id, scope.lot_id),
    ).fetchone()
    if row is None:
        raise NotFoundError("标包不存在", field="lot_id")
    state = conn.execute(
        "SELECT annotation_revision,outline_revision FROM lot_phase3_state WHERE project_id=? AND lot_id=?",
        (scope.project_id, scope.lot_id),
    ).fetchone()
    payload = dict(row)
    payload["annotation_revision"] = int(state["annotation_revision"]) if state else 1
    payload["outline_revision"] = int(state["outline_revision"]) if state else 1
    return payload


def ensure_lot_state(conn: ScopedConnection, scope: Scope) -> None:
    conn.execute(
        """INSERT INTO lot_phase3_state(project_id,lot_id,annotation_revision,outline_revision)
           VALUES(?,?,1,1) ON CONFLICT(project_id,lot_id) DO NOTHING""",
        (scope.project_id, scope.lot_id),
    )


def bump_annotation_revision(conn: ScopedConnection, scope: Scope) -> int:
    ensure_lot_state(conn, scope)
    conn.execute(
        """UPDATE lot_phase3_state SET annotation_revision=annotation_revision+1
           WHERE project_id=? AND lot_id=?""",
        (scope.project_id, scope.lot_id),
    )
    row = conn.execute(
        "SELECT annotation_revision FROM lot_phase3_state WHERE project_id=? AND lot_id=?",
        (scope.project_id, scope.lot_id),
    ).fetchone()
    return int(row["annotation_revision"])


def bump_outline_revision(conn: ScopedConnection, scope: Scope) -> int:
    ensure_lot_state(conn, scope)
    conn.execute(
        """UPDATE lot_phase3_state SET outline_revision=outline_revision+1
           WHERE project_id=? AND lot_id=?""",
        (scope.project_id, scope.lot_id),
    )
    row = conn.execute(
        "SELECT outline_revision FROM lot_phase3_state WHERE project_id=? AND lot_id=?",
        (scope.project_id, scope.lot_id),
    ).fetchone()
    return int(row["outline_revision"])


def require_outline_revision(conn: ScopedConnection, scope: Scope, expected: int) -> dict[str, Any]:
    row = lot_state(conn, scope)
    current = int(row["outline_revision"] or 1)
    if current != expected:
        raise StaleOutlineRevisionError(
            f"大纲 revision 已变化（当前 {current}，请求 {expected}）",
            field="expected_outline_revision",
            details={"current": current},
        )
    return row


def require_annotation_revision(conn: ScopedConnection, scope: Scope, expected: int) -> dict[str, Any]:
    row = lot_state(conn, scope)
    current = int(row["annotation_revision"] or 1)
    if current != expected:
        raise StaleRevisionError(
            f"标注集合 revision 已变化（当前 {current}，请求 {expected}）",
            field="expected_annotation_revision",
            details={"current": current},
        )
    return row


def require_cp2_window(
    conn: ScopedConnection,
    scope: Scope,
    *,
    run_id: str,
    checkpoint_id: str,
    expected_revision: int,
) -> sqlite3.Row:
    row = conn.execute(
        """SELECT c.* FROM checkpoints c
           JOIN workflow_runs r ON r.project_id=c.project_id AND r.lot_id=c.lot_id AND r.run_id=c.run_id
           WHERE c.project_id=? AND c.lot_id=? AND c.run_id=? AND c.checkpoint_id=?""",
        (scope.project_id, scope.lot_id, run_id, checkpoint_id),
    ).fetchone()
    if row is None:
        raise AnnotationWindowClosedError("补标窗口不存在或不属于指定运行")
    if row["stage"] != 2 or row["status"] != "pending":
        raise AnnotationWindowClosedError("仅 Stage 2 的 CP2 待审窗口允许补标")
    if int(row["revision"]) != expected_revision:
        raise StaleRevisionError(
            f"CP2 revision 已变化（当前 {row['revision']}）",
            field="expected_checkpoint_revision",
            details={"current": int(row["revision"])},
        )
    return row


def operation_replay(
    conn: ScopedConnection,
    scope: Scope,
    *,
    event_type: str,
    operation_key: str,
    actor: ActorContext,
    request_sha: str,
) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT * FROM audit_logs WHERE project_id=? AND lot_id=? AND event_type=?
           AND operation_key=? AND operator=? ORDER BY occurred_at DESC LIMIT 1""",
        (scope.project_id, scope.lot_id, event_type, operation_key, actor.operator),
    ).fetchone()
    if row is None:
        return None
    if row["request_digest"] and row["request_digest"] != request_sha:
        from core.errors import OperationKeyConflictError

        raise OperationKeyConflictError("同一 operation_key 提交了不同请求内容")
    return loads(row["details_json"], {})


def append_audit(
    conn: ScopedConnection,
    scope: Scope,
    *,
    event_type: str,
    target_type: str,
    target_id: str,
    actor: ActorContext,
    operation_key: str,
    request_sha: str,
    details: dict[str, Any],
) -> None:
    from core.storage.db import new_audit_id, utc_now
    from core.security.audit_envelope import build_audit_envelope

    audit_env = build_audit_envelope(actor, scope=scope)
    conn.execute(
        """INSERT INTO audit_logs(project_id,lot_id,audit_id,event_type,target_type,target_id,
               operator,operation_key,request_digest,details_json,occurred_at,
               org_id,actor_id,actor_type,trace_id,delegated_by)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            scope.project_id,
            scope.lot_id,
            new_audit_id(),
            event_type,
            target_type,
            target_id,
            actor.operator,
            operation_key,
            request_sha,
            dumps(details),
            utc_now(),
            audit_env["org_id"], audit_env["actor_id"], audit_env["actor_type"],
            audit_env["trace_id"], audit_env["delegated_by"],
        ),
    )


def registered_source_work_size(
    conn: ScopedConnection, paths: Any, scope: Scope, source_doc_id: str,
) -> int | None:
    """Return the work-file byte size for a registered source, or None."""
    row = conn.execute(
        "SELECT relative_path FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=?",
        (scope.project_id, scope.lot_id, source_doc_id),
    ).fetchone()
    if row is None:
        return None
    rel = str(row["relative_path"] or "")
    if not rel.startswith("02_work/"):
        return None
    try:
        target = paths.work_lot(scope.lot_id) / Path(rel).name
        return int(target.stat().st_size)
    except OSError:
        return None


def read_registered_source_bytes(
    conn: ScopedConnection, paths: Any, scope: Scope, source_doc_id: str
) -> bytes:
    row = conn.execute(
        "SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=?",
        (scope.project_id, scope.lot_id, source_doc_id),
    ).fetchone()
    if row is None:
        raise NotFoundError(f"资料不存在: {source_doc_id}", field="source_doc_id")
    rel = str(row["relative_path"])
    data: bytes | None
    if rel.startswith("01_originals/"):
        data = OriginalsStore(paths).read_original(scope.lot_id, rel).data
    elif rel.startswith("02_work/"):
        data = read_work_bytes(paths, scope.lot_id, Path(rel).name)
    else:
        raise ScopeDeniedError("资料路径不在受信原件/工作目录内")
    if data is None:
        raise NotFoundError("资料文件不存在", field="source_doc_id")
    actual = hashlib.sha256(data).hexdigest()
    if actual != row["sha256"]:
        raise SourceChangedError(f"资料 SHA-256 与登记版本不一致: {source_doc_id}")
    return data


def verify_source_binding(
    conn: ScopedConnection,
    scope: Scope,
    *,
    source_doc_id: str,
    source_version: str,
    source_sha256: str,
    unit_id: int,
) -> sqlite3.Row:
    source = conn.execute(
        "SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=?",
        (scope.project_id, scope.lot_id, source_doc_id),
    ).fetchone()
    if source is None:
        raise NotFoundError(f"资料不存在: {source_doc_id}", field="source_doc_id")
    if source["version_label"] != source_version or source["sha256"] != source_sha256:
        raise StaleSourceVersionError(
            "来源业务版次(version_label)或 SHA-256 已变化，请刷新后重选"
        )
    unit = conn.execute(
        """SELECT * FROM source_units WHERE project_id=? AND lot_id=? AND source_doc_id=? AND unit_id=?""",
        (scope.project_id, scope.lot_id, source_doc_id, unit_id),
    ).fetchone()
    if unit is None:
        raise InvalidInputError("来源切片不存在或不属于当前版本", field="unit_id")
    return unit


def validate_selection(unit_row: sqlite3.Row, char_start: int, char_end: int, quote: str) -> str:
    text = str(unit_row["raw_text"])
    if char_start < 0 or char_end <= char_start or char_end > len(text):
        raise InvalidInputError("选区偏移越界", field="char_start")
    actual = text[char_start:char_end]
    if actual != quote:
        raise InvalidInputError("选区原文与当前来源版本不一致，拒绝保存", field="quote")
    if not actual.strip():
        raise InvalidInputError("选区不能为空白", field="quote")
    return actual


def parse_outline_refs(text: str) -> list[dict[str, Any]]:
    return [
        {
            "token": match.group(0),
            "target_section_id": match.group(1),
            "mode": match.group(2) or "full",
            "char_start": match.start(),
            "char_end": match.end(),
        }
        for match in _OUTLINE_REF.finditer(text)
    ]


def render_outline_refs(text: str, numbers: dict[str, str], titles: dict[str, str]) -> str:
    parts = []
    offset = 0
    for ref in parse_outline_refs(text):
        parts.append(text[offset:ref["char_start"]])
        section_id = ref["target_section_id"]
        number, title = numbers.get(section_id), titles.get(section_id)
        if number is None or title is None:
            parts.append(ref["token"])
        else:
            parts.append({"number": number, "title": title, "full": f"{number} {title}"}[ref["mode"]])
        offset = ref["char_end"]
    parts.append(text[offset:])
    return "".join(parts)


def sync_cross_refs(
    conn: ScopedConnection,
    scope: Scope,
    *,
    origin_kind: str,
    origin_id: str,
    origin_revision: int,
    text: str,
) -> None:
    conn.execute(
        """DELETE FROM section_cross_refs WHERE project_id=? AND lot_id=?
           AND origin_kind=? AND origin_id=? AND origin_revision=?""",
        (scope.project_id, scope.lot_id, origin_kind, origin_id, origin_revision),
    )
    for index, ref in enumerate(parse_outline_refs(text)):
        conn.execute(
            """INSERT INTO section_cross_refs(project_id,lot_id,origin_kind,origin_id,
                   origin_revision,occurrence_index,target_section_id,mode,char_start,char_end)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                scope.project_id,
                scope.lot_id,
                origin_kind,
                origin_id,
                origin_revision,
                index,
                ref["target_section_id"],
                ref["mode"],
                ref["char_start"],
                ref["char_end"],
            ),
        )


def current_outline_cards(conn: ScopedConnection, scope: Scope) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT * FROM outline_cards WHERE project_id=? AND lot_id=? AND is_current=1
           ORDER BY (parent_section_id IS NOT NULL), COALESCE(parent_section_id,''), sort_order,
                    section_id""",
        (scope.project_id, scope.lot_id),
    ).fetchall()


def outline_tree(rows: list[sqlite3.Row]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    by_id = {row["section_id"]: dict(row) for row in rows}
    roots: list[dict[str, Any]] = []
    for row in rows:
        item = by_id[row["section_id"]]
        item["children"] = []
        item["level"] = 1 if not row["parent_section_id"] else 2
        if row["parent_section_id"] and row["parent_section_id"] in by_id:
            by_id[row["parent_section_id"]]["children"].append(item)
        elif not row["parent_section_id"]:
            roots.append(item)
    roots.sort(key=lambda item: (item["sort_order"], item["section_id"]))
    for item in by_id.values():
        item["children"].sort(key=lambda item: (item["sort_order"], item["section_id"]))
    for root_index, root in enumerate(roots, start=1):
        root["section_no"] = str(root_index)
        for child_index, child in enumerate(root["children"], start=1):
            child["section_no"] = f"{root_index}.{child_index}"
    # Orphans are never rendered as roots silently; callers surface findings.
    return roots, by_id


def section_numbers(rows: list[sqlite3.Row]) -> dict[str, str]:
    _, by_id = outline_tree(rows)
    return {
        section_id: str(item.get("section_no") or "")
        for section_id, item in by_id.items()
        if item.get("section_no")
    }


def ensure_no_cycle(parent_id: str | None, section_id: str, rows: list[sqlite3.Row]) -> None:
    if parent_id is None:
        return
    if parent_id == section_id:
        raise InvalidInputError("章节不能以自身为父节点", field="parent_section_id")
    by_id = {row["section_id"]: row for row in rows}
    seen = {section_id}
    cursor = parent_id
    while cursor:
        if cursor in seen:
            raise InvalidInputError("章节树存在循环", field="parent_section_id")
        seen.add(cursor)
        row = by_id.get(cursor)
        if row is None:
            break
        cursor = row["parent_section_id"]
