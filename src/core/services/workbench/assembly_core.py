"""Modules and immutable progressive assembly versions (R-08)."""
from __future__ import annotations
import hashlib
import os
from datetime import datetime
from collections.abc import Sequence
from typing import Any
from core.errors import InvalidStateError, NotFoundError, ScopeDeniedError
from core.models import ActorContext, Scope
from core.contracts.workbench import SourceRef
from core.services.core import CoreService
from core.services.workbench.artifacts import (
    V11Artifacts, block_projection, build_docx, technical_response_table_blocks,
)
from core.services.workbench.repository import (
    StaleRevisionError, WorkbenchRepository, iso, json_dump, json_load, new_id,
)
def _normalize_source_refs(raw: Any) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for item in raw if isinstance(raw, list) else []:
        candidate = item.get("source_ref") if isinstance(item, dict) and isinstance(item.get("source_ref"), dict) else item
        if not isinstance(candidate, dict):
            continue
        try:
            ref = SourceRef.model_validate({key: candidate.get(key) for key in
                                            ("source_doc_id", "version", "sha256")})
        except Exception:
            continue
        key = (ref.source_doc_id, ref.version, ref.sha256)
        if key not in seen:
            seen.add(key)
            refs.append(ref.model_dump(mode="json"))
    return refs


