"""REQ-11 dual template packs, confirmed mappings and per-chapter Word slots."""
from __future__ import annotations

import hashlib
import io
import logging
import os
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from core.errors import InvalidInputError, NotFoundError
from core.models import ActorContext, Scope
from core.security.ooxml_document import sanitize_docx
from core.security.ooxml_zip import ZipBudgetExceeded, verify_members
from core.services.workbench.artifacts import build_docx
from core.services.workbench.repository import (
    WorkbenchRepository, iso, json_dump, json_load, new_id,
)
from core.services.workbench.verify import validate_ooxml_artifact
from core.storage.db import ProjectPaths
from core.storage.platform import windows_sqlite

_LOGGER = logging.getLogger(__name__)
_KIND = ("tender_statutory", "company_layout")
_STATUTORY_RE = None


def _is_statutory_title(title: str) -> bool:
    return any(token in title for token in (
        "封面", "投标函", "授权书", "声明函", "承诺函", "偏离表", "报价", "资格", "格式", "目录",
    ))


def detect_page_orientation(data: bytes) -> str:
    import lxml.etree as etree

    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    orientations: set[str] = set()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for name in ("word/document.xml", "word/header1.xml", "word/footer1.xml"):
                if name not in archive.namelist():
                    continue
                root = etree.fromstring(archive.read(name))
                for sect in root.iter(f"{w_ns}sectPr"):
                    pg = sect.find(f"{w_ns}pgSz")
                    if pg is None:
                        continue
                    orient = str(pg.get(f"{w_ns}orient") or "").lower()
                    width = int(pg.get(f"{w_ns}w") or 0)
                    height = int(pg.get(f"{w_ns}h") or 0)
                    if orient == "landscape" or (width > height and width > 0):
                        orientations.add("landscape")
                    elif width or height:
                        orientations.add("portrait")
    except Exception:
        return "portrait"
    if orientations == {"landscape"}:
        return "landscape"
    if orientations == {"portrait"}:
        return "portrait"
    if orientations:
        return "mixed"
    return "portrait"


def detect_slots(data: bytes) -> list[dict[str, Any]]:
    from docx import Document

    slots: list[dict[str, Any]] = []
    try:
        document = Document(io.BytesIO(data))
        paragraphs = list(document.paragraphs)
        for index, paragraph in enumerate(paragraphs):
            text = str(paragraph.text or "")
            if any(token in text for token in ("{{", "【待填", "投标人名称", "项目名称", "法定代表人", "日期")):
                slots.append({"slot_id": f"para:{index}", "kind": "paragraph",
                              "label": text.strip()[:80], "index": index})
        for t_index, table in enumerate(document.tables):
            for row_index, row in enumerate(table.rows):
                for col_index, cell in enumerate(row.cells):
                    text = str(cell.text or "").strip()
                    if text and any(token in text for token in ("{{", "【待填", "名称", "日期", "签字", "盖章")):
                        slots.append({"slot_id": f"table:{t_index}:{row_index}:{col_index}",
                                      "kind": "table_cell", "label": text[:80],
                                      "table": t_index, "row": row_index, "col": col_index})
    except Exception:
        return []
    return slots[:200]


def _write_private(path: Path, data: bytes) -> None:
    if windows_sqlite.is_windows():
        windows_sqlite.write_private_file_atomic(path, data, overwrite=True, label="模板文件")
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, temp_name = tempfile.mkstemp(prefix=".tpl-", dir=str(path.parent))
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _safe_source_path(file_path: Path | str) -> Path:
    raw = str(file_path)
    candidate = Path(raw)
    if any(part == ".." for part in candidate.parts):
        raise InvalidInputError("模板路径不允许包含路径穿越", code="INVALID_INPUT", field="file")
    if candidate.is_symlink():
        raise InvalidInputError("模板文件不允许符号链接", code="INVALID_INPUT", field="file")
    try:
        st = os.lstat(candidate)
    except OSError as exc:
        raise InvalidInputError("模板文件不存在", code="INVALID_INPUT", field="file") from exc
    import stat as stat_module
    if stat_module.S_ISLNK(st.st_mode) or not stat_module.S_ISREG(st.st_mode):
        raise InvalidInputError("模板文件路径不安全", code="INVALID_INPUT", field="file")
    if candidate.suffix.lower() == ".docm":
        raise InvalidInputError("拒绝含宏 .docm 模板", code="DOCX_SANITIZE_UNSUPPORTED", field="file")
    return candidate


