"""Tender deviation-table template recognition (REQ-02)."""
from __future__ import annotations

import io
import json
import re
from types import SimpleNamespace
from typing import Any

from core.models import ActorContext, Scope
from core.services.outbound_http import active_engine
from core.services.workbench.repository import WorkbenchRepository, iso, json_load, new_id

_KEYWORDS = ("技术规格偏离表", "技术偏离表", "点对点应答表", "商务偏离表", "偏离表")
DEFAULT_COLUMNS = [
    {"index": 0, "header": "序号", "role": "seq", "width_hint": 8},
    {"index": 1, "header": "招标文件条目号", "role": "clause_label", "width_hint": 18},
    {"index": 2, "header": "招标规格", "role": "tender_spec", "width_hint": 42},
    {"index": 3, "header": "投标规格", "role": "bid_spec", "width_hint": 42},
    {"index": 4, "header": "偏离说明", "role": "deviation_note", "width_hint": 24},
]


class _TemplateColumnOut(__import__("pydantic").BaseModel):
    header: str = ""
    role: str | None = None
    width_hint: int | None = None


class _DeviationTemplateOut(__import__("pydantic").BaseModel):
    table_title: str = ""
    columns: list[_TemplateColumnOut] = __import__("pydantic").Field(default_factory=list)
    notes: list[str] = __import__("pydantic").Field(default_factory=list)
    sample_rows: list[list[str]] = __import__("pydantic").Field(default_factory=list)


def _norm(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).casefold()


def _role_for_header(header: str) -> str:
    value = _norm(header)
    if any(token in value for token in ("序号", "项次", "编号")) and "条目" not in value and "条款" not in value:
        return "seq"
    if any(token in value for token in ("条目号", "条款号", "条款编号", "招标文件条目")):
        return "clause_label"
    if any(token in value for token in ("分组", "设备名称", "产品名称", "货物名称", "品目", "子系统", "分项名称")):
        return "group_title"
    if (
        any(token in value for token in ("偏离情况", "偏离结论", "是否偏离", "偏离与否", "响应/偏离", "偏离/响应"))
        or value in {"响应", "偏离", "响应偏离", "偏离响应", "响应及偏离"}
    ):
        return "deviation_verdict"
    if any(token in value for token in ("偏离说明", "偏离原因", "说明", "备注", "差异")):
        return "deviation_note"
    if any(token in value for token in ("页码", "佐证", "证据", "证明", "依据", "材料")):
        return "evidence_ref"
    if any(token in value for token in ("投标规格", "投标响应", "投标参数", "我方应答", "响应规格", "应答")):
        return "bid_spec"
    if any(token in value for token in ("招标规格", "招标要求", "技术规格", "技术要求", "招标参数", "需求", "指标")):
        return "tender_spec"
    return "custom"


def _columns_from_headers(headers: list[str]) -> list[dict[str, Any]]:
    columns = []
    for index, header in enumerate(headers):
        role = _role_for_header(header)
        width = 42 if role in {"tender_spec", "bid_spec"} else 28 if role in {"deviation_note", "clause_label"} else 10
        columns.append({"index": index, "header": header or f"列{index + 1}", "role": role,
                        "width_hint": width})
    return columns


def _split_row_text(raw: str) -> list[str]:
    return [part.strip() for part in re.split(r"\s*\|\s*|\t+", str(raw or "")) if part.strip()]