class AssemblyCore:
    def __init__(self, core: CoreService) -> None:
        self.core = core
        self.repo = WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))
        self.artifacts = V11Artifacts(core)
    def list_modules(self, scope: Scope, actor: ActorContext) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            rows = conn.execute(
                """SELECT m.*,r.title,r.source_refs_json,r.outline_meta_json FROM document_modules m
                   JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id
                     AND r.module_id=m.module_id AND r.revision=m.current_revision
                   WHERE m.project_id=? AND m.lot_id=? AND m.outline_removed_at IS NULL
                   ORDER BY m.ordinal,m.module_id""",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            items = [{
                "module_id": row["module_id"], "revision": int(row["current_revision"]),
                "kind": row["kind"], "title": row["title"],
                "parent_module_id": row["parent_module_id"], "ordinal": int(row["ordinal"]),
                "state": row["state"], "source_refs": _normalize_source_refs(json_load(row["source_refs_json"], [])),
                "outline_meta": json_load(row["outline_meta_json"], None) if row["outline_meta_json"] else None,
                "href": f"/projects/{scope.project_id}/lots/{scope.lot_id}/editor/{row['module_id']}",
            } for row in rows]
            state = self.repo.state(conn, scope)
            return {"revision": int(state["document_revision"]),
                    "outline_revision": int(state["outline_revision"]), "items": items}
    def _seed_modules(self, conn, scope: Scope, actor: ActorContext) -> None:
        if conn.execute("SELECT 1 FROM document_modules WHERE project_id=? AND lot_id=? LIMIT 1",
                        (scope.project_id, scope.lot_id)).fetchone():
            return
        defaults = [
            ("项目理解与总体方案", "Project overview", "ready"),
            ("技术响应与服务保障", "Technical response and service", "ready"),
            ("技术偏离表", "Deviation response", "editing"),
        ]
        for ordinal, (title, text, state) in enumerate(defaults):
            module_id = new_id("MOD")
            conn.execute(
                "INSERT INTO document_modules(project_id,lot_id,module_id,kind,ordinal,current_revision,state,operator,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (scope.project_id, scope.lot_id, module_id, "chapter", ordinal, 1, state, actor.operator, iso()),
            )
            blocks = block_projection(title, text)
            if title == "技术响应与服务保障":
                blocks = blocks + technical_response_table_blocks()
            conn.execute(
                """INSERT INTO document_module_revisions(project_id,lot_id,module_id,revision,title,state,
                       source_refs_json,blocks_index_json,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, module_id, 1, title, state, "[]",
                 json_dump(blocks), actor.operator, iso()),
            )
    @staticmethod
    def _assembly(conn, scope: Scope, row) -> dict[str, Any]:
        members = [
            {"module_id": item["module_id"], "revision": int(item["module_revision"]),
             "editor_document_revision": (int(item["editor_document_revision"])
                                          if item["editor_document_revision"] is not None else None)}
            for item in conn.execute(
                "SELECT * FROM assembly_version_members WHERE project_id=? AND lot_id=? AND assembly_id=? AND revision=? ORDER BY ordinal",
                (scope.project_id, scope.lot_id, row["assembly_id"], row["revision"]),
            )
        ]
        summary = json_load(row["summary_json"], {})
        summary.setdefault("report_id", row["report_id"])
        for key in ("missing_count", "new_conflict_count", "residual_conflict_count", "star_checked",
                    "star_total", "triangle_checked", "triangle_total", "unchecked_count"):
            summary.setdefault(key, 0)
        edit = conn.execute(
            """SELECT artifact_id,document_revision FROM assembly_edit_revisions
               WHERE project_id=? AND lot_id=? AND assembly_id=? AND base_assembly_revision=?
               ORDER BY document_revision DESC LIMIT 1""",
            (scope.project_id, scope.lot_id, row["assembly_id"], row["revision"]),
        ).fetchone()
        latest_artifact_id = edit["artifact_id"] if edit is not None else row["artifact_id"]
        latest_document_revision = (
            int(edit["document_revision"]) if edit is not None else int(row["document_revision"])
        )
        preview_row = conn.execute(
            """SELECT preview_id,page_count FROM document_previews
               WHERE project_id=? AND lot_id=? AND artifact_id=?
               ORDER BY created_at DESC LIMIT 1""",
            (scope.project_id, scope.lot_id, latest_artifact_id),
        ).fetchone()
        if preview_row is None and edit is None and row["preview_id"]:
            preview_row = conn.execute(
                "SELECT preview_id,page_count FROM document_previews WHERE project_id=? AND lot_id=? AND preview_id=?",
                (scope.project_id, scope.lot_id, row["preview_id"]),
            ).fetchone()
        preview = None
        if preview_row is not None:
            preview = {
                "preview_id": preview_row["preview_id"],
                "source_ref": None,
                "artifact_id": latest_artifact_id,
                "content_url": f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/workbench/previews/{preview_row['preview_id']}/content",
                "page_count": int(preview_row["page_count"]),
            }
        current_requirements = {
            str(item["req_id"]): int(item["revision"])
            for item in conn.execute(
                "SELECT req_id,revision FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1",
                (scope.project_id, scope.lot_id),
            )
        }
        identified = set(current_requirements)
        embedded: set[str] = set()
        editor_row = conn.execute(
            "SELECT blocks_json,composition_json FROM editor_documents WHERE project_id=? AND lot_id=? "
            "AND target_kind='assembly' AND target_id=? AND revision=? ORDER BY revision DESC LIMIT 1",
            (scope.project_id, scope.lot_id, row["assembly_id"], latest_document_revision),
        ).fetchone()
        if editor_row is not None:
            blocks = json_load(editor_row["blocks_json"], []) or []
            block_text = {str(item.get("block_id")): str(item.get("text") or "") for item in blocks
                          if isinstance(item, dict)}
            composition = json_load(editor_row["composition_json"], {}) or {}
            for link in composition.get("body_links", []) or []:
                if not isinstance(link, dict):
                    continue
                requirement = link.get("requirement") or {}
                req_id = str(requirement.get("req_id") or "")
                revision = requirement.get("revision")
                block_id = str(link.get("block_id") or "")
                text = block_text.get(block_id)
                if req_id not in identified or not text or text == "【待补充】":
                    continue
                if revision is not None and int(revision) != current_requirements.get(req_id):
                    continue
                expected_hash = link.get("text_sha256")
                if expected_hash and hashlib.sha256(text.encode("utf-8")).hexdigest() != str(expected_hash):
                    continue
                embedded.add(req_id)
        obtained: set[str] = set()
        verified: set[str] = set()
        for file_row in conn.execute(
            "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND state NOT IN ('returned','superseded') "
            "AND revision=(SELECT MAX(r.revision) FROM vendor_files_v11 r WHERE r.project_id=vendor_files_v11.project_id "
            "AND r.lot_id=vendor_files_v11.lot_id AND r.file_id=vendor_files_v11.file_id)",
            (scope.project_id, scope.lot_id),
        ):
            payload = json_load(file_row["verification_json"], {}) or {}
            verification = payload.get("verification") or {}
            refs = verification.get("coverage_refs") or []
            if refs:
                for ref in refs:
                    if not isinstance(ref, dict) or ref.get("coverage") != "full":
                        continue
                    requirement = ref.get("requirement") or {}
                    req_id = str(requirement.get("req_id") or "")
                    revision = requirement.get("revision")
                    if req_id not in identified or (revision is not None and int(revision) != current_requirements.get(req_id)):
                        continue
                    obtained.add(req_id)
                    result = verification.get("result") or {}
                    if file_row["state"] == "qualified" and verification.get("mode") == "llm" \
                            and result.get("verdict") == "qualified":
                        verified.add(req_id)
            elif file_row["state"] == "qualified":
                for req_id in json_load(file_row["requirement_ids_json"], []) or []:
                    if str(req_id) in identified:
                        obtained.add(str(req_id))
        state_row = conn.execute("SELECT * FROM lot_workbench_state WHERE project_id=? AND lot_id=?",
                                 (scope.project_id, scope.lot_id)).fetchone()
        summary["coverage"] = {
            "baseline_revision": int(row["baseline_revision"]),
            "assembly_revision": int(row["revision"]),
            "document_revision": latest_document_revision,
            "intake_revision": int(state_row["intake_revision"]) if state_row is not None else 0,
            "total_requirements": len(identified),
            "identified_count": len(identified),
            "embedded_count": len(embedded),
            "obtained_count": len(obtained),
            "verified_count": len(verified),
        }
        return {
            "ref": {"assembly_id": row["assembly_id"], "version_no": int(row["version_no"]),
                    "revision": int(row["revision"])},
            "parent": {"assembly_id": row["parent_assembly_id"], "version_no": int(row["version_no"]) - 1,
                       "revision": int(row["parent_revision"])} if row["parent_assembly_id"] else None,
            "previous_revision": int(row["previous_revision"]) if row["previous_revision"] else None,
            "baseline_revision": int(row["baseline_revision"]),
            "modules": members, "placeholders": json_load(row["placeholders_json"], []),
            "document_revision": latest_document_revision,
            "artifact": {"artifact_id": latest_artifact_id, "name": f"V{row['version_no']}.docx",
                         "media_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                         "download_url": f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/artifacts/{latest_artifact_id}"},
            "preview": preview, "review": summary,
            "operator": row["operator"], "created_at": datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")),
        }
    def list_assemblies(self, scope: Scope, actor: ActorContext, *, limit: int = 50,
                        cursor: str | None = None) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            rows = conn.execute(
                "SELECT * FROM assembly_versions WHERE project_id=? AND lot_id=? ORDER BY version_no DESC,revision DESC",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            seen: set[int] = set()
            latest = []
            for row in rows:
                if int(row["version_no"]) in seen:
                    continue
                seen.add(int(row["version_no"]))
                latest.append(self._assembly(conn, scope, row))
            state = self.repo.state(conn, scope)
            current = None
            if state["current_assembly_id"]:
                current = {"assembly_id": state["current_assembly_id"],
                           "version_no": latest[0]["ref"]["version_no"] if latest else 0,
                           "revision": int(state["current_assembly_revision"]) or 1}
            from core.services.workbench.pagination import paginate
            page, next_cursor = paginate(latest, cursor, limit,
                                        lambda item: f"{item['ref']['assembly_id']}:{item['ref']['revision']}")
            return {"current": current, "items": page, "next_cursor": next_cursor}
    def get_assembly(self, scope: Scope, actor: ActorContext, assembly_id: str,
                     revision: int | None = None) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            if revision is None:
                row = conn.execute(
                    "SELECT * FROM assembly_versions WHERE project_id=? AND lot_id=? AND assembly_id=? "
                    "ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, assembly_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM assembly_versions WHERE project_id=? AND lot_id=? AND assembly_id=? AND revision=?",
                    (scope.project_id, scope.lot_id, assembly_id, revision),
                ).fetchone()
            if row is None:
                raise NotFoundError("合稿版本不存在", field="assembly_id")
            return self._assembly(conn, scope, row)
    def create_assembly(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        request = body.model_dump(mode="json")
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "assembly.create", body.operation_key, request)
            if previous:
                return previous
            state = self.repo.state(conn, scope)
            if body.expected_baseline_revision != int(state["baseline_revision"]):
                raise StaleRevisionError("招标基线已更新，请刷新后重试",
                                         details={"current_revision": int(state["baseline_revision"])})
            self._seed_modules(conn, scope, actor)
            base_row = conn.execute(
                "SELECT * FROM assembly_versions WHERE project_id=? AND lot_id=? AND assembly_id=? AND revision=?",
                (scope.project_id, scope.lot_id, body.base.assembly_id, body.base.revision),
            ).fetchone()
            if base_row is None and body.mode == "replace":
                raise NotFoundError("要替换的合稿版本不存在", field="base")
            selected: list[Any] = []
            for ref in body.selected:
                row = conn.execute(
                    "SELECT * FROM document_modules WHERE project_id=? AND lot_id=? AND module_id=?",
                    (scope.project_id, scope.lot_id, ref.module_id),
                ).fetchone()
                if row is None or int(row["current_revision"]) != ref.revision:
                    raise StaleRevisionError("所选章节已被修改，请刷新后重试", field="selected")
                selected.append(row)
            if not selected:
                # A saved module revision is mergeable even if its state is
                # still "editing"; the placeholder fallback is only for
                # untouched seed modules that have no artifact yet.
                selected = conn.execute(
                    """SELECT m.* FROM document_modules m
                       JOIN document_module_revisions r
                         ON r.project_id=m.project_id AND r.lot_id=m.lot_id
                        AND r.module_id=m.module_id AND r.revision=m.current_revision
                       WHERE m.project_id=? AND m.lot_id=?
                         AND (m.state='ready' OR r.artifact_id IS NOT NULL)
                       ORDER BY m.ordinal""",
                    (scope.project_id, scope.lot_id),
                ).fetchall()
            if not selected:
                selected = conn.execute(
                    "SELECT * FROM document_modules WHERE project_id=? AND lot_id=? ORDER BY ordinal",
                    (scope.project_id, scope.lot_id),
                ).fetchall()
            version_no = 0 if base_row is None else int(base_row["version_no"]) + 1
            assembly_id = base_row["assembly_id"] if body.mode == "replace" and base_row is not None else new_id("ASM")
            next_doc_revision = int(conn.execute(
                "SELECT COALESCE(MAX(revision),0)+1 FROM editor_documents "
                "WHERE project_id=? AND lot_id=? AND target_kind='assembly' AND target_id=?",
                (scope.project_id, scope.lot_id, assembly_id),
            ).fetchone()[0])
            blocks: list[dict[str, Any]] = []
            placeholders = []
            members = []
            assembled_block_ids: set[str] = set()
            assembly_body_links: list[dict[str, Any]] = []
            assembly_bindings: list[dict[str, Any]] = []
            image_artifact_ids: list[str] = []

            def collect_editor_references(module_id: str, editor: Any) -> None:
                composition = json_load(editor["composition_json"], {}) or {}
                links = [*(json_load(editor["body_links_json"], []) or []),
                         *(composition.get("body_links") or [])]
                for link in links:
                    if isinstance(link, dict):
                        item = dict(link)
                        if item.get("block_id"):
                            item["block_id"] = f"{module_id}__{item['block_id']}"[:64]
                        assembly_body_links.append(item)
                for binding in composition.get("bindings", []) or []:
                    if not isinstance(binding, dict):
                        continue
                    item = dict(binding)
                    if item.get("after_block_id"):
                        item["after_block_id"] = f"{module_id}__{item['after_block_id']}"[:64]
                    assembly_bindings.append(item)
                    for page in item.get("pages", []) or []:
                        artifact_id = page.get("png_artifact_id") if isinstance(page, dict) else None
                        if artifact_id:
                            image_artifact_ids.append(str(artifact_id))

            from core.security.desensitize import (
                sanitize_bench_export_text,
                DesensitizationScanner, verify_office_artifact_clean,
            )
            from core.services.workbench.slice3 import _read_draft_denylist
            assembly_terms, assembly_unsafe = _read_draft_denylist()
            if assembly_unsafe:
                raise ScopeDeniedError("合稿入口脱敏词表安全校验失败",
                                       code="DESENSITIZE_DENYLIST_UNSAFE")
            assembly_env_active = bool(
                (os.environ.get("GAW_DRAFT_DESENSITIZE_DENYLIST") or "").strip())

            def assembly_clean(text: str) -> str:
                if not assembly_terms and not assembly_env_active:
                    return text
                return sanitize_bench_export_text(
                    text, terms=assembly_terms or None,
                    force=bool(assembly_terms))

            def project_module_blocks(module_id: str, chapter_title: str,
                                      chapter_level: int,
                                      raw_blocks: Sequence[dict[str, Any]],
                                      *, block_prefix: str | None = None,
                                      inline_marks_only: bool = False) -> list[dict[str, Any]]:
                """Shared selected/inherit projection: title + child level policy."""
                safe_title = assembly_clean(str(chapter_title or "章节").strip() or "章节")
                source = [dict(item) for item in raw_blocks if isinstance(item, dict)]
                first_is_title = False
                if source:
                    first_block = source[0]
                    if str(first_block.get("kind") or "") == "heading":
                        first_id = str(first_block.get("block_id") or "")
                        first_level = int(first_block.get("level") or 1)
                        first_is_title = (
                            first_id in {"BLK-TITLE", "BLK-HEADING"}
                            or (first_level <= chapter_level
                                and assembly_clean(str(first_block.get("text") or "").strip())
                                == safe_title))
                if not first_is_title:
                    source.insert(0, {
                        "block_id": "BLK-HEADING", "kind": "heading",
                        "text": safe_title, "level": chapter_level,
                        "inline_marks": [], "paragraph_style": "plain",
                    })
                projected_blocks: list[dict[str, Any]] = []
                for block_index, block in enumerate(source):
                    projected = dict(block)
                    prefix_value = block_prefix or module_id
                    raw_id = str(projected.get("block_id") or "BLK")
                    new_block_id = f"{prefix_value}__{raw_id}"[:64]
                    if new_block_id in assembled_block_ids:
                        raise InvalidStateError(
                            "合稿块 ID 冲突，请重新选择章节版本",
                            code="ASSEMBLY_BLOCK_ID_CONFLICT")
                    assembled_block_ids.add(new_block_id)
                    projected["block_id"] = new_block_id
                    if projected.get("table_id"):
                        projected["table_id"] = f"{prefix_value}__{projected['table_id']}"[:64]
                    if isinstance(projected.get("text"), str):
                        projected["text"] = assembly_clean(projected["text"])
                    if str(projected.get("kind") or "") == "heading":
                        projected["text"] = assembly_clean(str(projected.get("text") or ""))
                        if block_index == 0:
                            projected["level"] = chapter_level
                        else:
                            projected["level"] = max(
                                chapter_level + 1,
                                min(6, int(projected.get("level") or 3)))
                    projected_blocks.append(projected)
                return projected_blocks

            selected_ids = {str(item["module_id"]) for item in selected}
            selected_by_id = {str(item["module_id"]): item for item in selected}
            level_by_id: dict[str, int] = {}

            def _assembled_level(mid: str, seen: set[str] | None = None) -> int:
                if mid in level_by_id:
                    return level_by_id[mid]
                guard = set(seen or ())
                if mid in guard:
                    return 2
                guard.add(mid)
                item = selected_by_id.get(mid)
                if item is None:
                    parent = ""
                else:
                    try:
                        parent = str(item["parent_module_id"] or "")
                    except (KeyError, IndexError, TypeError):
                        parent = ""
                if not parent or parent not in selected_ids:
                    level_by_id[mid] = 2
                    return 2
                level_by_id[mid] = min(4, _assembled_level(parent, guard) + 1)
                return level_by_id[mid]

            for ordinal, module in enumerate(selected):
                revision_row = conn.execute(
                    "SELECT * FROM document_module_revisions WHERE project_id=? AND lot_id=? AND module_id=? AND revision=?",
                    (scope.project_id, scope.lot_id, module["module_id"], module["current_revision"]),
                ).fetchone()
                if revision_row is None:
                    continue
                member_editor_revision = (int(revision_row["editor_document_revision"])
                                          if revision_row["editor_document_revision"] is not None else None)
                if member_editor_revision is not None:
                    module_editor = conn.execute(
                        "SELECT * FROM editor_documents WHERE project_id=? AND lot_id=? "
                        "AND target_kind='module' AND target_id=? AND revision=? LIMIT 1",
                        (scope.project_id, scope.lot_id, module["module_id"], member_editor_revision),
                    ).fetchone()
                else:
                    module_editor = conn.execute(
                        "SELECT * FROM editor_documents WHERE project_id=? AND lot_id=? "
                        "AND target_kind='module' AND target_id=? ORDER BY revision DESC LIMIT 1",
                        (scope.project_id, scope.lot_id, module["module_id"]),
                    ).fetchone()
                members.append((module["module_id"], int(module["current_revision"]),
                                "selected", ordinal,
                                int(module_editor["revision"]) if module_editor is not None else None))
                mergeable = module["state"] == "ready" or (
                    module["state"] == "editing" and revision_row["artifact_id"] is not None
                )
                if mergeable:
                    # Block ids are document-local.  Re-key module blocks with
                    # their owning module so two modules that both start with
                    # BLK-TITLE/BLK-0001 remain independently addressable in
                    # the assembled EditorDocument.
                    source_blocks = list(json_load(
                        (module_editor["blocks_json"] if module_editor is not None
                         else revision_row["blocks_index_json"]), []))
                    chapter_level = _assembled_level(str(module["module_id"]))
                    chapter_title = str(revision_row["title"] or "章节").strip() or "章节"
                    blocks.extend(project_module_blocks(
                        str(module["module_id"]), chapter_title, chapter_level,
                        source_blocks, block_prefix=str(module["module_id"])))
                    if module_editor is not None:
                        collect_editor_references(str(module["module_id"]), module_editor)
                else:
                    placeholders.append({
                        "module_id": module["module_id"],
                        "title": assembly_clean(str(revision_row["title"] or "章节")),
                        "reason": "该章节尚未完成",
                        "href": f"/projects/{scope.project_id}/lots/{scope.lot_id}/editor/{module['module_id']}",
                    })
            for inherit_ref in getattr(body, "inherit", []) or []:
                source_member = conn.execute(
                    "SELECT * FROM assembly_version_members WHERE project_id=? AND lot_id=? "
                    "AND assembly_id=? AND revision=? AND module_id=?",
                    (scope.project_id, scope.lot_id, body.base.assembly_id,
                     body.base.revision, inherit_ref.module_id),
                ).fetchone()
                if source_member is None or source_member["editor_document_revision"] is None:
                    raise StaleRevisionError("继承章节缺少冻结 editor_document_revision，请刷新后重新选择",
                                             field="inherit")
                inherited_editor = conn.execute(
                    "SELECT * FROM editor_documents WHERE project_id=? AND lot_id=? "
                    "AND target_kind='module' AND target_id=? AND revision=?",
                    (scope.project_id, scope.lot_id, inherit_ref.module_id,
                     int(source_member["editor_document_revision"])),
                ).fetchone()
                if inherited_editor is None:
                    raise StaleRevisionError("继承章节的冻结编辑版本不存在，请刷新后重新选择",
                                             field="inherit")
                inherited_revision = conn.execute(
                    "SELECT title FROM document_module_revisions "
                    "WHERE project_id=? AND lot_id=? AND module_id=? AND revision=?",
                    (scope.project_id, scope.lot_id, inherit_ref.module_id,
                     int(source_member["module_revision"])),
                ).fetchone()
                inherited_title = (str(inherited_revision["title"] or "章节").strip()
                                   if inherited_revision is not None else "章节")
                inherited_level = _assembled_level(str(inherit_ref.module_id))
                inherit_parent = conn.execute(
                    "SELECT parent_module_id FROM document_modules "
                    "WHERE project_id=? AND lot_id=? AND module_id=?",
                    (scope.project_id, scope.lot_id, inherit_ref.module_id),
                ).fetchone()
                if inherit_parent is not None and inherit_parent["parent_module_id"]:
                    inherited_level = min(
                        4, _assembled_level(str(inherit_parent["parent_module_id"])) + 1)
                blocks.extend(project_module_blocks(
                    str(inherit_ref.module_id), inherited_title, inherited_level,
                    json_load(inherited_editor["blocks_json"], []) or [],
                    block_prefix=str(inherit_ref.module_id)))
                collect_editor_references(str(inherit_ref.module_id), inherited_editor)
                members.append((inherit_ref.module_id, int(inherit_ref.revision), "inherited",
                                len(members), int(source_member["editor_document_revision"])))
            unique_links = {}
            for item in assembly_body_links:
                requirement = item.get("requirement") if isinstance(item, dict) else {}
                key = (str((requirement or {}).get("req_id") or ""), str(item.get("block_id") or ""))
                unique_links[key] = item
            assembly_body_links = list(unique_links.values())
            unique_bindings = {}
            for item in assembly_bindings:
                key = str(item.get("binding_id") or item.get("file_id") or json_dump(item))
                unique_bindings[key] = item
            assembly_bindings = list(unique_bindings.values())
            data = build_docx(
                f"投标文件 V{version_no}", blocks, placeholders=placeholders, kind="assembly",
                image_loader=lambda artifact_id: self.core.artifacts.read_artifact(
                    scope, artifact_id, actor),
                attachment_bindings=assembly_bindings,
            )
            if assembly_terms or assembly_env_active:
                verify_office_artifact_clean(
                    data, suffix=".docx",
                    scanner=DesensitizationScanner(denylist=list(assembly_terms)),
                    label=f"V{version_no}.docx")
            artifact = self.artifacts.persist(scope, actor, paths, conn, data, name=f"V{version_no}.docx",
                                              source_revision=next_doc_revision)
            preview = self.artifacts.create_preview(
                scope, actor, paths, conn, source_artifact_id=artifact["artifact_id"],
                docx=data, name=f"V{version_no}.docx", source_revision=next_doc_revision,
            )
            report_id = new_id("REP")
            revision = int(base_row["revision"]) + 1 if base_row is not None and body.mode == "replace" else 1
            summary = {
                "report_id": report_id, "missing_count": len(placeholders),
                "new_conflict_count": 0, "residual_conflict_count": 0,
                "star_checked": 0, "star_total": 0, "triangle_checked": 0, "triangle_total": 0,
                "unchecked_count": len(placeholders),
            }
            conn.execute(
                """INSERT INTO assembly_versions(
                       project_id,lot_id,assembly_id,revision,version_no,parent_assembly_id,parent_revision,
                       previous_revision,baseline_revision,document_revision,artifact_id,preview_id,report_id,
                       placeholders_json,summary_json,operator,approver,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, assembly_id, revision, version_no,
                 base_row["assembly_id"] if base_row is not None else None,
                 int(base_row["revision"]) if base_row is not None else None,
                 int(base_row["revision"]) if base_row is not None else None,
                 int(state["baseline_revision"]), next_doc_revision, artifact["artifact_id"],
                 preview["preview_id"] if preview else None, report_id,
                 json_dump(placeholders), json_dump(summary), actor.operator, actor.approver, iso()),
            )
            for module_id, module_revision, selection_mode, ordinal, editor_revision in members:
                conn.execute(
                    "INSERT INTO assembly_version_members(project_id,lot_id,assembly_id,revision,module_id,module_revision,selection_mode,ordinal,editor_document_revision) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (scope.project_id, scope.lot_id, assembly_id, revision, module_id, module_revision,
                     selection_mode, ordinal, editor_revision),
                )
            inherited_risk: list[dict[str, Any]] = []
            for member in members:
                member_module, _member_revision, _selection_mode, _ordinal, member_editor_revision = member
                risk_row = conn.execute(
                    "SELECT risk_json FROM editor_documents WHERE project_id=? AND lot_id=? "
                    "AND target_kind='module' AND target_id=? AND revision=? LIMIT 1",
                    (scope.project_id, scope.lot_id, member_module,
                     int(member_editor_revision or 0)),
                ).fetchone()
                if risk_row is not None:
                    inherited_risk.extend(
                        item for item in json_load(risk_row["risk_json"], []) or []
                        if isinstance(item, dict))
            deduped_risk = []
            seen_risk: set[str] = set()
            for item in inherited_risk:
                key = json_dump(item)
                if key not in seen_risk:
                    seen_risk.add(key)
                    deduped_risk.append(item)
            conn.execute(
                "INSERT INTO editor_documents(project_id,lot_id,target_kind,target_id,revision,artifact_id,blocks_json,body_links_json,composition_json,risk_json,operator,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (scope.project_id, scope.lot_id, "assembly", assembly_id, next_doc_revision,
                 artifact["artifact_id"], json_dump(blocks), json_dump(assembly_body_links),
                 json_dump({"bindings": assembly_bindings, "body_links": assembly_body_links}),
                 json_dump(deduped_risk), actor.operator, iso()),
            )
            conn.execute(
                "UPDATE lot_workbench_state SET current_assembly_id=?,current_assembly_revision=?,updated_at=? "
                "WHERE project_id=? AND lot_id=?",
                (assembly_id, revision, iso(), scope.project_id, scope.lot_id),
            )
            self.repo.bump(conn, scope, "document_revision")
            receipt = self.repo.create_task(
                conn, scope, actor, kind="assembly_build", zone_id="editor:assembly",
                operation_key=body.operation_key, subject=("assembly", assembly_id),
                result={"assembly_id": assembly_id, "revision": revision,
                        "document_revision": next_doc_revision,
                        "preview_id": preview["preview_id"] if preview else None,
                        "report_id": report_id, "artifact_id": artifact["artifact_id"]},
            )
            self.repo.remember(conn, scope, actor, "assembly.create", body.operation_key, request, receipt, receipt["task_id"])
            return receipt
