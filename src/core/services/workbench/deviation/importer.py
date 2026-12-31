from __future__ import annotations

import os
from typing import Any
from core.errors import InvalidInputError, NotFoundError
from core.models import ActorContext, Scope
from .risk import _DeviationBase, _import_column_roles

class _DeviationImportMixin(_DeviationBase):
    def import_targets(
        self,
        scope: Scope,
        actor: ActorContext,
        import_id: str,
        *,
        q: str = "",
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            row = conn.execute(
                "SELECT domain FROM deviation_imports WHERE project_id=? AND lot_id=? AND import_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, import_id),
            ).fetchone()
            if row is None:
                raise NotFoundError("导入批次不存在", field="import_id")
            domain = row["domain"] or "technical"
            text = q.strip().lower()
            offset = int(cursor) if cursor and cursor.isdigit() else 0
            items = []
            for current in conn.execute(
                "SELECT c.row_id,c.current_revision,h.req_id,r.title,r.clause_label FROM deviation_current c "
                "JOIN deviation_rows_v11 h ON h.project_id=c.project_id AND h.lot_id=c.lot_id "
                "AND h.row_id=c.row_id AND h.revision=c.current_revision "
                "LEFT JOIN v11_requirements r ON r.project_id=h.project_id AND r.lot_id=h.lot_id "
                "AND r.req_id=h.req_id AND r.revision=h.requirement_revision "
                "WHERE c.project_id=? AND c.lot_id=? AND c.is_deleted=0 AND c.domain=? "
                "AND (?='' OR instr(lower(COALESCE(r.title,'')), lower(?)) > 0 OR instr(lower(COALESCE(r.clause_label,'')), lower(?)) > 0 OR instr(lower(COALESCE(h.response_text,'')), lower(?)) > 0) "
                "ORDER BY c.display_order,c.row_id LIMIT ? OFFSET ?",
                (scope.project_id, scope.lot_id, domain, text, text, text, text, limit + 1, offset),
            ):
                items.append(
                    {
                        "row_id": current["row_id"],
                        "revision": int(current["current_revision"]),
                        "display_no": None,
                        "section_path": current["clause_label"] or "",
                        "title": current["title"] or "",
                    }
                )
            has_more = len(items) > limit
            items = items[:limit]
            return {"items": items, "next_cursor": str(offset + limit) if has_more else None}

    @staticmethod
    def _scan_member_dtd(archive, info) -> None:
        overlap = 256 * 1024
        carry = b""
        with archive.open(info) as member:
            while True:
                chunk = member.read(256 * 1024)
                if not chunk:
                    break
                window = (carry + chunk).upper()
                if b"<!DOCTYPE" in window or b"<!ENTITY" in window:
                    raise InvalidInputError("OOXML 包含不允许的 DTD/实体声明", field="file")
                carry = window[-overlap:]

    @staticmethod
    def _scan_shared_strings(archive, info) -> None:
        import xml.parsers.expat as expat

        limit = 16 * 1024 * 1024
        if info.file_size > limit:
            raise InvalidInputError("Excel 共享字符串成员超过 16 MiB 解压上限", field="file")
        parser: Any = expat.ParserCreate()
        depth = 0
        text_depth = 0
        text_length = 0
        string_length = 0

        def fail(_name=None):
            raise InvalidInputError("Excel 共享字符串 XML 结构无效", field="file")

        def start(name, _attrs):
            nonlocal depth, text_depth, text_length
            depth += 1
            if depth > 32:
                raise InvalidInputError("Excel 共享字符串 XML 嵌套过深", field="file")
            local = str(name).rsplit("}", 1)[-1].rsplit(":", 1)[-1]
            if local == "t":
                text_depth += 1
                text_length = 0

        def end(name):
            nonlocal depth, text_depth, string_length
            local = str(name).rsplit("}", 1)[-1].rsplit(":", 1)[-1]
            if local == "t":
                if text_length > 4000:
                    raise InvalidInputError("Excel 共享字符串超过 4000 字安全上限", field="file")
                text_depth = max(0, text_depth - 1)
            if local == "si":
                if string_length > 4000:
                    raise InvalidInputError("Excel 共享字符串超过 4000 字安全上限", field="file")
                string_length = 0
            depth = max(0, depth - 1)

        def chars(data):
            nonlocal text_length, string_length
            if text_depth:
                text_length += len(data)
                string_length += len(data)
                if text_length > 4000 or string_length > 4000:
                    raise InvalidInputError("Excel 共享字符串超过 4000 字安全上限", field="file")

        parser.StartElementHandler = start
        parser.EndElementHandler = end
        parser.CharacterDataHandler = chars
        parser.StartDoctypeDeclHandler = fail
        parser.EntityDeclHandler = fail
        try:
            with archive.open(info) as member:
                while True:
                    chunk = member.read(64 * 1024)
                    if not chunk:
                        break
                    parser.Parse(chunk, False)
            parser.Parse(b"", True)
        except InvalidInputError:
            raise
        except (expat.ExpatError, ValueError, OSError) as exc:
            raise InvalidInputError("Excel 共享字符串 XML 结构无效", field="file") from exc

    @staticmethod
    def _check_ooxml_archive(data: bytes, *, document_xml_limit: int | None = None) -> None:
        import io as _io
        import zipfile

        max_expanded = 128 * 1024 * 1024
        try:
            with zipfile.ZipFile(_io.BytesIO(data)) as archive:
                infos = archive.infolist()
                if len(infos) > 2000:
                    raise InvalidInputError("OOXML 文件成员数量超过安全上限", field="file")
                total = sum(max(0, info.file_size) for info in infos)
                if total > max_expanded or any(info.file_size > max_expanded for info in infos):
                    raise InvalidInputError("OOXML 解压后体积超过 128 MiB 安全上限", field="file")
                for info in infos:
                    if info.compress_size and info.file_size / max(1, info.compress_size) > 1000:
                        raise InvalidInputError("OOXML 压缩比异常，已拒绝解压", field="file")
                for info in infos:
                    filename = info.filename.lower()
                    if (
                        document_xml_limit is not None
                        and filename == "word/document.xml"
                        and info.file_size > document_xml_limit
                    ):
                        raise InvalidInputError("DOCX 正文 XML 超过 16 MiB 安全上限", field="file")
                    if not filename.endswith((".xml", ".rels")):
                        continue
                    if filename.endswith("sharedstrings.xml") and info.file_size > 16 * 1024 * 1024:
                        raise InvalidInputError("Excel 共享字符串成员超过 16 MiB 解压上限", field="file")
                    _DeviationImportMixin._scan_member_dtd(archive, info)
                    if filename.endswith("sharedstrings.xml"):
                        _DeviationImportMixin._scan_shared_strings(archive, info)
        except InvalidInputError:
            raise
        except zipfile.BadZipFile as exc:
            raise InvalidInputError("OOXML 文件不是有效压缩包", field="file") from exc
        except Exception as exc:
            raise InvalidInputError("OOXML 文件结构无效或无法安全读取", field="file") from exc

    @staticmethod
    def _check_xlsx_archive(data: bytes) -> None:
        _DeviationImportMixin._check_ooxml_archive(data)

    def _import_rows(self, filename: str, data: bytes) -> tuple[list[dict[str, Any]], str | None]:
        text = ""
        rows: list[dict[str, Any]] = []
        next_index = 0

        def append_table(
            values: list[list[str]], *, sheet_name: str | None, table_index: int, structure_valid: bool = True
        ) -> None:
            nonlocal next_index
            from openpyxl.utils import get_column_letter

            if any(len(cell) > 4000 for cells in values for cell in cells):
                raise InvalidInputError("导入表格单元格文本超过 4000 字安全上限", field="file")
            headers = [
                (index, *_import_column_roles(cells, allow_partial_header=True)) for index, cells in enumerate(values)
            ]
            pair_headers = [item for item in headers if item[1] is not None and item[2] is not None]
            partial_headers = [item for item in headers if item[3] and item[1] is None and item[2] is None]
            if structure_valid and len(pair_headers) == 1:
                header_index, requirement_col, response_col, _ = pair_headers[0]
            elif structure_valid and not pair_headers and len(partial_headers) == 1:
                header_index, requirement_col, response_col = partial_headers[0][0], None, None
            else:
                header_index, requirement_col, response_col = None, None, None
            for index, cells in enumerate(values):
                next_index += 1
                physical_row = index + 1
                if index == header_index or not any(cell.strip() for cell in cells):
                    continue
                col_count = max(1, len(cells))
                if col_count > 16384:
                    raise InvalidInputError("导入表格列数超过安全上限", field="file")
                locator = {
                    "source_ref": None,
                    "sheet_name": sheet_name,
                    "table_index": table_index,
                    "row": physical_row,
                    "cell_range": f"A{physical_row}:{get_column_letter(col_count)}{physical_row}",
                }
                rows.append(
                    {
                        "vendor_row_index": next_index,
                        "cells": cells,
                        "locator": locator,
                        "text": " | ".join(cells),
                        "requirement_col": requirement_col,
                        "response_col": response_col,
                    }
                )

        if filename.lower().endswith(".xlsx"):
            self._check_xlsx_archive(data)
            try:
                from openpyxl import load_workbook
                import io as _io

                workbook = load_workbook(_io.BytesIO(data), read_only=True, data_only=True)
                sheets = [
                    (
                        sheet.title,
                        [
                            [("" if cell is None else str(cell)) for cell in row]
                            for row in sheet.iter_rows(values_only=True)
                        ],
                    )
                    for sheet in workbook.worksheets
                ]
                workbook.close()
            except InvalidInputError:
                raise
            except Exception as exc:
                raise InvalidInputError("Excel 文件结构无效或无法安全读取", field="file") from exc
            for table_index, (sheet_name, values) in enumerate(sheets, 1):
                append_table(values, sheet_name=sheet_name, table_index=table_index)
            return rows, sheets[0][0] if len(sheets) == 1 else None
        if filename.lower().endswith((".docx", ".docm")):
            MAX_DOCX_GRID_COLS = 64
            MAX_DOCX_ROW_CELLS = 64
            MAX_DOCX_TABLE_CELLS = 20_000
            self._check_ooxml_archive(data, document_xml_limit=16 * 1024 * 1024)
            # Fail fast BEFORE spawning the isolated parser subprocess if XML grid attrs exceed bounds.
            try:
                import io as _io
                import zipfile as _zf
                from defusedxml.ElementTree import fromstring as _safe_fromstring
                from docx.oxml.ns import qn as _wqn

                with _zf.ZipFile(_io.BytesIO(data)) as _zarch:
                    if "word/document.xml" in _zarch.namelist():
                        _root = _safe_fromstring(_zarch.read("word/document.xml"))
                        _val_attr = _wqn("w:val")
                        for _tbl in _root.iter(_wqn("w:tbl")):
                            _tbl_grid = _tbl.find(_wqn("w:tblGrid"))
                            if _tbl_grid is not None and len(_tbl_grid.findall(_wqn("w:gridCol"))) > MAX_DOCX_GRID_COLS:
                                raise InvalidInputError("DOCX 表格列结构超出安全上限", field="file")
                            _tbl_total = 0
                            for _tr in _tbl.findall(_wqn("w:tr")):
                                _tcs = _tr.findall(_wqn("w:tc"))
                                if len(_tcs) > MAX_DOCX_ROW_CELLS:
                                    raise InvalidInputError("DOCX 表格单行列数超出安全上限", field="file")
                                _trPr = _tr.find(_wqn("w:trPr"))
                                _gb = _trPr.find(_wqn("w:gridBefore")) if _trPr is not None else None
                                _ga = _trPr.find(_wqn("w:gridAfter")) if _trPr is not None else None
                                _row_extra = 0
                                for _elem in (_gb, _ga):
                                    _raw_attr = _elem.get(_val_attr) if _elem is not None else None
                                    if _raw_attr:
                                        _v = int(_raw_attr)
                                        if _v > MAX_DOCX_GRID_COLS:
                                            raise InvalidInputError("DOCX 表格列结构超出安全上限", field="file")
                                        _row_extra += max(0, _v)
                                for _tc in _tcs:
                                    _tcPr = _tc.find(_wqn("w:tcPr"))
                                    _gs = _tcPr.find(_wqn("w:gridSpan")) if _tcPr is not None else None
                                    _raw_span = _gs.get(_val_attr) if _gs is not None else None
                                    if _raw_span:
                                        _sv = int(_raw_span)
                                        if _sv > MAX_DOCX_GRID_COLS:
                                            raise InvalidInputError("DOCX 表格列结构超出安全上限", field="file")
                                        _row_extra += max(0, _sv - 1)
                                if len(_tcs) + _row_extra > MAX_DOCX_ROW_CELLS:
                                    raise InvalidInputError("DOCX 表格单行列数超出安全上限", field="file")
                                _tbl_total += len(_tcs) + _row_extra
                                if _tbl_total > MAX_DOCX_TABLE_CELLS:
                                    raise InvalidInputError("DOCX 表格单元格总数超出安全上限", field="file")
            except InvalidInputError:
                raise
            except (ValueError, TypeError, OverflowError, Exception):
                pass
            try:
                parsed = self.core.parser.parse(filename, data, isolate=True, sanitize_active_content=True)
            except InvalidInputError:
                raise
            except Exception as exc:
                raise InvalidInputError("DOCX 导入文件无法安全读取", field="file") from exc
            if any(issue.blocking for issue in parsed.issues):
                raise InvalidInputError("导入文件无法安全读取", field="file")
            from docx import Document
            from docx.oxml.ns import qn
            import io as _io

            try:
                clean, _removed = self.core.parser.sanitize_word_ooxml(data)
                document = Document(_io.BytesIO(clean))
            except (ValueError, OSError) as exc:
                raise InvalidInputError("DOCX 导入文件无法安全读取", field="file") from exc

            def parse_grid_attr(elem: Any, default: int) -> tuple[int, bool]:
                if elem is None:
                    return default, True
                raw_val = elem.get(qn("w:val"))
                if raw_val is None or raw_val == "":
                    return default, True
                try:
                    parsed_int = int(raw_val)
                except (TypeError, ValueError, OverflowError):
                    return default, False
                if parsed_int > MAX_DOCX_GRID_COLS:
                    raise InvalidInputError("DOCX 表格列结构超出安全上限", field="file")
                if parsed_int < 0:
                    return default, False
                return parsed_int, True

            for table_index, table in enumerate(document.tables, 1):
                tbl = table._tbl
                tbl_grid = tbl.find(qn("w:tblGrid"))
                grid_cols = len(tbl_grid.findall(qn("w:gridCol"))) if tbl_grid is not None else 0
                if grid_cols > MAX_DOCX_GRID_COLS:
                    raise InvalidInputError("DOCX 表格列结构超出安全上限", field="file")
                values: list[list[str]] = []
                structure_valid = True
                row_widths: list[int] = []
                total_cells = 0
                for row in table.rows:
                    tr = row._tr
                    trPr = tr.find(qn("w:trPr"))
                    grid_before = 0
                    grid_after = 0
                    row_expand_valid = True
                    if trPr is not None:
                        gb = trPr.find(qn("w:gridBefore"))
                        ga = trPr.find(qn("w:gridAfter"))
                        grid_before, ok_gb = parse_grid_attr(gb, 0)
                        grid_after, ok_ga = parse_grid_attr(ga, 0)
                        if not ok_gb or not ok_ga:
                            row_expand_valid = False
                    tcs = tr.findall(qn("w:tc"))
                    if len(tcs) > MAX_DOCX_ROW_CELLS:
                        raise InvalidInputError("DOCX 表格单行列数超出安全上限", field="file")
                    tc_entries: list[tuple[str, int]] = []
                    projected_width = grid_before + grid_after
                    for tc in tcs:
                        tcPr = tc.find(qn("w:tcPr"))
                        grid_span = 1
                        if tcPr is not None:
                            if tcPr.find(qn("w:vMerge")) is not None:
                                row_expand_valid = False
                            gs = tcPr.find(qn("w:gridSpan"))
                            grid_span, ok_gs = parse_grid_attr(gs, 1)
                            if not ok_gs or grid_span != 1:
                                row_expand_valid = False
                        projected_width += max(1, grid_span)
                        cell_text = "\n".join(
                            "".join(t.text or "" for t in p.iterfind(f".//{qn('w:t')}")) for p in tc.findall(qn("w:p"))
                        )
                        tc_entries.append((cell_text, grid_span))
                    if not row_expand_valid:
                        structure_valid = False
                    if projected_width > MAX_DOCX_ROW_CELLS:
                        raise InvalidInputError("DOCX 表格单行列数超出安全上限", field="file")
                    if row_expand_valid and structure_valid:
                        row_cells: list[str] = [""] * grid_before
                        for cell_text, _grid_span in tc_entries:
                            row_cells.append(cell_text)
                        row_cells.extend([""] * grid_after)
                    else:
                        row_cells = [cell_text for cell_text, _ in tc_entries]
                    total_cells += len(row_cells)
                    if total_cells > MAX_DOCX_TABLE_CELLS:
                        raise InvalidInputError("DOCX 表格单元格总数超出安全上限", field="file")
                    values.append(row_cells)
                    row_widths.append(len(row_cells))
                expected_cols = grid_cols or (max(row_widths) if row_widths else 0)
                if expected_cols > MAX_DOCX_ROW_CELLS:
                    raise InvalidInputError("DOCX 表格列结构超出安全上限", field="file")
                if expected_cols and any(width != expected_cols for width in row_widths):
                    structure_valid = False
                if structure_valid and expected_cols:
                    if len(values) * expected_cols > MAX_DOCX_TABLE_CELLS:
                        raise InvalidInputError("DOCX 表格单元格总数超出安全上限", field="file")
                    values = [cells + [""] * max(0, expected_cols - len(cells)) for cells in values]
                append_table(values, sheet_name=None, table_index=table_index, structure_valid=structure_valid)
            if rows:
                return rows, None
            text = "\n".join(unit.raw_text for unit in parsed.units)
        else:
            text = data.decode("utf-8", errors="ignore")
        lines = [line.strip() for line in text.splitlines() if "|" in line or "\t" in line]
        for index, line in enumerate(lines, start=1):
            cells = [cell.strip() for cell in (line.split("|") if "|" in line else line.split("\t"))]
            if any(len(cell) > 4000 for cell in cells):
                raise InvalidInputError("导入表格单元格文本超过 4000 字安全上限", field="file")
            rows.append(
                {
                    "vendor_row_index": index,
                    "cells": cells,
                    "locator": {
                        "source_ref": None,
                        "sheet_name": None,
                        "table_index": None,
                        "row": index,
                        "cell_range": None,
                    },
                    "text": line,
                }
            )
        return rows, None

    def import_batch(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        filename: str,
        data: bytes,
        expected_deviation_revision: int,
        operation_key: str,
        allow_rule_fallback: bool = False,
        domain: str = "technical",
    ) -> dict[str, Any]:
        staged: list[tuple[Any, str]] = []
        try:
            return self._import_batch_impl(
                scope,
                actor,
                filename=filename,
                data=data,
                expected_deviation_revision=expected_deviation_revision,
                operation_key=operation_key,
                allow_rule_fallback=allow_rule_fallback,
                domain=domain,
                staged=staged,
            )
        except BaseException:
            from core.storage.worldirs import open_work_lot_fds

            for paths, name in staged:
                try:
                    # A commit may have succeeded before an acknowledgement or
                    # connection-close failure.  Never remove its live source.
                    with self.repo.open(scope, actor) as (_, check_conn, _repo):
                        committed = check_conn.execute(
                            "SELECT 1 FROM sources WHERE project_id=? AND lot_id=? AND relative_path=?",
                            (scope.project_id, scope.lot_id, f"02_work/{name}"),
                        ).fetchone()
                    if committed is not None:
                        continue
                    with open_work_lot_fds(paths, scope.lot_id) as (_, lot_fd):
                        os.unlink(name, dir_fd=lot_fd)
                except FileNotFoundError:
                    pass
                except Exception:
                    # If commit state or cleanup cannot be verified, preserve
                    # the file for recovery instead of risking live data.
                    import logging

                    logging.getLogger(__name__).warning("deviation import staged file cleanup failed")
            raise