class TemplatePackService:
    def __init__(self, core: Any, *, repo: WorkbenchRepository | None = None) -> None:
        self.core = core
        self.repo = repo or WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))

    def _emit_event(self, conn: Any, scope: Scope, actor: ActorContext, event_type: str,
                    module: str, target_ids: list[str], summary: dict[str, Any]) -> None:
        try:
            self.core.workbench.events.emit(
                conn, scope, actor, event_type=event_type, module=module,
                target_ids=target_ids, summary=summary)
        except Exception:
            _LOGGER.error("template_packs event emit failed", exc_info=True)
            raise

    def register_template(self, scope: Scope, actor: ActorContext, *, kind: str, name: str,
                          file_path: Path | str,
                          is_workspace_shared: bool = False) -> dict[str, Any]:
        if kind not in _KIND:
            raise InvalidInputError("模板类型不合法", field="kind")
        source = _safe_source_path(file_path)
        raw = source.read_bytes()
        if len(raw) < 4 or not raw.startswith(b"PK\x03\x04"):
            raise InvalidInputError("模板不是合法 DOCX（魔数不匹配）",
                                    code="DOCX_SANITIZE_UNSUPPORTED", field="file")
        # Stage 0: bounded ZIP + ratio 100 + sanitization (reject macro/active content).
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                verify_members(archive, archive.infolist(), max_bytes=128 * 1024 * 1024, max_ratio=100)
        except ZipBudgetExceeded as exc:
            raise InvalidInputError("模板 ZIP 解压预算/压缩比超限", code="PAYLOAD_TOO_LARGE",
                                    field="file") from exc
        except (zipfile.BadZipFile, OSError) as exc:
            raise InvalidInputError("模板 ZIP 结构无效", code="DOCX_SANITIZE_UNSUPPORTED",
                                    field="file") from exc
        sanitized, _counts = sanitize_docx(raw, mode="template", max_expanded_bytes=128 * 1024 * 1024)
        sha = hashlib.sha256(sanitized).hexdigest()
        template_id = new_id("TPL")
        paths = ProjectPaths.for_project(self.core.projects_root, scope.project_id)
        target = paths.root / "templates" / f"{template_id}.docx"
        created_files: list[Path] = []
        try:
            targets = [target]
            if kind == "company_layout" and is_workspace_shared:
                targets.append(Path(self.core.projects_root) / ".assets" / "templates" / f"{template_id}.docx")
            for dest in targets:
                existed = dest.exists()
                _write_private(dest, sanitized)
                if not existed:
                    created_files.append(dest)
            slots = detect_slots(sanitized)
            orientation = detect_page_orientation(sanitized)
            now = iso()
            row = {
                "org_id": str(getattr(scope, "org_id", "default") or "default"),
                "template_id": template_id, "kind": kind, "name": str(name or source.name)[:200],
                "file_path": str(target), "file_sha256": sha, "file_size": len(sanitized),
                "detected_slots": slots, "page_orientation": orientation,
                "is_workspace_shared": bool(is_workspace_shared),
                "created_by": actor.operator, "created_at": now,
            }
            with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
                conn.execute(
                    "INSERT INTO template_packs(org_id,project_id,lot_id,template_id,kind,name,file_path,"
                    "file_sha256,file_size,detected_slots_json,page_orientation,is_workspace_shared,"
                    "created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (row["org_id"], scope.project_id, scope.lot_id, template_id, kind, row["name"],
                     str(target), sha, len(sanitized), json_dump(slots), orientation,
                     1 if is_workspace_shared else 0, actor.operator, now))
                self._emit_event(conn, scope, actor, "template.updated", "template", [template_id],
                                 {"registered_count": 1})
            return row
        except BaseException:
            for leftover in reversed(created_files):
                try:
                    leftover.unlink(missing_ok=True)
                except OSError:
                    _LOGGER.warning("template_packs cleanup failed: %s", leftover.name)
            raise

    def register_uploaded_template(self, scope: Scope, actor: ActorContext, *, staged_path: Any,
                                   kind: str, name: str, is_workspace_shared: bool = False) -> dict[str, Any]:
        return self.register_template(scope, actor, kind=kind, name=name, file_path=staged_path,
                                      is_workspace_shared=is_workspace_shared)

    def register_template_local_path(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.register_template(scope, actor, **kwargs)

    def plan_mappings(self, scope: Scope, actor: ActorContext) -> dict[str, Any]:
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            templates = [dict(row) for row in conn.execute(
                "SELECT * FROM template_packs WHERE project_id=? AND lot_id=? ORDER BY created_at DESC",
                (scope.project_id, scope.lot_id)).fetchall()]
            by_kind: dict[str, dict[str, Any]] = {}
            for template in templates:
                by_kind.setdefault(str(template["kind"]), template)
            modules = [dict(row) for row in conn.execute(
                "SELECT m.module_id,m.ordinal,r.title FROM document_modules m "
                "JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id "
                "AND r.module_id=m.module_id AND r.revision=m.current_revision "
                "WHERE m.project_id=? AND m.lot_id=? AND m.outline_removed_at IS NULL "
                "ORDER BY m.ordinal,m.module_id", (scope.project_id, scope.lot_id)).fetchall()]
            existing = {str(row["module_id"]): dict(row) for row in conn.execute(
                "SELECT * FROM template_mappings WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id)).fetchall()}
            now = iso()
            for module in modules:
                mid = str(module["module_id"])
                title = str(module["title"] or "")
                current = existing.get(mid)
                if current is not None and int(current.get("human_locked") or 0) == 1:
                    continue
                template_kind = "tender_statutory" if _is_statutory_title(title) else "company_layout"
                template = by_kind.get(template_kind) or by_kind.get("company_layout") or by_kind.get("tender_statutory")
                if template is None:
                    continue
                template_id = str(template["template_id"])
                bindings = {
                    "module_id": mid, "title": title,
                    "slots": template.get("detected_slots") if isinstance(template.get("detected_slots"), list)
                    else json_load(template.get("detected_slots_json"), []),
                }
                if current is not None:
                    conn.execute(
                        "UPDATE template_mappings SET template_id=?,template_kind=?,slot_bindings_json=?,"
                        "status='draft',human_locked=0,updated_at=? WHERE project_id=? AND lot_id=? AND mapping_id=?",
                        (template_id, template_kind, json_dump(bindings), now,
                         scope.project_id, scope.lot_id, current["mapping_id"]))
                    mapping_id = str(current["mapping_id"])
                else:
                    mapping_id = new_id("MAP")
                    conn.execute(
                        "INSERT INTO template_mappings(org_id,project_id,lot_id,mapping_id,module_id,"
                        "template_id,template_kind,slot_bindings_json,status,human_locked,updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (str(getattr(scope, "org_id", "default") or "default"), scope.project_id,
                         scope.lot_id, mapping_id, mid, template_id, template_kind,
                         json_dump(bindings), "draft", 0, now))
            rows = [dict(row) for row in conn.execute(
                "SELECT * FROM template_mappings WHERE project_id=? AND lot_id=? ORDER BY mapping_id",
                (scope.project_id, scope.lot_id)).fetchall()]
            items = [{
                "mapping_id": row["mapping_id"], "module_id": row["module_id"],
                "template_id": row["template_id"], "template_kind": row["template_kind"],
                "slot_bindings": json_load(row["slot_bindings_json"], {}) or {},
                "status": row["status"], "human_locked": bool(row["human_locked"]),
                "confirmed_by": row["confirmed_by"], "confirmed_at": row["confirmed_at"],
                "updated_at": row["updated_at"],
            } for row in rows]
        return {"items": items, "mapping_count": len(items), "status": "draft"}

    def confirm_mappings(self, scope: Scope, actor: ActorContext, *,
                         mapping_ids: list[str] | None = None,
                         overrides: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        if actor.actor_type != "human":
            raise InvalidInputError("模板映射确认仅允许自然人", code="SCOPE_DENIED", field="actor")
        now = iso()
        override_map = {str(item.get("mapping_id")): item for item in (overrides or [])
                        if isinstance(item, dict) and item.get("mapping_id")}
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            rows = [dict(row) for row in conn.execute(
                "SELECT * FROM template_mappings WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id)).fetchall()]
            selected = [row for row in rows
                        if (not mapping_ids or str(row["mapping_id"]) in set(mapping_ids))]
            if not selected:
                raise NotFoundError("没有可确认的模板映射", field="mapping_ids")
            for row in selected:
                override = override_map.get(str(row["mapping_id"])) or {}
                kind = str(override.get("template_kind") or row["template_kind"])
                template_id = str(override.get("template_id") or row["template_id"])
                bindings = override.get("slot_bindings") if isinstance(override.get("slot_bindings"), dict) else None
                conn.execute(
                    "UPDATE template_mappings SET template_kind=?,template_id=?,slot_bindings_json=?,"
                    "status='confirmed',human_locked=1,confirmed_by=?,confirmed_at=?,updated_at=? "
                    "WHERE project_id=? AND lot_id=? AND mapping_id=?",
                    (kind, template_id,
                     json_dump(bindings) if bindings is not None else row["slot_bindings_json"],
                     actor.operator, now, now, scope.project_id, scope.lot_id, row["mapping_id"]))
            confirmed_ids = [str(row["mapping_id"]) for row in selected]
            self._emit_event(conn, scope, actor, "template.updated", "template",
                             [str(row["module_id"]) for row in selected],
                             {"confirmed_count": len(selected)})
            updated = [dict(row) for row in conn.execute(
                "SELECT * FROM template_mappings WHERE project_id=? AND lot_id=? ORDER BY mapping_id",
                (scope.project_id, scope.lot_id)).fetchall()]
        return {"items": [{
            "mapping_id": row["mapping_id"], "module_id": row["module_id"],
            "template_id": row["template_id"], "template_kind": row["template_kind"],
            "status": row["status"], "human_locked": bool(row["human_locked"]),
            "confirmed_by": row["confirmed_by"], "confirmed_at": row["confirmed_at"],
        } for row in updated], "confirmed_ids": confirmed_ids,
            "confirmed_count": len(confirmed_ids)}

    def _render_statutory(self, template_bytes: bytes, module: dict[str, Any],
                          bindings: dict[str, Any], blocks: list[dict[str, Any]]) -> bytes:
        from docx import Document

        document = Document(io.BytesIO(template_bytes))
        replacements = {
            "{{title}}": str(module.get("title") or ""),
            "{{module_id}}": str(module.get("module_id") or ""),
        }
        body_text = "\n".join(str(block.get("text") or "") for block in blocks)
        for paragraph in document.paragraphs:
            text = paragraph.text
            updated = text
            for old, new in replacements.items():
                updated = updated.replace(old, new)
            if updated != text:
                for run in paragraph.runs:
                    run.text = ""
                if paragraph.runs:
                    paragraph.runs[0].text = updated
                else:
                    paragraph.add_run(updated)
        for table in document.tables:
            for row in table.rows:
                for cell in row.cells:
                    for paragraph in cell.paragraphs:
                        for run in paragraph.runs:
                            for old, new in replacements.items():
                                if old in run.text:
                                    run.text = run.text.replace(old, new)
        # Preserve template structure; only fill explicit placeholder slots.
        del body_text
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()

    def export_chapter_docx(self, scope: Scope, actor: ActorContext, *, module_id: str,
                            force_locked: bool = False) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_paths, conn, _repo):
            mapping = conn.execute(
                "SELECT * FROM template_mappings WHERE project_id=? AND lot_id=? AND module_id=?",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            if mapping is None or str(mapping["status"]) != "confirmed":
                raise InvalidInputError("章节模板映射尚未人工确认", code="TEMPLATE_MAPPING_UNCONFIRMED",
                                        field="module_id",
                                        details={"module_id": module_id})
            template = conn.execute(
                "SELECT * FROM template_packs WHERE project_id=? AND lot_id=? AND template_id=?",
                (scope.project_id, scope.lot_id, mapping["template_id"])).fetchone()
            if template is None:
                raise NotFoundError("模板不存在", field="template_id")
            slot = conn.execute(
                "SELECT * FROM chapter_docx_slots WHERE project_id=? AND lot_id=? AND module_id=?",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            if slot is not None and int(slot["human_locked"] or 0) == 1 and (
                    not force_locked or actor.actor_type != "human"):
                raise InvalidInputError("章节已被人工手改锁定，非强制导出被阻断",
                                        code="HUMAN_LOCKED_CONFLICT", field="module_id",
                                        details={"module_id": module_id})
            module_row = conn.execute(
                "SELECT r.title,r.outline_meta_json FROM document_modules m "
                "JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id "
                "AND r.module_id=m.module_id AND r.revision=m.current_revision "
                "WHERE m.project_id=? AND m.lot_id=? AND m.module_id=?",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            if module_row is None:
                raise NotFoundError("章节不存在", field="module_id")
            editor = conn.execute(
                "SELECT blocks_json,inline_placeholders_json FROM editor_documents "
                "WHERE project_id=? AND lot_id=? AND target_kind='module' AND target_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            blocks = json_load(editor["blocks_json"], []) if editor is not None else []
            inline = json_load(editor["inline_placeholders_json"], []) if editor is not None and "inline_placeholders_json" in list(editor.keys()) else []
            bindings = json_load(mapping["slot_bindings_json"], {}) or {}
            template_kind = str(mapping["template_kind"])
            template_bytes = Path(str(template["file_path"])).read_bytes()
            title = str(module_row["title"] or module_id)
            if template_kind == "tender_statutory":
                rendered = self._render_statutory(template_bytes, {"title": title, "module_id": module_id},
                                                   bindings, blocks)
            else:
                rendered = build_docx(title, blocks, kind="module", inline_placeholders=inline)
            next_version = int(slot["slot_version"]) + 1 if slot is not None else 1
            paths = ProjectPaths.for_project(self.core.projects_root, scope.project_id)
            target = paths.root / "chapters" / f"{module_id}_v{next_version}.docx"
            _write_private(target, rendered)
            ok, errors, engine = validate_ooxml_artifact(target)
            if not ok:
                raise InvalidInputError("分章 Word 未通过 OOXML 校验", code="OFFICE_SCHEMA_ERROR",
                                        field="file", details={"errors": errors[:10]})
            sha = hashlib.sha256(rendered).hexdigest()
            orientation = detect_page_orientation(rendered)
            now = iso()
            try:
                with self.repo.transaction(scope, actor) as (_p2, tconn, _r2):
                    tconn.execute(
                        "INSERT INTO chapter_docx_slots(org_id,project_id,lot_id,module_id,slot_version,"
                        "file_path,file_sha256,page_orientation,source_kind,human_locked,locked_by,locked_at,"
                        "validated_ok,validator_engine,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(project_id,lot_id,module_id) DO UPDATE SET slot_version=excluded.slot_version,"
                        "file_path=excluded.file_path,file_sha256=excluded.file_sha256,"
                        "page_orientation=excluded.page_orientation,source_kind=excluded.source_kind,"
                        "human_locked=CASE WHEN excluded.source_kind='human_uploaded' THEN 1 ELSE chapter_docx_slots.human_locked END,"
                        "validated_ok=1,validator_engine=excluded.validator_engine,updated_at=excluded.updated_at",
                        (str(getattr(scope, "org_id", "default") or "default"), scope.project_id,
                         scope.lot_id, module_id, next_version, str(target), sha, orientation,
                         "generated", 0, None, None, 1, engine, now))
                    self._emit_event(tconn, scope, actor, "draft.updated", "draft", [module_id],
                                     {"slot_version": next_version, "generated_count": 1})
            except Exception:
                raise
            return {
                "module_id": module_id, "template_id": str(mapping["template_id"]),
                "template_kind": template_kind, "slot_version": next_version,
                "file_path": str(target), "file_sha256": sha, "page_orientation": orientation,
                "source_kind": "generated", "human_locked": bool(slot["human_locked"]) if slot is not None else False,
                "validated_ok": True, "validator_engine": engine,
            }

    def replace_chapter_docx(self, scope: Scope, actor: ActorContext, *, module_id: str,
                             file_path: Path | str) -> dict[str, Any]:
        source = _safe_source_path(file_path)
        raw = source.read_bytes()
        if not raw.startswith(b"PK\x03\x04"):
            raise InvalidInputError("上传文件不是有效 DOCX",
                                    code="DOCX_SANITIZE_UNSUPPORTED", field="file")
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                verify_members(archive, archive.infolist(), max_bytes=256 * 1024 * 1024, max_ratio=100)
        except ZipBudgetExceeded as exc:
            raise InvalidInputError("手改稿 ZIP 解压预算/压缩比超限", code="PAYLOAD_TOO_LARGE",
                                    field="file") from exc
        except (zipfile.BadZipFile, OSError) as exc:
            raise InvalidInputError("手改稿 ZIP 结构无效", code="DOCX_SANITIZE_UNSUPPORTED",
                                    field="file") from exc
        sanitized, _counts = sanitize_docx(raw, mode="chapter_import", max_expanded_bytes=256 * 1024 * 1024)
        orientation = detect_page_orientation(sanitized)
        paths = ProjectPaths.for_project(self.core.projects_root, scope.project_id)
        now = iso()
        with self.repo.open(scope, actor) as (_paths, conn, _repo):
            slot = conn.execute(
                "SELECT * FROM chapter_docx_slots WHERE project_id=? AND lot_id=? AND module_id=?",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            module = conn.execute(
                "SELECT 1 FROM document_modules WHERE project_id=? AND lot_id=? AND module_id=?",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            if module is None:
                raise NotFoundError("章节不存在", field="module_id")
            next_version = int(slot["slot_version"]) + 1 if slot is not None else 1
        target = paths.root / "chapters" / f"{module_id}_v{next_version}.docx"
        _write_private(target, sanitized)
        ok, errors, engine = validate_ooxml_artifact(target)
        validated_ok = 1 if ok else 0
        sha = hashlib.sha256(sanitized).hexdigest()
        with self.repo.transaction(scope, actor) as (_p2, tconn, _r2):
            tconn.execute(
                "INSERT INTO chapter_docx_slots(org_id,project_id,lot_id,module_id,slot_version,"
                "file_path,file_sha256,page_orientation,source_kind,human_locked,locked_by,locked_at,"
                "validated_ok,validator_engine,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(project_id,lot_id,module_id) DO UPDATE SET slot_version=excluded.slot_version,"
                "file_path=excluded.file_path,file_sha256=excluded.file_sha256,"
                "page_orientation=excluded.page_orientation,source_kind='human_uploaded',human_locked=1,"
                "locked_by=excluded.locked_by,locked_at=excluded.locked_at,validated_ok=excluded.validated_ok,"
                "validator_engine=excluded.validator_engine,updated_at=excluded.updated_at",
                (str(getattr(scope, "org_id", "default") or "default"), scope.project_id, scope.lot_id,
                 module_id, next_version, str(target), sha, orientation, "human_uploaded", 1,
                 actor.operator, now, validated_ok, engine, now))
            self._emit_event(tconn, scope, actor, "draft.updated", "draft", [module_id],
                             {"slot_version": next_version, "human_uploaded": 1})
            self._emit_event(tconn, scope, actor, "human_lock.changed", "draft", [module_id],
                             {"human_locked": 1})
        return {
            "module_id": module_id, "slot_version": next_version, "file_path": str(target),
            "file_sha256": sha, "page_orientation": orientation,
            "source_kind": "human_uploaded", "human_locked": True,
            "validated_ok": ok, "validator_engine": engine,
            "validation_errors": errors[:10] if not ok else [],
        }
