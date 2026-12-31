"""Workbench deviation export methods."""

from __future__ import annotations

from typing import Any
from core.errors import InvalidInputError
from core.security.desensitize import verify_office_artifact_clean
from core.models import ActorContext, Scope
from core.services.workbench.service_parts.export_content import _export_sanitize_ctx, _sanitize_nested, _sanitize_text_value


class DeviationExportMixin:
    artifacts: Any
    deviations: Any
    overrides: Any
    repo: Any

    def export_deviation(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        from core.services.workbench.repository import StaleRevisionError

        request = body.model_dump(mode="json")
        export_format = body.format or "xlsx"
        explicit_style = "style" in getattr(body, "model_fields_set", set())
        style = body.style if explicit_style else "minimal_submission"
        if export_format == "docx" and explicit_style and style == "minimal_submission":
            raise InvalidInputError("Word 导出不能使用极简交标样式", field="style")
        if body.revision is not None and body.revision != body.expected_revision:
            raise InvalidInputError("导出修订与当前修订不一致", field="revision")
        if body.profile == "formal" and explicit_style and export_format == "docx" and style == "minimal_submission":
            raise InvalidInputError("正式 Word 导出请选择 legacy 样式", field="style")
        template_source = getattr(body, "template_source", "standard")
        domain = getattr(body, "domain", "technical")
        template_domain = "technical" if domain != "commercial" else "commercial"
        template_spec = self.deviations.template.get_active_spec(scope, actor, template_domain)
        if not self.deviations.template.is_detected_spec(template_spec):
            try:
                detected = self.deviations.template.detect_for_project(scope, actor, domain=template_domain)
            except Exception:
                detected = template_spec
            template_spec = detected if self.deviations.template.is_detected_spec(detected) else None
        if not self.deviations.template.is_detected_spec(template_spec):
            template_spec = None
        if template_source in {"tender", "tender_sample"} and template_spec is None:
            raise InvalidInputError(
                "当前招标未识别到可复用的偏离表原表模板",
                code="DEVIATION_TEMPLATE_UNSUPPORTED",
                field="template_source",
                details={"reason_code": "DEVIATION_TEMPLATE_UNSUPPORTED", "template_source": template_source},
            )
        data = self.deviations.view(scope, actor, limit=10000, domain="all" if domain == "both" else domain)
        _san_ctx = _export_sanitize_ctx()
        _terms: tuple[str, ...] = ()
        _scanner: Any = None
        if _san_ctx is not None:
            _terms, _scanner = _san_ctx
            data = _sanitize_nested(data, _terms)
        needs_sync = int(data.get("needs_sync") or 0)
        if body.profile == "formal" and needs_sync > 0:
            from core.errors import FormalContentUnverifiedError

            raise FormalContentUnverifiedError(
                "偏离表尚未同步最新招标基线，请先重建或核对后再正式导出",
                details={"reason_code": "DEVIATION_NEEDS_SYNC", "needs_sync": needs_sync},
            )
        prepared = None
        pending_red: list[str] = []
        if body.profile == "formal":
            hard_blockers = [
                row["row_id"]
                for row in data["items"]
                if not (row.get("response_text") or "").strip() or row.get("verdict") in {"unfilled", "needs_review"}
            ]
            if hard_blockers:
                from core.errors import FormalContentUnverifiedError

                raise FormalContentUnverifiedError(
                    "正式版仍有空应答或未判定结论，不能导出",
                    details={"reason_code": "FORMAL_CONTENT_UNVERIFIED", "finding_ids": hard_blockers[:200]},
                )
            pending_red = [row["row_id"] for row in data["items"] if row.get("readiness_color") == "red_pending"]
            with self.repo.open(scope, actor) as (_paths, conn, _repo):
                current_revision = int(self.repo.state(conn, scope)["baseline_revision"])
                star_warnings = conn.execute(
                    "SELECT warning_id FROM tender_extraction_warnings "
                    "WHERE project_id=? AND lot_id=? AND baseline_revision=? "
                    "AND state='open' AND importance_level='star_disqualify' "
                    "ORDER BY warning_id",
                    (scope.project_id, scope.lot_id, current_revision),
                ).fetchall()
            warning_ids = [str(row["warning_id"]) for row in star_warnings]
            if pending_red or warning_ids:
                risks = [{"code": "DEVIATION_PENDING_RED", "summary": row_id} for row_id in pending_red[:200]]
                risks.extend(
                    {"code": "TENDER_STAR_WARNINGS_OPEN", "summary": warning_id} for warning_id in warning_ids[:200]
                )
                prepared = self.overrides.challenge(
                    scope,
                    actor,
                    action="export_deviation_with_pending",
                    target_type="deviation_export",
                    target_id=body.operation_key,
                    target_revision=body.expected_revision,
                    risk_summary=("正式偏离表仍有未处置 ★ 拆标告警" if warning_ids else "正式偏离表仍有红字待核行")
                    + "，确认导出后将保留风险标记与审计记录。",
                    risks=risks,
                    operation_key=body.operation_key,
                    request=body.model_dump(mode="json"),
                    confirmation=body.confirmation,
                )
        with self.repo.transaction(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(
                conn, scope, actor, "deviation.export", body.operation_key, request, strict=False
            )
            if previous:
                return previous
            state = self.repo.state(conn, scope)
            if int(state["deviation_revision"]) != body.expected_revision:
                raise StaleRevisionError(
                    "偏离表已更新，请刷新后重试", details={"current_revision": int(state["deviation_revision"])}
                )
            if export_format == "xlsx":
                columns_mode = getattr(body, "columns_mode", "5col")
                if "columns_mode" not in getattr(body, "model_fields_set", set()):
                    columns_mode = "auto"
                if template_source in {"tender", "tender_sample"}:
                    columns_mode = "auto"
                if domain == "both":
                    technical = self.deviations.view(scope, actor, limit=10000, domain="technical")["items"]
                    commercial = self.deviations.view(scope, actor, limit=10000, domain="commercial")["items"]
                    if _san_ctx is not None:
                        technical = _sanitize_nested(list(technical), _terms)
                        commercial = _sanitize_nested(list(commercial), _terms)
                    payload = (
                        self.deviations.export_both_xlsx(
                            technical,
                            commercial,
                            profile=body.profile,
                            columns_mode=columns_mode,
                            template_spec=template_spec,
                        )
                        if style == "minimal_submission"
                        else self.deviations.export_legacy_xlsx(data["items"], profile=body.profile)
                    )
                    filename = "偏离表.xlsx"
                else:
                    payload = (
                        self.deviations.export_xlsx(
                            data["items"], profile=body.profile, columns_mode=columns_mode, template_spec=template_spec
                        )
                        if style == "minimal_submission"
                        else self.deviations.export_legacy_xlsx(data["items"], profile=body.profile)
                    )
                    filename = "商务偏离表.xlsx" if domain == "commercial" else "技术偏离表.xlsx"
                if _san_ctx is not None:
                    filename = _sanitize_text_value(filename, _terms)
                    verify_office_artifact_clean(payload, suffix=".xlsx", scanner=_scanner, label=filename)
                artifact = self.artifacts.persist_bytes(
                    scope,
                    actor,
                    paths,
                    conn,
                    payload,
                    name=filename,
                    extension="xlsx",
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            else:
                columns_mode = getattr(body, "columns_mode", "5col")
                if "columns_mode" not in getattr(body, "model_fields_set", set()):
                    columns_mode = "auto"
                if template_source in {"tender", "tender_sample"}:
                    columns_mode = "auto"
                title = "偏离表" if domain == "both" else "商务偏离表" if domain == "commercial" else "技术偏离表"
                if domain == "both":
                    technical = self.deviations.view(scope, actor, limit=10000, domain="technical")["items"]
                    commercial = self.deviations.view(scope, actor, limit=10000, domain="commercial")["items"]
                    if _san_ctx is not None:
                        technical = _sanitize_nested(list(technical), _terms)
                        commercial = _sanitize_nested(list(commercial), _terms)
                    payload = self.deviations.export_docx(
                        technical,
                        profile=body.profile,
                        columns_mode=columns_mode,
                        title="偏离表",
                        commercial=commercial,
                        template_spec=template_spec,
                    )
                else:
                    from core.services.workbench.artifacts import build_table_docx
                    from core.services.workbench.deviation import _build_rich_spans

                    rows = []
                    rich_list: list[list[dict[str, Any]] | None] = []
                    spec_cols = list((template_spec or {}).get("columns") or [])
                    if columns_mode == "auto" and len(spec_cols) >= 3:
                        headers = [str(col.get("header") or f"列{i + 1}") for i, col in enumerate(spec_cols)]
                        roles = [str(col.get("role") or "custom") for col in spec_cols]
                    elif columns_mode == "6col":
                        headers = ["序号", "招标条款路径", "招标要求", "投标文件章节及条款号", "我方应答", "偏离说明"]
                        roles = ["seq", "clause_label", "tender_spec", "bid_section_ref", "bid_spec", "deviation_note"]
                    else:
                        headers = ["序号", "招标条款路径", "招标要求", "我方应答", "偏离说明"]
                        roles = ["seq", "clause_label", "tender_spec", "bid_spec", "deviation_note"]
                    flag_zh = {
                        "none": "无偏离",
                        "positive": "正偏离",
                        "negative": "负偏离",
                        "pending_evidence": "待复核",
                    }
                    for index, row in enumerate(data["items"], start=1):
                        item: list[str] = []
                        spans_for_row: list[dict[str, Any]] | None = None
                        for role in roles:
                            if role == "seq":
                                item.append(str(row.get("display_no") or index))
                            elif role == "clause_label":
                                marker = row.get("original_marker") or ""
                                item.append(f"{row.get('section_path') or ''} {marker}".strip())
                            elif role == "group_title":
                                item.append(str(row.get("product_group") or ""))
                            elif role == "tender_spec":
                                item.append(str(row.get("requirement_text") or ""))
                            elif role == "bid_section_ref":
                                item.append(str(row.get("bid_section_ref") or ""))
                            elif role == "bid_spec":
                                answer = str(row.get("response_text") or "")
                                item.append(answer)
                                spans_for_row = row.get("rich_spans") or _build_rich_spans(
                                    answer, quote=str(row.get("requirement_text") or "")
                                )
                            elif role == "deviation_verdict":
                                item.append(flag_zh.get(str(row.get("deviation_flag") or ""), ""))
                            elif role == "deviation_note":
                                note = flag_zh.get(str(row.get("deviation_flag") or ""), "")
                                if row.get("deviation_note"):
                                    note = f"{note}（{row['deviation_note']}）" if note else str(row["deviation_note"])
                                item.append(note)
                            elif role == "evidence_ref":
                                item.append("已附佐证" if row.get("vendor_anchors") else "")
                            else:
                                item.append("")
                        rows.append(item)
                        rich_list.append(spans_for_row)
                    payload = build_table_docx(
                        title + ("（工作版）" if body.profile == "working" else ""),
                        headers,
                        rows,
                        readiness=[str(item.get("readiness_color") or "") for item in data["items"]],
                        rich_spans=rich_list,
                    )
                filename = title + ".docx"
                if _san_ctx is not None:
                    title = _sanitize_text_value(title, _terms)
                    filename = _sanitize_text_value(filename, _terms)
                    verify_office_artifact_clean(payload, suffix=".docx", scanner=_scanner, label=filename)
                artifact = self.artifacts.persist(
                    scope,
                    actor,
                    paths,
                    conn,
                    payload,
                    name=filename,
                )
            result = {
                "artifact_id": artifact["artifact_id"],
                "deviation_revision": body.expected_revision,
                "export_format": export_format,
                "export_style": style,
                "needs_sync_count": needs_sync,
            }
            receipt = self.repo.create_task(
                conn,
                scope,
                actor,
                kind="deviation_export",
                zone_id="deviation:export",
                operation_key=body.operation_key,
                result=result,
            )
            self.overrides.commit(prepared, scope, actor, conn=conn)
            self.repo.remember(
                conn, scope, actor, "deviation.export", body.operation_key, request, receipt, receipt["task_id"]
            )
            return {**receipt, **result}
