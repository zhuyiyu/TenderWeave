"""Vendor material checklist, missing dimensions and return letters."""

from __future__ import annotations

from typing import Any, cast

from core.errors import InvalidInputError, NotFoundError
from core.models import ActorContext, Scope
from core.services.workbench.artifacts import V11Artifacts
from core.services.workbench.repository import StaleRevisionError, WorkbenchRepository, json_load
from core.services.workbench.vendor_parts.assignments import effective_vendor_assignments


class VendorChecklistMixin:
    artifacts: V11Artifacts
    repo: WorkbenchRepository
    _checklist_metadata: Any

    @staticmethod
    def _checklist_docx(
        vendor_name: str,
        rows: list[Any],
        purchaser: str = "",
        project_name: str = "",
        project_code: str = "",
        validity: int | None = None,
        delivery: int | None = None,
        sample_table=None,
    ) -> bytes:
        import io as _io
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.oxml.ns import qn
        from docx.shared import Cm, Pt
        from docx.enum.text import WD_COLOR_INDEX

        doc = Document()
        section = doc.sections[0]
        section.page_width, section.page_height = Cm(21), Cm(29.7)
        from docx.shared import RGBColor

        style = doc.styles["Normal"]
        normal_font = cast(Any, getattr(style, "font", None))
        normal_font.name = "Microsoft YaHei"
        normal_font.size = Pt(10)
        normal_font.color.rgb = RGBColor(0, 0, 0)
        style_element = style._element
        if style_element is not None:
            fonts = style_element.get_or_add_rPr().get_or_add_rFonts()
            for attr in ("w:eastAsiaTheme", "w:asciiTheme", "w:hAnsiTheme"):
                fonts.attrib.pop(qn(attr), None)
            fonts.set(qn("w:eastAsia"), "微软雅黑")
        if purchaser or project_name or project_code or validity or delivery:
            note = doc.add_paragraph()
            meta_bits = [f"采购人：{purchaser or '待填写'}", f"项目名称：{project_name or '待填写'}"]
            if project_code:
                meta_bits.append(f"项目编号：{project_code}")
            if validity:
                meta_bits.append(f"投标有效期：{validity} 天")
            if delivery:
                meta_bits.append(f"交货/交付期：{delivery} 天")
            meta_bits.append(f"投标主体：{vendor_name}")
            note.add_run("；".join(meta_bits) + "。").font.name = "Microsoft YaHei"
        for level in range(1, 5):
            heading_style = doc.styles[f"Heading {level}"]
            heading_font = cast(Any, getattr(heading_style, "font", None))
            heading_font.name = "Microsoft YaHei"
            heading_font.color.rgb = RGBColor(0, 0, 0)
            heading_font.italic = False
            heading_element = heading_style._element
            if heading_element is not None:
                fonts = heading_element.get_or_add_rPr().get_or_add_rFonts()
                for attr in ("w:eastAsiaTheme", "w:asciiTheme", "w:hAnsiTheme"):
                    fonts.attrib.pop(qn(attr), None)
                fonts.set(qn("w:eastAsia"), "微软雅黑")
        dimensions = [
            "彩页/选型",
            "资质能力及扩容单价",
            "物料/BOM",
            "偏离表模板及技术原文",
            "原厂授权",
            "原厂服务/质保与软件授权年限",
            "实施/POC",
            "原厂人员/案例",
            "商务分项报价、维保费率和续订费",
        ]

        def dimension_for(row: Any) -> int:
            kind = str(row["material_kind"] or "")
            text = f"{row['title'] or ''} {row['source_quote'] or ''}"
            if kind in {"brochure", "parameter_table"} or "彩页" in text or "选型" in text:
                return 0
            if kind in {"test_report", "qualification_cert"} or any(
                t in text for t in ("检测报告", "认证", "软著", "资质")
            ):
                return 1
            if kind == "bom_config" or "BOM" in text.upper() or "配置清单" in text or "备件" in text:
                return 2
            if kind == "deviation_table" or "偏离" in text:
                return 3
            if kind == "manufacturer_auth" or "授权" in text:
                return 4
            if kind == "vendor_service_commitment" or any(t in text for t in ("维保", "质保", "SLA", "服务承诺")):
                return 5
            if any(t in text for t in ("实施", "POC", "方案", "功能")):
                return 6
            if any(t in text for t in ("人员", "案例", "业绩", "售后")):
                return 7
            if any(t in text for t in ("报价", "续订", "续费", "维保比例")):
                return 8
            return 3

        grouped: dict[int, list[Any]] = {}
        seen_quotes: set[str] = set()
        for row in rows:
            quote = (row["source_quote"] or row["title"] or "").strip()
            if not quote or quote in seen_quotes:
                continue
            seen_quotes.add(quote)
            grouped.setdefault(dimension_for(row), []).append(row)
        counter = 0
        highlight_terms = ("交付", "盖章", "鲜章", "期限", "有效期", "报价", "★", "▲")
        total_chars = sum(
            len((row["source_quote"] or row["title"] or "")[:1800]) for items in grouped.values() for row in items
        )
        highlight_budget = max(1, int(total_chars * 0.15)) if total_chars >= 7 else 0
        highlight_used = 0
        for dim_index, title in enumerate(dimensions):
            if dim_index not in grouped:
                continue
            counter += 1
            heading = doc.add_heading(f"{'一二三四五六七八九'[counter - 1]}、{title}", level=1)
            heading.paragraph_format.keep_with_next = True
            if dim_index == 4:
                note = doc.add_paragraph()
                note_text = (
                    "授权函须载明采购人、项目名称/编号、投标有效期、<待填：被授权人全称>及<待填：营业执照地址>，"
                    "并加盖鲜章、落款日期。"
                )
                allowed = max(0, min(len(note_text), highlight_budget - highlight_used))
                if allowed:
                    note_run = note.add_run(note_text[:allowed])
                    note_run.font.highlight_color = WD_COLOR_INDEX.YELLOW
                    highlight_used += allowed
                if allowed < len(note_text):
                    note.add_run(note_text[allowed:])
            for row in grouped[dim_index]:
                paragraph = doc.add_paragraph()
                paragraph.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
                quote = (row["source_quote"] or row["title"] or "")[:1800]
                if any(term in quote for term in highlight_terms) and highlight_used < highlight_budget:
                    allowed = max(0, min(len(quote), highlight_budget - highlight_used))
                    if allowed:
                        run = paragraph.add_run(quote[:allowed])
                        run.font.highlight_color = WD_COLOR_INDEX.YELLOW
                        highlight_used += allowed
                    if allowed < len(quote):
                        paragraph.add_run(quote[allowed:])
                else:
                    paragraph.add_run(quote)
        if 2 in grouped:
            table = doc.add_table(rows=1, cols=3)
            table.style = "Table Grid"
            for cell, value in zip(table.rows[0].cells, ["材料项", "原厂材料", "备注"], strict=False):
                cell.text = value
            from docx.oxml import OxmlElement

            header_pr = table.rows[0]._tr.get_or_add_trPr()
            header_pr.append(OxmlElement("w:tblHeader"))
            for row in grouped[2]:
                cells = table.add_row().cells
                cells[0].text = (row["title"] or "配置项")[:60]
                cells[1].text = "待原厂提供"
                cells[2].text = ""
                tr_pr = cells[0]._tc.getparent().get_or_add_trPr()
                tr_pr.append(OxmlElement("w:cantSplit"))
        if sample_table is not None:
            import copy as _copy

            doc.add_heading("附件、招标原表样张（保留合并几何）", level=1)
            body = doc.element.body
            sect_pr = body.find(qn("w:sectPr"))
            if sect_pr is not None:
                sect_pr.addprevious(_copy.deepcopy(sample_table))
            else:
                body.append(_copy.deepcopy(sample_table))
        buffer = _io.BytesIO()
        doc.save(buffer)
        return buffer.getvalue()

    @staticmethod
    def _checklist_missing_fields(rows: list[Any]) -> list[dict[str, Any]]:
        dimensions = [
            "彩页/选型",
            "资质能力及扩容单价",
            "物料/BOM",
            "偏离表模板及技术原文",
            "原厂授权",
            "原厂服务/质保与软件授权年限",
            "实施/POC",
            "原厂人员/案例",
            "商务分项报价、维保费率和续订费",
        ]
        present: set[int] = set()
        for row in rows:
            kind = str((row.get("material_kind") if isinstance(row, dict) else row["material_kind"]) or "")
            text = (
                f"{row.get('title') or ''} {row.get('source_quote') or ''}"
                if isinstance(row, dict)
                else f"{row['title'] or ''} {row['source_quote'] or ''}"
            )
            if kind in {"brochure", "parameter_table"} or "彩页" in text or "选型" in text:
                present.add(0)
            elif kind in {"test_report", "qualification_cert"} or any(
                t in text for t in ("检测报告", "认证", "软著", "资质")
            ):
                present.add(1)
            elif kind == "bom_config" or "BOM" in text.upper() or "配置清单" in text or "备件" in text:
                present.add(2)
            elif kind == "deviation_table" or "偏离" in text:
                present.add(3)
            elif kind == "manufacturer_auth" or "授权" in text:
                present.add(4)
            elif kind == "vendor_service_commitment" or any(t in text for t in ("维保", "质保", "SLA", "服务承诺")):
                present.add(5)
            elif any(t in text for t in ("实施", "POC", "方案", "功能")):
                present.add(6)
            elif any(t in text for t in ("人员", "案例", "业绩", "售后")):
                present.add(7)
            elif any(t in text for t in ("报价", "续订", "续费", "维保比例")):
                present.add(8)
        return [
            {
                "code": "MISSING_DIMENSION",
                "dimension": dimensions[index],
                "message": f"缺少{dimensions[index]}类原厂材料",
            }
            for index in range(9)
            if index not in present
        ]

    def checklist(
        self,
        scope: Scope,
        actor: ActorContext,
        vendor_id: str,
        operation_key: str,
        expected_assignment_revision: int = 0,
        expected_baseline_revision: int | None = None,
    ) -> dict[str, Any]:
        request = {
            "vendor_id": vendor_id,
            "expected_assignment_revision": expected_assignment_revision,
            "expected_baseline_revision": expected_baseline_revision,
        }
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "vendors.checklist", operation_key, request)
            if previous:
                return previous
            state = self.repo.state(conn, scope)
            if expected_baseline_revision is not None and int(state["baseline_revision"]) != expected_baseline_revision:
                raise StaleRevisionError("招标基线已更新，请刷新后重试")
            if expected_assignment_revision and int(state["assignment_revision"]) != expected_assignment_revision:
                raise StaleRevisionError(
                    "原厂分工已更新，请刷新后重试", details={"current_revision": int(state["assignment_revision"])}
                )
            vendor = conn.execute(
                "SELECT * FROM vendor_parties WHERE project_id=? AND lot_id=? AND vendor_id=?",
                (scope.project_id, scope.lot_id, vendor_id),
            ).fetchone()
            if vendor is None:
                raise NotFoundError("原厂不存在", field="vendor_id")
            effective_rows = [
                item
                for item in effective_vendor_assignments(conn, scope, vendor_id)
                if item.get("state") == "confirmed"
            ]
            rows = []
            for item in effective_rows:
                requirement = conn.execute(
                    "SELECT title,source_quote,requirement_level,material_kind FROM v11_requirements "
                    "WHERE project_id=? AND lot_id=? AND req_id=? AND revision=? AND is_current=1",
                    (scope.project_id, scope.lot_id, item["req_id"], item["requirement_revision"]),
                ).fetchone()
                if requirement is not None:
                    rows.append(
                        {
                            "req_id": item["req_id"],
                            "title": requirement["title"],
                            "source_quote": requirement["source_quote"],
                            "requirement_level": requirement["requirement_level"],
                            "material_kind": requirement["material_kind"],
                        }
                    )
            if not rows and expected_baseline_revision is not None:
                raise InvalidInputError("该原厂尚无已确认的备料条款", code="VENDOR_CHECKLIST_EMPTY", field="vendor_id")
            checklist_meta = self._checklist_metadata(
                conn, paths, scope, baseline_revision=int(state["baseline_revision"])
            )
            artifact = self.artifacts.persist_bytes(
                scope,
                actor,
                paths,
                conn,
                self._checklist_docx(
                    vendor["display_name"],
                    rows,
                    purchaser=checklist_meta.purchaser.value if checklist_meta.purchaser else "",
                    project_name=checklist_meta.project_name.value if checklist_meta.project_name else "",
                    project_code=checklist_meta.project_code.value if checklist_meta.project_code else "",
                    validity=checklist_meta.validity.value if checklist_meta.validity else None,
                    delivery=checklist_meta.delivery.value if checklist_meta.delivery else None,
                    sample_table=checklist_meta.sample_table,
                ),
                name="需提供材料清单.docx",
                extension="docx",
                media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
            missing_fields = (
                [{"code": "VENDOR_CHECKLIST_NO_CONFIRMED_ROWS", "message": "该原厂暂无已确认备料条款"}]
                if not rows
                else self._checklist_missing_fields(rows)
            )
            if checklist_meta.sample_table is not None:
                missing_fields = [item for item in missing_fields if item.get("dimension") != "偏离表模板及技术原文"]
            # A genuinely missing tender metadata field is surfaced, not
            # replaced by the project/lot name.
            for field, code, value, label in (
                ("purchaser", "PURCHASER_MISSING", checklist_meta.purchaser, "采购人"),
                ("project_name", "PROJECT_NAME_MISSING", checklist_meta.project_name, "项目名称"),
                ("project_code", "PROJECT_CODE_MISSING", checklist_meta.project_code, "项目编号"),
                ("validity", "BID_VALIDITY_MISSING", checklist_meta.validity, "投标有效期"),
            ):
                if value is None:
                    message = (
                        f"招标原件{label}存在未解决冲突，请人工核对"
                        if field in checklist_meta.conflicted_fields
                        else f"招标原件未提取到{label}"
                    )
                    missing_fields.append({"code": code, "message": message})
            receipt = self.repo.create_task(
                conn,
                scope,
                actor,
                kind="vendor_checklist",
                zone_id=f"vendors:{vendor_id}",
                operation_key=operation_key,
                subject=("vendor", vendor_id),
                result={
                    "artifact_id": artifact["artifact_id"],
                    "revision": int(state["assignment_revision"]),
                    "missing_fields": missing_fields,
                },
            )
            self.repo.remember(conn, scope, actor, "vendors.checklist", operation_key, request, receipt)
            return receipt

    def returns(
        self, scope: Scope, actor: ActorContext, vendor_id: str, *, limit: int = 50, cursor: str | None = None
    ) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            state = self.repo.state(conn, scope)
            rows = conn.execute(
                "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND vendor_id=? AND state='returned' "
                "AND revision=(SELECT MAX(r.revision) FROM vendor_files_v11 r WHERE r.project_id=vendor_files_v11.project_id "
                "AND r.lot_id=vendor_files_v11.lot_id AND r.file_id=vendor_files_v11.file_id) LIMIT ?",
                (scope.project_id, scope.lot_id, vendor_id, limit),
            ).fetchall()
            items = [
                {
                    "file_id": row["file_id"],
                    "file_revision": int(row["revision"]),
                    "requirement_ids": json_load(row["requirement_ids_json"], []),
                    "summary": row["risk_summary"] or "材料需要重新提交",
                    "requested_fix": row["return_reason"] or "请按招标要求补齐材料后重新上传",
                    "copy_text": f"文件《{row['display_name']}》需要重新提交：{row['return_reason'] or '请补齐材料'}",
                    "anchors": [],
                }
                for row in rows
            ]
            from core.services.workbench.pagination import paginate

            page, next_cursor = paginate(items, cursor, limit, lambda item: item["file_id"])
            return {"intake_revision": int(state["intake_revision"]), "items": page, "next_cursor": next_cursor}

    @staticmethod
    def _tender_page_for_requirement(body_json: Any) -> int | None:
        body = json_load(body_json, {}) if isinstance(body_json, str) else body_json
        if not isinstance(body, dict):
            return None
        locator = body.get("anchor_locator")
        page = locator.get("page") if isinstance(locator, dict) else None
        if isinstance(page, int) and page >= 1:
            return page
        anchors = body.get("anchors")
        first = anchors[0] if isinstance(anchors, list) and anchors else None
        page = first.get("page") if isinstance(first, dict) else None
        return page if isinstance(page, int) and page >= 1 else None
