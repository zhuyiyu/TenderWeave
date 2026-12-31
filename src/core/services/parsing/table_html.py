"""Sanitized canonical HTML tables, PDF cross-page stitching and DOCX header inheritance."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field, replace
from typing import Any, Sequence

__all__ = [
    "CanonicalHtmlTable",
    "docx_table_to_html",
    "stitch_cross_page_tables",
    "inherit_consecutive_docx_headers",
    "sanitize_table_html",
]

_TAG_RE = re.compile(r"<[^>]+>")
_HEADER_HINT_RE = re.compile(r"(?:序号|名称|型号|参数|指标|要求|说明|备注|配置|数量|品牌|项目|规格|单位|条款|内容)")


@dataclass
class CanonicalHtmlTable:
    headers: tuple[str, ...] = ()
    rows: tuple[tuple[str, ...], ...] = ()
    html: str = ""
    page_no: int = 1
    stitched_pages: tuple[int, ...] = ()
    inherited_header_from: str = ""
    column_widths: tuple[float, ...] = ()
    source_locator: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "headers": list(self.headers),
            "rows": [list(r) for r in self.rows],
            "html": self.html,
            "page_no": self.page_no,
            "stitched_pages": list(self.stitched_pages),
            "inherited_header_from": self.inherited_header_from,
            "column_widths": list(self.column_widths),
            "source_locator": self.source_locator,
            "meta": dict(self.meta),
        }


def _plain(value: Any) -> str:
    text = html.unescape(_TAG_RE.sub("", str(value or "")))
    return text.replace("\x00", "").strip()


def sanitize_table_html(raw: str) -> str:
    """Whitelist-strip any HTML into table/thead/tbody/tr/th/td only."""
    text = str(raw or "")
    text = re.sub(r"(?is)<\s*(script|style|iframe|object|embed)[^>]*>.*?<\s*/\s*\1\s*>", "", text)
    text = re.sub(r"(?is)<\s*(script|style|iframe|object|embed)[^>]*?/?>", "", text)
    allowed = {"table", "thead", "tbody", "tr", "th", "td"}
    tokens: list[str] = []
    pos = 0
    for match in re.finditer(r"<\s*(/?)\s*([A-Za-z0-9]+)([^>]*)>", text):
        tokens.append(html.escape(_plain(text[pos : match.start()]), quote=False))
        closing, name, attrs = match.group(1), match.group(2).lower(), match.group(3)
        if name in allowed:
            if closing:
                tokens.append(f"</{name}>")
            else:
                kept: list[str] = []
                for attr in ("rowspan", "colspan"):
                    m = re.search(rf"\b{attr}\s*=\s*['\"]?([0-9]{{1,3}})['\"]?", attrs, re.I)
                    if m and int(m.group(1)) >= 1:
                        kept.append(f' {attr}="{int(m.group(1))}"')
                tokens.append(f"<{name}{''.join(kept)}>")
        pos = match.end()
    tokens.append(html.escape(_plain(text[pos:]), quote=False))
    return "".join(tokens)


def _cell_text(cell: Any) -> str:
    if isinstance(cell, dict):
        return _plain(cell.get("text") or "")
    return _plain(cell)


def _docx_rows(table: Any) -> tuple[tuple[tuple[str, int, int], ...], ...]:
    """Extract rows as (text, rowspan, colspan) from a docx Table or raw _tbl."""
    tbl = getattr(table, "_tbl", None)
    if tbl is not None:
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        rows: list[list[tuple[str, int, int]]] = []
        grid_rows: list[list[Any]] = []
        for tr in tbl.findall(f"./{ns}tr"):
            row_cells: list[tuple[str, int, int]] = []
            raw_cells: list[Any] = []
            for tc in tr.findall(f"./{ns}tc"):
                texts = [(t.text or "") for t in tc.iter(f"{ns}t")]
                text = _plain("".join(texts))
                tc_pr = tc.find(f"{ns}tcPr")
                span = 1
                vmerge = None
                if tc_pr is not None:
                    gs = tc_pr.find(f"{ns}gridSpan")
                    if gs is not None:
                        try:
                            span = max(1, int(gs.get(f"{ns}val") or "1"))
                        except ValueError:
                            span = 1
                    vm = tc_pr.find(f"{ns}vMerge")
                    if vm is not None:
                        vmerge = vm.get(f"{ns}val") or "continue"
                row_cells.append((text, 1, span))
                raw_cells.append({"text": text, "span": span, "vmerge": vmerge})
            grid_rows.append(raw_cells)
            rows.append(row_cells)
        # Resolve vertical merges by extending rowspan on the starting cell.
        resolved: list[list[tuple[str, int, int]]] = []
        for r_idx, raw_cells in enumerate(grid_rows):
            out_row: list[tuple[str, int, int]] = []
            for c_idx, cell in enumerate(raw_cells):
                if cell.get("vmerge") == "continue":
                    continue
                rowspan = 1
                if cell.get("vmerge") == "restart":
                    for next_row in range(r_idx + 1, len(grid_rows)):
                        nxt = grid_rows[next_row]
                        if c_idx < len(nxt) and nxt[c_idx].get("vmerge") == "continue":
                            rowspan += 1
                        else:
                            break
                out_row.append((str(cell["text"]), rowspan, int(cell["span"])))
            resolved.append(out_row)
        return tuple(tuple(r) for r in resolved)
    rows_out: list[tuple[tuple[str, int, int], ...]] = []
    raw_rows = getattr(table, "rows", table)
    for row in raw_rows:
        cells = []
        if hasattr(row, "cells"):
            for idx, cell in enumerate(row.cells):
                if hasattr(cell, "_tc") and getattr(cell, "_tc", None) is not None:
                    span = 1
                    vm_node = cell._tc.find(".//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}gridSpan")
                    if vm_node is not None:
                        try:
                            span = max(
                                1,
                                int(
                                    vm_node.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val")
                                    or "1"
                                ),
                            )
                        except ValueError:
                            span = 1
                    cells.append((_plain(cell.text), 1, span))
                else:
                    cells.append((_plain(getattr(cell, "text", cell)), 1, 1))
        else:
            for cell in row:
                if isinstance(cell, dict):
                    cells.append((_cell_text(cell), int(cell.get("rowspan") or 1), int(cell.get("colspan") or 1)))
                else:
                    cells.append((_cell_text(cell), 1, 1))
        rows_out.append(tuple(cells))
    return tuple(rows_out)


def docx_table_to_html(table: Any, *, headers: Sequence[str] | None = None, max_cols: int = 64) -> CanonicalHtmlTable:
    """Convert a docx/table row structure into whitelist-safe HTML with merges."""
    raw_rows = _docx_rows(table)
    rows = list(raw_rows)
    if headers is not None and len(rows) >= 1:
        hdr = [(str(x), 1, 1) for x in headers]
        rows = [hdr] + rows
    if not rows:
        return CanonicalHtmlTable()
    header_cells = rows[0]
    header_texts = tuple(_plain(c[0]) for c in header_cells)[:max_cols]
    body_html_rows: list[str] = []
    first = True
    for row in rows:
        html_cells = []
        for text, rowspan, colspan in row[:max_cols]:
            tag = "th" if first else "td"
            attrs = ""
            if rowspan > 1:
                attrs += f' rowspan="{min(100, rowspan)}"'
            if colspan > 1:
                attrs += f' colspan="{min(64, colspan)}"'
            html_cells.append(f"<{tag}{attrs}>{html.escape(_plain(text), quote=False)}</{tag}>")
        body_html_rows.append("<tr>" + "".join(html_cells) + "</tr>")
        first = False
    html_doc = "<table><tbody>" + "".join(body_html_rows) + "</tbody></table>"
    body = tuple(tuple(_plain(c[0]) for c in row) for row in rows[1:])
    return CanonicalHtmlTable(
        headers=header_texts, rows=body, html=sanitize_table_html(html_doc), page_no=1, source_locator=""
    )


def _table_rows_values(table: CanonicalHtmlTable) -> list[tuple[str, ...]]:
    return [tuple(_plain(c) for c in row) for row in table.rows]


def _row_matches(a: Sequence[str], b: Sequence[str]) -> bool:
    if len(a) != len(b) or not a:
        return False
    return all(_plain(x).casefold() == _plain(y).casefold() for x, y in zip(a, b))


def stitch_cross_page_tables(
    tables: Sequence[CanonicalHtmlTable | dict[str, Any]],
    *,
    page_boundary_texts: Sequence[str] | None = None,
    width_tolerance: float = 0.05,
) -> list[CanonicalHtmlTable]:
    """Stitch adjacent-page logical tables when grid/header/continuation matches."""
    normalized: list[CanonicalHtmlTable] = []
    for item in tables:
        if isinstance(item, CanonicalHtmlTable):
            normalized.append(item)
        else:
            data = dict(item)
            normalized.append(
                CanonicalHtmlTable(
                    headers=tuple(data.get("headers") or ()),
                    rows=tuple(tuple(str(c) for c in row) for row in (data.get("rows") or ())),
                    html=str(data.get("html") or ""),
                    page_no=int(data.get("page_no") or 1),
                    stitched_pages=tuple(int(x) for x in (data.get("stitched_pages") or ())),
                    inherited_header_from=str(data.get("inherited_header_from") or ""),
                    column_widths=tuple(float(x) for x in (data.get("column_widths") or ())),
                    source_locator=str(data.get("source_locator") or ""),
                    meta=dict(data.get("meta") or {}),
                )
            )
    if not normalized:
        return []
    result: list[CanonicalHtmlTable] = [normalized[0]]
    for next_table in normalized[1:]:
        prev = result[-1]
        pages_adjacent = next_table.page_no <= prev.page_no + 1
        boundary = ""
        if page_boundary_texts and 0 < next_table.page_no - 1 < len(page_boundary_texts):
            boundary = _plain(page_boundary_texts[next_table.page_no - 2])
        widths_ok = True
        if prev.column_widths and next_table.column_widths:
            if len(prev.column_widths) != len(next_table.column_widths):
                widths_ok = False
            else:
                total_prev = sum(prev.column_widths) or 1.0
                total_next = sum(next_table.column_widths) or 1.0
                widths_ok = all(
                    abs((a / total_prev) - (b / total_next)) <= width_tolerance
                    for a, b in zip(prev.column_widths, next_table.column_widths)
                )
        same_cols = (
            len(prev.headers) == len(next_table.headers) == len(next_table.rows[0])
            if next_table.rows
            else len(prev.headers) == len(next_table.headers)
        )
        header_repeated = bool(next_table.rows and prev.headers and _row_matches(prev.headers, next_table.rows[0]))
        continuation = bool(
            next_table.rows
            and same_cols
            and (
                not next_table.rows[0][0]
                or next_table.rows[0][0].isdigit()
                or next_table.rows[0][0].startswith(("◆", "●"))
            )
        )
        can_stitch = bool(
            pages_adjacent and not boundary and widths_ok and same_cols and (header_repeated or continuation)
        )
        if can_stitch:
            rows = list(prev.rows)
            new_rows = list(next_table.rows[1:] if header_repeated else next_table.rows)
            headers = prev.headers or next_table.headers
            if not prev.headers and next_table.headers:
                headers = next_table.headers
                new_rows = list(next_table.rows[1:]) if header_repeated else list(next_table.rows)
            rows.extend(new_rows)
            pages = tuple(dict.fromkeys((*prev.stitched_pages, prev.page_no, next_table.page_no)))
            stitched = CanonicalHtmlTable(
                headers=headers,
                rows=tuple(rows),
                page_no=prev.page_no,
                stitched_pages=pages,
                inherited_header_from=prev.inherited_header_from,
                column_widths=prev.column_widths or next_table.column_widths,
                source_locator=prev.source_locator,
                meta={**prev.meta, "stitched_pages": list(pages)},
            )
            stitched.html = _render_html(stitched)
            result[-1] = stitched
        else:
            result.append(next_table)
    return result


def _render_html(table: CanonicalHtmlTable) -> str:
    rows_html = []
    if table.headers:
        rows_html.append(
            "<tr>" + "".join(f"<th>{html.escape(_plain(c), quote=False)}</th>" for c in table.headers) + "</tr>"
        )
    for row in table.rows:
        rows_html.append("<tr>" + "".join(f"<td>{html.escape(_plain(c), quote=False)}</td>" for c in row) + "</tr>")
    return sanitize_table_html("<table><tbody>" + "".join(rows_html) + "</tbody></table>")


def _looks_like_header(row: Sequence[str]) -> bool:
    cells = [_plain(c) for c in row]
    if not cells:
        return False
    if cells[0].isdigit():
        return False
    hits = sum(1 for c in cells if _HEADER_HINT_RE.search(c))
    return hits >= max(1, len(cells) // 2)


def inherit_consecutive_docx_headers(blocks: Sequence[Any]) -> list[Any]:
    """Inherit table headers for consecutive DOCX <w:tbl> blocks in same section."""
    out: list[Any] = []
    last_header: tuple[str, ...] = ()
    last_header_from = ""
    last_cols = 0
    last_heading = ""
    for block in blocks:
        kind = getattr(block, "kind", "")
        if kind != "table":
            if kind == "heading":
                last_header = ()
                last_header_from = ""
                last_cols = 0
                last_heading = str(getattr(block, "text", ""))
            out.append(block)
            continue
        headers = tuple(str(x) for x in getattr(block, "headers", ()) or ())
        rows = tuple(getattr(block, "rows", ()) or ())
        cols = len(headers) or (len(rows[0][2]) if rows and len(rows[0]) > 2 else 0)
        if last_header and cols == last_cols:
            first_row = tuple(str(x) for x in (rows[0][2] if rows and len(rows[0]) > 2 else ())) if rows else ()
            if not headers or (not _looks_like_header(headers) and first_row and not _looks_like_header(first_row)):
                new_rows = rows
                if headers and first_row:
                    new_rows = ((0, f"表格{getattr(block, 'table_index', 0)}!行1", headers),) + rows
                elif first_row and not headers:
                    new_rows = rows
                block = replace(
                    block,
                    headers=last_header,
                    header_locator=last_header_from,
                    inherited_header_from=last_header_from,
                    heading_path=str(getattr(block, "heading_path", "") or last_heading),
                    rows=new_rows,
                )
                out.append(block)
                continue
        if headers and _looks_like_header(headers):
            last_header = headers
            last_header_from = str(getattr(block, "header_locator", "") or getattr(block, "locator", ""))
            last_cols = len(headers)
        out.append(block)
    return out