class DeviationTemplateService:
    def __init__(self, core: Any) -> None:
        self.core = core
        self.repo = WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))

    @staticmethod
    def default_spec(domain: str = "technical", *,
                     source_doc_id: str | None = None,
                     source_sha256: str | None = None) -> dict[str, Any]:
        return {
            "spec_id": None, "domain": domain, "source_doc_id": source_doc_id,
            "source_sha256": source_sha256, "chapter_path": "",
            "detection_mode": "default_fallback", "table_title": "偏离表",
            "column_count": len(DEFAULT_COLUMNS), "raw_headers": [c["header"] for c in DEFAULT_COLUMNS],
            "columns": [dict(item) for item in DEFAULT_COLUMNS], "notes": [],
            "sample_rows": [], "audit_log_id": None, "is_active": 1,
        }

    @staticmethod
    def _row_to_spec(row: Any) -> dict[str, Any]:
        return {
            "spec_id": row["spec_id"], "domain": row["domain"],
            "source_doc_id": row["source_doc_id"], "source_sha256": row["source_sha256"],
            "chapter_path": row["chapter_path"], "detection_mode": row["detection_mode"],
            "table_title": row["table_title"], "column_count": int(row["column_count"]),
            "raw_headers": json_load(row["raw_headers_json"], []),
            "columns": json_load(row["columns_json"], []),
            "notes": json_load(row["notes_json"], []),
            "sample_rows": json_load(row["sample_rows_json"], []),
            "audit_log_id": row["audit_log_id"], "is_active": int(row["is_active"]),
        }

    @staticmethod
    def is_detected_spec(spec: dict[str, Any] | None) -> bool:
        """True only when a real tender sample template was recognised (not the fallback default)."""
        if not isinstance(spec, dict) or not spec.get("spec_id"):
            return False
        mode = str(spec.get("detection_mode") or "")
        columns = spec.get("columns") or []
        return not mode.startswith("default_") and len(columns) >= 1

    def get_active_spec(self, scope: Scope, actor: ActorContext, domain: str = "technical") -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_p, conn, _r):
            row = conn.execute(
                "SELECT * FROM deviation_template_specs WHERE project_id=? AND lot_id=? "
                "AND is_active=1 AND domain IN (?, 'all') ORDER BY updated_at DESC, spec_id DESC LIMIT 1",
                (scope.project_id, scope.lot_id, domain),
            ).fetchone()
            if row is not None:
                return self._row_to_spec(row)
        return self.default_spec(domain)

    def _tables_from_units(self, units: list[Any]) -> list[dict[str, Any]]:
        tables: list[dict[str, Any]] = []
        texts = [str(getattr(u, "raw_text", "") or "") for u in units]
        for index, unit in enumerate(units):
            rows = getattr(unit, "table_rows", None)
            if not isinstance(rows, list):
                rows = (getattr(unit, "meta", None) or {}).get("rows")
            matrix: list[list[str]] = []
            raw_unit_text = str(getattr(unit, "raw_text", "") or "")
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and isinstance(row.get("cells"), list):
                        cells: list[str] = []
                        for cell in row["cells"]:
                            if not isinstance(cell, dict):
                                continue
                            text = cell.get("text")
                            if text is None and isinstance(cell.get("start"), int) and isinstance(cell.get("end"), int):
                                text = raw_unit_text[cell["start"]:cell["end"]]
                            cells.append(str(text or "").strip())
                        matrix.append(cells)
                    elif isinstance(row, (list, tuple)):
                        matrix.append([str(cell or "").strip() for cell in row])
            if not matrix and (getattr(unit, "block_type", None) == "table"
                               or (getattr(unit, "meta", None) or {}).get("block_type") == "table"):
                lines = [line for line in str(getattr(unit, "raw_text", "") or "").splitlines() if line.strip()]
                matrix = [_split_row_text(line) for line in lines]
            matrix = [row for row in matrix if any(row)]
            if len(matrix) < 1:
                continue
            title = ""
            notes: list[str] = []
            for neighbour in range(max(0, index - 3), min(len(units), index + 4)):
                if neighbour == index:
                    continue
                text = texts[neighbour].strip()
                if not text:
                    continue
                for line in text.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    if any(key in line for key in _KEYWORDS) and not title:
                        title = line[:120]
                    if re.search(r"注\s*[:：]|说明|不得|须|应", line) and len(notes) < 6:
                        notes.append(line[:300])
            tables.append({"matrix": matrix, "title": title, "notes": notes,
                           "chapter_path": str(getattr(unit, "chapter_path", "") or "")})
        return tables

    def _tables_from_data(self, data: bytes | None) -> list[dict[str, Any]]:
        if not data or not data.startswith(b"PK"):
            return []
        try:
            from docx import Document
            from docx.table import Table
            from docx.text.paragraph import Paragraph
            doc = Document(io.BytesIO(data))
        except Exception:
            return []
        tables: list[dict[str, Any]] = []
        recent_paragraphs: list[str] = []
        for child in doc.element.body.iterchildren():
            local = str(child.tag).rsplit("}", 1)[-1]
            if local == "p":
                text = str(Paragraph(child, doc).text or "").strip()
                if text:
                    recent_paragraphs.append(text)
                    recent_paragraphs = recent_paragraphs[-12:]
                continue
            if local != "tbl":
                continue
            table = Table(child, doc)
            matrix = [[str(cell.text or "").strip() for cell in row.cells] for row in table.rows]
            matrix = [row for row in matrix if any(row)]
            if not matrix:
                continue
            joined = " ".join(" ".join(row) for row in matrix[:2])
            title = next((p for p in reversed(recent_paragraphs[-6:])
                          if any(k in p for k in _KEYWORDS)), "")
            if (not title and not any(k in joined for k in _KEYWORDS)
                    and not ("招标" in joined and "投标" in joined)):
                continue
            notes = [p for p in recent_paragraphs[-8:]
                     if re.search(r"注\s*[:：]|不得|须|应|说明", p)][:6]
            tables.append({"matrix": matrix, "title": title[:120],
                           "notes": [n[:300] for n in notes], "chapter_path": ""})
        return tables

    def _choose_table(self, tables: list[dict[str, Any]]) -> dict[str, Any] | None:
        best: tuple[tuple[int, int, int], dict[str, Any]] | None = None
        for table in tables:
            matrix = table["matrix"]
            cols = max((len(row) for row in matrix), default=0)
            if not 3 <= cols <= 16:
                continue
            joined = " ".join(" ".join(row) for row in matrix[:2] + matrix[-1:])
            title = str(table.get("title") or "")
            title_hit = sum(1 for key in _KEYWORDS if key in title)
            header_hit = sum(1 for key in _KEYWORDS if key in joined)
            score = title_hit * 4 + header_hit * 2
            if not score and not ("招标" in joined and "投标" in joined):
                continue
            header_rows = matrix[:2]
            headers = max(header_rows, key=len) if header_rows else []
            roles = {_role_for_header(str(cell)) for cell in headers if str(cell).strip()}
            for role, weight in (("tender_spec", 5), ("bid_spec", 5), ("deviation_note", 3),
                                 ("deviation_verdict", 3), ("clause_label", 2), ("seq", 1),
                                 ("group_title", 1)):
                if role in roles:
                    score += weight
            score += min(cols, 8)
            if cols < 5 and not ({"tender_spec", "bid_spec"} <= roles):
                score -= 4
            candidate = (score, cols, header_hit)
            if best is None or candidate > best[0]:
                best = (candidate, table)
        return best[1] if best else None

    def _spec_from_table(self, table: dict[str, Any], *, source_doc_id: str | None,
                         source_sha256: str | None) -> dict[str, Any]:
        matrix = table["matrix"]
        max_cols = max(len(row) for row in matrix)
        headers: list[str] = []
        for row in matrix[:2]:
            candidate = [cell.strip() for cell in row]
            if len([c for c in candidate if c]) >= max(2, max_cols - 1):
                headers = candidate + [""] * (max_cols - len(candidate))
                break
        if not headers:
            headers = (matrix[0] + [""] * max_cols)[:max_cols]
        if max_cols > 1 and headers and all(not h for h in headers[1:]):
            headers = [headers[0] + f"列{i + 1}" for i in range(max_cols)]
        headers = [(h or f"列{i + 1}")[:80] for i, h in enumerate(headers[:max_cols])]
        if len(headers) < 3:
            return self.default_spec("all", source_doc_id=source_doc_id, source_sha256=source_sha256)
        sample_rows = [[str(cell)[:500] for cell in row[:len(headers)]]
                       for row in matrix[1:3] if any(row)]
        return {
            "spec_id": new_id("DTS"), "domain": "all",
            "source_doc_id": source_doc_id, "source_sha256": source_sha256,
            "chapter_path": str(table.get("chapter_path") or ""),
            "detection_mode": "docx_direct", "table_title": str(table.get("title") or "招标偏离表")[:120],
            "column_count": len(headers), "raw_headers": headers,
            "columns": _columns_from_headers(headers), "notes": list(table.get("notes") or []),
            "sample_rows": sample_rows, "audit_log_id": None, "is_active": 1,
        }

    def _vision_spec(self, scope: Scope, actor: ActorContext, data: bytes, *,
                     source_doc_id: str | None, source_sha256: str | None,
                     domain: str) -> dict[str, Any] | None:
        if active_engine() == "agent" or not data or not data.startswith(b"%PDF"):
            return None
        try:
            from core.services.parsing.pdf_utils import PdfReader
            reader = PdfReader(io.BytesIO(data))
            pages_text = [(page.extract_text() or "") for page in reader.pages]
            candidates = [idx for idx, text in enumerate(pages_text)
                          if any(key in text for key in _KEYWORDS)]
            if not candidates:
                return None
            candidate_pages = candidates[:3]
            page_range = ",".join(str(idx + 1) for idx in candidate_pages)
            from core.security.media_sandbox import iter_pdf_pages
            pages = list(iter_pdf_pages(data, page_range, dpi=200, max_pages=3))
            if not pages:
                return None
            plan = self.core.settings.ocr_plan(purpose="tender_ocr")
            from core.services.workbench.llm_client import CallContext
            result = self.core.workbench.llm.verify_visual_json_sync(
                plan, pages, _DeviationTemplateOut,
                context=CallContext(scope, actor, f"deviation-template:{source_sha256 or 'pdf'}",
                                    purpose="regular", thinking="none",
                                    task_call_kind="deviation_template_vision"),
                task_call_kind="deviation_template_vision", max_output_tokens=None,
            )
            value = result.value
            audit_log_id = getattr(getattr(result, "invocation", None), "log_id", None)
            if not audit_log_id:
                attempt_ids = getattr(result, "attempt_log_ids", None)
                if isinstance(attempt_ids, (list, tuple)) and attempt_ids:
                    audit_log_id = attempt_ids[-1]
            audit_log_id = str(audit_log_id) if audit_log_id else None
            if isinstance(value, dict):
                value = SimpleNamespace(**value)
            raw_columns = list(getattr(value, "columns", []) or [])
            if not 3 <= len(raw_columns) <= 16:
                return None
            headers: list[str] = []
            roles: list[str | None] = []
            widths: list[int | None] = []
            for index, col in enumerate(raw_columns):
                if isinstance(col, str):
                    header, role, width = col, None, None
                elif isinstance(col, dict):
                    header = str(col.get("header") or col.get("name") or f"列{index + 1}")
                    role = col.get("role")
                    width = col.get("width_hint")
                else:
                    header = str(getattr(col, "header", "") or getattr(col, "name", "") or f"列{index + 1}")
                    role = getattr(col, "role", None)
                    width = getattr(col, "width_hint", None)
                headers.append(header[:80])
                roles.append(str(role) if role else None)
                widths.append(int(width) if isinstance(width, int) else None)
            columns = _columns_from_headers(headers)
            for index, col in enumerate(columns):
                if roles[index]:
                    col["role"] = roles[index]
                if widths[index]:
                    col["width_hint"] = widths[index]
            notes = [str(n)[:300] for n in (getattr(value, "notes", []) or [])][:6]
            samples = [[str(cell)[:500] for cell in row][:len(headers)]
                       for row in (getattr(value, "sample_rows", []) or [])][:2]
            return {
                "spec_id": new_id("DTS"), "domain": "all",
                "source_doc_id": source_doc_id, "source_sha256": source_sha256,
                "chapter_path": "", "detection_mode": "vision_render",
                "table_title": str(getattr(value, "table_title", "") or "招标偏离表")[:120],
                "column_count": len(headers), "raw_headers": headers, "columns": columns,
                "notes": notes, "sample_rows": samples, "audit_log_id": audit_log_id,
                "is_active": 1,
            }
        except Exception:
            return None

    def detect_and_save(self, scope: Scope, actor: ActorContext, *,
                        units: list[Any] | None = None, parsed: Any = None,
                        data: bytes | None = None, source_doc_id: str | None = None,
                        source_sha256: str | None = None, domain: str = "all",
                        chapter_path: str = "", force: bool = False) -> dict[str, Any]:
        if not force and source_sha256:
            with self.repo.open(scope, actor) as (_p, conn, _r):
                existing = conn.execute(
                    "SELECT * FROM deviation_template_specs WHERE project_id=? AND lot_id=? "
                    "AND source_sha256=? AND is_active=1 AND domain=? ORDER BY updated_at DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, source_sha256, domain),
                ).fetchone()
                if existing is not None:
                    return self._row_to_spec(existing)
        work_units = list(units or getattr(parsed, "units", None) or [])
        tables = self._tables_from_units(work_units) or self._tables_from_data(data)
        selected = self._choose_table(tables)
        if selected is not None:
            spec = self._spec_from_table(selected, source_doc_id=source_doc_id,
                                         source_sha256=source_sha256)
        elif active_engine() == "agent":
            spec = self.default_spec(domain, source_doc_id=source_doc_id, source_sha256=source_sha256)
            spec["spec_id"] = new_id("DTS")
        else:
            spec = self._vision_spec(scope, actor, data or b"", source_doc_id=source_doc_id,
                                     source_sha256=source_sha256, domain=domain) or {}
            if not spec:
                spec = self.default_spec(domain, source_doc_id=source_doc_id, source_sha256=source_sha256)
                spec["spec_id"] = new_id("DTS")
        if chapter_path and not spec.get("chapter_path"):
            spec["chapter_path"] = chapter_path
        now = iso()
        with self.repo.transaction(scope, actor) as (_p, conn, _r):
            conn.execute(
                "UPDATE deviation_template_specs SET is_active=0,updated_at=? "
                "WHERE project_id=? AND lot_id=? AND is_active=1 AND domain=?",
                (now, scope.project_id, scope.lot_id, spec.get("domain") or domain),
            )
            conn.execute(
                """INSERT INTO deviation_template_specs(
                       project_id,lot_id,spec_id,domain,source_doc_id,source_sha256,chapter_path,
                       detection_mode,table_title,column_count,raw_headers_json,columns_json,notes_json,
                       sample_rows_json,audit_log_id,is_active,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, spec["spec_id"], spec["domain"],
                 spec.get("source_doc_id"), spec.get("source_sha256"), spec.get("chapter_path") or "",
                 spec["detection_mode"], spec["table_title"], int(spec["column_count"]),
                 json.dumps(spec["raw_headers"], ensure_ascii=False),
                 json.dumps(spec["columns"], ensure_ascii=False),
                 json.dumps(spec["notes"], ensure_ascii=False),
                 json.dumps(spec["sample_rows"], ensure_ascii=False),
                 spec.get("audit_log_id"), 1, now, now),
            )
            return self._attach_agent_hint(spec)

    def _attach_agent_hint(self, spec: dict[str, Any]) -> dict[str, Any]:
        if active_engine() == "agent" and not self.is_detected_spec(spec):
            out = dict(spec)
            out["agent_guidance_zh"] = "零 API（agent）模式绝不触发隐式视觉推理；结构识别未命中偏离表原表时已给默认列头。请补充可读的招标偏离表 Word 模板后重新查看，或显式加 --engine api 使用模型视觉识别。"
            out["next_actions"] = [
                {"action": "supply_template", "label": "补充可读的招标偏离表 Word 模板后重试 deviation template-show"},
                {"action": "explicit_engine_api", "label": "确需视觉模型识别模板时显式加 --engine api（会产生模型调用）"},
            ]
            return out
        return spec

    def detect_for_project(self, scope: Scope, actor: ActorContext, *, domain: str = "technical",
                           force: bool = False) -> dict[str, Any]:
        """Detect using the latest registered procurement source when not done yet."""
        existing = self.get_active_spec(scope, actor, domain)
        if existing.get("spec_id") and not force:
            return self._attach_agent_hint(existing)
        with self.repo.open(scope, actor) as (paths, conn, _r):
            rows = conn.execute(
                "SELECT source_doc_id,version,relative_path,sha256,origin_label FROM sources "
                "WHERE project_id=? AND lot_id=? AND source_kind='procurement' "
                "ORDER BY created_at DESC LIMIT 1", (scope.project_id, scope.lot_id),
            ).fetchone()
        if rows is None:
            return self._attach_agent_hint(existing)
        from core.services.context_assembly import load_registered_source_bytes
        loaded = load_registered_source_bytes(paths, scope, dict(rows))
        data = loaded[1] if loaded else None
        spec = self.detect_and_save(scope, actor, data=data, source_doc_id=str(rows["source_doc_id"]),
                                    source_sha256=str(rows["sha256"]), domain="all", force=force)
        return self._attach_agent_hint(spec)
