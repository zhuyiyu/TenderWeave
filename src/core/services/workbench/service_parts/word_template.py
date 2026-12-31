"""Workbench word template methods."""

from __future__ import annotations

from typing import Any
from core.errors import InvalidInputError
from core.models import ActorContext, Scope
from core.services.workbench.repository import StaleRevisionError, digest, iso


class WordTemplateMixin:
    core: Any
    repo: Any

    def get_word_template(self, scope: Scope, actor: ActorContext) -> dict[str, Any]:
        try:
            self.core.access.authorize_project(actor, scope.project_id, "project.manage")
            can_manage = actor.actor_type == "human"
        except Exception:
            can_manage = False
        with self.repo.open(scope, actor) as (_, conn, _repo):
            row = conn.execute(
                "SELECT revision,sha256,display_name FROM project_word_templates "
                "WHERE project_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id,),
            ).fetchone()
            if row is None:
                return {"revision": 0, "sha256": None, "display_name": None, "can_manage": can_manage}
            return {
                "revision": int(row["revision"]),
                "sha256": row["sha256"],
                "display_name": row["display_name"],
                "can_manage": can_manage,
            }

    def bind_word_template(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        filename: str,
        data: bytes,
        expected_template_revision: int,
        operation_key: str,
    ) -> dict[str, Any]:
        import hashlib
        import io
        import zipfile
        from core.storage.worldirs import write_work_bytes_atomic

        if actor.actor_type != "human":
            from core.errors import ScopeDeniedError

            raise ScopeDeniedError("Word 模板只能由具名自然人绑定", field="actor")
        try:
            self.core.access.authorize_project(actor, scope.project_id, "project.manage")
        except Exception:
            raise
        if not data.startswith(b"PK") or len(data) > 32 * 1024 * 1024:
            raise InvalidInputError("Word 模板必须是 32 MiB 以内的 DOCX 文件", field="file")
        from pathlib import Path as _Path
        from core.security.ooxml_document import sanitize_docx

        filename = _Path(str(filename or "template.docx")).name
        filename = "".join(ch for ch in filename if ch.isprintable() and ch not in "<>")[:200] or "template.docx"
        data, _sanitize_counts = sanitize_docx(
            data, mode="template", max_expanded_bytes=min(128 * 1024 * 1024, 32 * 1024 * 1024 * 4)
        )
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                xml = archive.read("word/document.xml").decode("utf-8", errors="ignore")
        except Exception:
            raise InvalidInputError("Word 模板结构无效", field="file") from None
        import xml.etree.ElementTree as ET

        try:
            root = ET.fromstring(xml)
        except ET.ParseError:
            raise InvalidInputError(
                "Word 模板 document.xml 结构无效", code="WORD_TEMPLATE_MARKERS_REQUIRED", field="file"
            ) from None
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        tags = []
        for sdt in root.findall(".//w:sdt", ns):
            tag = sdt.find("./w:sdtPr/w:tag", ns)
            if tag is None:
                tag = sdt.find("./w:sdtPr/w:alias", ns)
            if tag is not None:
                tags.append(tag.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val"))
        if tags.count("gaw_toc") != 1 or tags.count("gaw_body") != 1:
            raise InvalidInputError(
                "Word 模板必须恰含各一个 gaw_toc 与 gaw_body 内容控件",
                code="WORD_TEMPLATE_MARKERS_REQUIRED",
                field="file",
            )
        if tags.index("gaw_toc") > tags.index("gaw_body"):
            raise InvalidInputError(
                "Word 模板中 gaw_toc 必须位于 gaw_body 之前", code="WORD_TEMPLATE_MARKERS_REQUIRED", field="file"
            )
        sha256 = hashlib.sha256(data).hexdigest()
        with self.repo.transaction(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(
                conn,
                scope,
                actor,
                "word_template.bind",
                operation_key,
                {"sha256": sha256, "expected": expected_template_revision},
            )
            if previous:
                return previous
            current = conn.execute(
                "SELECT revision FROM project_word_templates WHERE project_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id,),
            ).fetchone()
            current_revision = int(current["revision"]) if current else 0
            if current_revision != expected_template_revision:
                raise StaleRevisionError(
                    "Word 模板已更新，请刷新后重试", details={"current_revision": current_revision}
                )
            revision = current_revision + 1
            blob_key = f"word-template-{revision}-{sha256[:12]}.docx"
            write_work_bytes_atomic(paths, scope.lot_id, blob_key, data)
            conn.execute(
                """INSERT INTO project_word_templates(
                       project_id,revision,sha256,blob_key,display_name,operator,operation_key,
                       request_digest,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    revision,
                    sha256,
                    blob_key,
                    filename,
                    actor.operator,
                    operation_key,
                    digest({"sha256": sha256, "expected": expected_template_revision}),
                    iso(),
                ),
            )
            result = {
                "revision": revision,
                "sha256": sha256,
                "display_name": filename,
                "can_manage": actor.actor_type == "human",
            }
            self.repo.remember(
                conn,
                scope,
                actor,
                "word_template.bind",
                operation_key,
                {"sha256": sha256, "expected": expected_template_revision},
                result,
            )
            return result

    def _check_template_revision(self, scope: Scope, actor: ActorContext, revision: int | None) -> None:
        if revision is None or int(revision) <= 0:
            return
        with self.repo.open(scope, actor) as (_, conn, _repo):
            row = conn.execute(
                "SELECT 1 FROM project_word_templates WHERE project_id=? AND revision=?",
                (scope.project_id, int(revision)),
            ).fetchone()
        if row is None:
            raise InvalidInputError("指定的 Word 模板版本不存在", field="template_revision")

    def _template_bytes(self, scope: Scope, actor: ActorContext, body) -> bytes | None:
        revision = getattr(body, "template_revision", None)
        if revision == 0:
            return None
        with self.repo.open(scope, actor) as (_, conn, _repo):
            if revision is None:
                row = conn.execute(
                    "SELECT * FROM project_word_templates WHERE project_id=? ORDER BY revision DESC LIMIT 1",
                    (scope.project_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM project_word_templates WHERE project_id=? AND revision=?",
                    (scope.project_id, int(revision)),
                ).fetchone()
            if row is None:
                if revision is None:
                    return None
                raise InvalidInputError("指定的 Word 模板版本不存在", field="template_revision")
            blob_key = str(row["blob_key"])
        from core.storage.worldirs import read_work_bytes
        from core.storage.db import ProjectPaths

        paths = ProjectPaths.for_project(self.core.projects_root, scope.project_id)
        data = read_work_bytes(paths, scope.lot_id, blob_key)
        if data is None:
            raise InvalidInputError("Word 模板文件不可用", field="template_revision")
        from core.security.ooxml_document import assert_clean_ooxml

        assert_clean_ooxml(data, mode="template")
        return data
