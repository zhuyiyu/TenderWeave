"""BiddingChunker: structure-preserving chunking for bidding procurement and response docs."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from typing import Any

from core.rag.lexical import term_frequencies
from core.rag.types import (
    CHUNKER_VERSION,
    DEFAULT_CHUNK_OVERLAP_PERCENT,
    DEFAULT_CHUNK_TARGET_CHARS,
    MAX_CHUNK_OVERLAP_PERCENT,
    MAX_CHUNK_TARGET_CHARS,
    MIN_CHUNK_OVERLAP_PERCENT,
    MIN_CHUNK_TARGET_CHARS,
    ChunkRecord,
)
from core.services.parser_projection import StructuredBlock
from core.storage.text import normalize_for_match

_SHORT_HEADING_MAX = 120
_ATOMIC_PATTERN = re.compile(
    r"(?:第[0-9一二三四五六七八九十百千万]+[条款项]|(?<!\d)\d+(?:\.\d+){1,3}(?!\d)|"
    r"必须|不得|废标|实质性|★|▲|万元|%|mm|cm|kw|kva|mpa|hz|mbps|gbps|db|℃)",
    re.I,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；\n])|(?<=\|\s)")


def _make_chunk_id(
    project_id: str,
    lot_id: str,
    source_doc_id: str,
    source_sha256: str,
    chunker_version: str,
    ordinal: int,
    *,
    generation_id: str = "",
    is_ocr_confirmed: bool = False,
    ocr_revision: int | None = None,
    page_or_section: str = "",
) -> str:
    ocr_tag = f"ocr:{ocr_revision}" if is_ocr_confirmed else "src"
    seed = (
        f"{project_id}|{lot_id}|{generation_id}|{source_doc_id}|{source_sha256}|"
        f"{chunker_version}|{ocr_tag}|{page_or_section}|{ordinal}"
    )
    return f"CHK-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:24]}"


def _is_atomic(text: str) -> bool:
    return bool(_ATOMIC_PATTERN.search(text))


def _split_oversized_text(text: str, hard_max: int) -> list[str]:
    """Split text exceeding hard_max along sentence/field boundaries, never dropping content."""
    if len(text) <= hard_max:
        return [text]
    segments = [seg for seg in _SENTENCE_SPLIT_RE.split(text) if seg]
    if len(segments) <= 1:
        return [text[i : i + hard_max] for i in range(0, len(text), hard_max)]
    parts: list[str] = []
    buf = ""
    for seg in segments:
        if len(seg) > hard_max:
            if buf:
                parts.append(buf)
                buf = ""
            parts.extend(seg[i : i + hard_max] for i in range(0, len(seg), hard_max))
            continue
        if buf and len(buf) + len(seg) > hard_max:
            parts.append(buf)
            buf = seg
        else:
            buf += seg
    if buf:
        parts.append(buf)
    return parts


class BiddingChunker:
    """Paragraph/table/heading-aware chunker respecting hard R3 bounds and dual anchors."""

    def __init__(
        self,
        *,
        chunk_target_chars: int = DEFAULT_CHUNK_TARGET_CHARS,
        chunk_overlap_percent: int = DEFAULT_CHUNK_OVERLAP_PERCENT,
        chunker_version: str = CHUNKER_VERSION,
    ) -> None:
        self.chunk_target_chars = max(
            MIN_CHUNK_TARGET_CHARS, min(int(chunk_target_chars), MAX_CHUNK_TARGET_CHARS)
        )
        self.chunk_overlap_percent = max(
            MIN_CHUNK_OVERLAP_PERCENT, min(int(chunk_overlap_percent), MAX_CHUNK_OVERLAP_PERCENT)
        )
        self.hard_max_chars = MAX_CHUNK_TARGET_CHARS
        self.chunker_version = chunker_version

    def _overlap_chars(self) -> int:
        return int(self.chunk_target_chars * (self.chunk_overlap_percent / 100.0))

    def chunk_blocks(
        self,
        *,
        project_id: str,
        lot_id: str,
        source_doc_id: str,
        source_version: int,
        source_kind: str,
        source_sha256: str,
        blocks: Sequence[StructuredBlock],
        is_ocr_confirmed: bool = False,
        ocr_revision: int | None = None,
        generation_id: str = "",
    ) -> tuple[list[ChunkRecord], dict[str, dict[str, int]]]:
        chunks: list[ChunkRecord] = []
        term_map: dict[str, dict[str, int]] = {}
        heading_stack: list[tuple[int, str]] = []
        pending_headings: list[tuple[str, str]] = []  # (locator, text)
        para_buf: list[tuple[str, str, tuple[int, ...], bool]] = []  # (locator, text, unit_ids, missing)
        para_len = 0
        prev_tail = ""
        ordinal = 0

        def current_heading_path() -> str:
            return " > ".join(title for _, title in heading_stack)

        def emit(
            *,
            chunk_kind: str,
            page_or_section: str,
            raw_text: str,
            heading_path: str,
            header_anchor: dict[str, Any] | None = None,
            row_anchor: dict[str, Any] | None = None,
            unit_ids: Sequence[int] = (),
        ) -> None:
            nonlocal ordinal
            body = raw_text.strip()
            if not body:
                return
            ordinal += 1
            cid = _make_chunk_id(
                project_id,
                lot_id,
                source_doc_id,
                source_sha256,
                self.chunker_version,
                ordinal,
                generation_id=generation_id,
                is_ocr_confirmed=is_ocr_confirmed,
                ocr_revision=ocr_revision,
                page_or_section=page_or_section,
            )
            raw_for_lex = f"{heading_path} {body}" if heading_path else body
            search_text = normalize_for_match(raw_for_lex)
            freqs = term_frequencies(raw_for_lex)
            record = ChunkRecord(
                chunk_id=cid,
                source_doc_id=source_doc_id,
                source_version=source_version,
                source_kind=source_kind,
                source_sha256=source_sha256,
                chunker_version=self.chunker_version,
                ordinal=ordinal,
                chunk_kind="ocr_confirmed" if is_ocr_confirmed else chunk_kind,
                heading_path=heading_path,
                page_or_section=page_or_section,
                raw_text=body,
                search_text=search_text,
                header_anchor=header_anchor or {},
                row_anchor=row_anchor or {},
                unit_ids=list(dict.fromkeys(int(u) for u in unit_ids)),
                is_ocr_confirmed=is_ocr_confirmed,
                ocr_revision=ocr_revision,
                token_count=sum(freqs.values()),
            )
            chunks.append(record)
            term_map[cid] = freqs

        def flush_paragraphs(*, carry_overlap: bool) -> None:
            nonlocal para_buf, para_len, prev_tail, pending_headings
            if not para_buf:
                return
            hpath = current_heading_path()
            merged_hdrs = list(pending_headings)
            pending_headings = []
            parts: list[str] = []
            if prev_tail:
                parts.append(prev_tail)
            for _, h_text in merged_hdrs:
                parts.append(h_text)
            locators: list[str] = []
            uids: list[int] = []
            any_missing = False
            for loc, text, unit_ids, missing in para_buf:
                parts.append(text)
                locators.append(loc)
                uids.extend(unit_ids)
                any_missing = any_missing or missing
            combined = "\n".join(parts)
            chunk_kind = "legacy_unit" if any_missing else ("heading_merged" if merged_hdrs else "paragraph")
            base_anchor: dict[str, Any] = {
                "locators": locators,
                "merged_headings": [{"locator": l, "text": t} for l, t in merged_hdrs],
            }
            if any_missing:
                base_anchor["structure_missing"] = True
            for split_idx, piece in enumerate(_split_oversized_text(combined, self.hard_max_chars), start=1):
                anchor = dict(base_anchor)
                if split_idx > 1:
                    anchor["split_part"] = split_idx
                emit(
                    chunk_kind=chunk_kind,
                    page_or_section=locators[0],
                    raw_text=piece,
                    heading_path=hpath,
                    row_anchor=anchor,
                    unit_ids=uids,
                )
            overlap = self._overlap_chars()
            if carry_overlap and overlap > 0:
                tail_src = "\n".join(text for _, text, _, _ in para_buf)
                prev_tail = tail_src[-overlap:].strip()
            else:
                prev_tail = ""
            para_buf = []
            para_len = 0

        for block in blocks:
            if block.kind == "heading":
                flush_paragraphs(carry_overlap=False)
                level = max(1, block.heading_level)
                heading_stack = [(lvl, title) for lvl, title in heading_stack if lvl < level]
                heading_stack.append((level, block.text))
                if len(block.text) < _SHORT_HEADING_MAX:
                    pending_headings.append((block.locator, block.text))
                else:
                    emit(
                        chunk_kind="paragraph",
                        page_or_section=block.locator,
                        raw_text=block.text,
                        heading_path=current_heading_path(),
                        row_anchor={"locators": [block.locator]},
                        unit_ids=block.unit_ids,
                    )
                continue

            if block.kind == "table":
                flush_paragraphs(carry_overlap=False)
                hpath = current_heading_path()
                header_line = " | ".join(block.headers) if block.headers else ""
                header_prefix = ""
                if pending_headings:
                    header_prefix = "\n".join(t for _, t in pending_headings) + "\n"
                merged_hdrs = list(pending_headings)
                pending_headings = []
                header_anchor = {
                    "table_locator": block.locator,
                    "sheet_name": block.sheet_name,
                    "header_locator": block.header_locator,
                    "headers": list(block.headers),
                }
                row_group: list[tuple[int, str, str]] = []
                base_overhead = len(header_prefix) + (len(header_line) + 1 if header_line else 0)
                group_len = base_overhead

                def flush_table_group() -> None:
                    nonlocal row_group, group_len
                    if not row_group:
                        return
                    body_lines = ([header_line] if header_line else []) + [line for _, _, line in row_group]
                    raw_tbl = header_prefix + "\n".join(body_lines)
                    row_anchor = {
                        "table_locator": block.locator,
                        "start_row": row_group[0][0],
                        "end_row": row_group[-1][0],
                        "row_locators": [loc for _, loc, _ in row_group],
                        "merged_headings": [{"locator": l, "text": t} for l, t in merged_hdrs],
                    }
                    kind = "table_row" if len(row_group) == 1 else "table_group"
                    for split_idx, piece in enumerate(_split_oversized_text(raw_tbl, self.hard_max_chars), start=1):
                        ra = dict(row_anchor)
                        if split_idx > 1:
                            ra["split_part"] = split_idx
                        emit(
                            chunk_kind=kind,
                            page_or_section=row_group[0][1],
                            raw_text=piece,
                            heading_path=hpath,
                            header_anchor=header_anchor,
                            row_anchor=ra,
                            unit_ids=block.unit_ids,
                        )
                    row_group = []
                    group_len = base_overhead

                for row_no, row_loc, cells in block.rows:
                    row_line = " | ".join(cells)
                    if row_group and group_len + len(row_line) + 1 > self.chunk_target_chars:
                        flush_table_group()
                    row_group.append((row_no, row_loc, row_line))
                    group_len += len(row_line) + 1
                flush_table_group()
                prev_tail = ""
                continue

            # Paragraph, PDF page, or legacy unit.
            text = block.text.strip()
            if not text:
                continue
            atomic = _is_atomic(text)
            projected = para_len + len(text) + (1 if para_buf else 0)
            if para_buf and projected > self.chunk_target_chars:
                if atomic and len(text) <= self.hard_max_chars:
                    flush_paragraphs(carry_overlap=True)
                elif not atomic or projected > self.hard_max_chars:
                    flush_paragraphs(carry_overlap=True)
            para_buf.append((block.locator, text, block.unit_ids, block.structure_missing))
            para_len += len(text) + 1
            if para_len >= self.chunk_target_chars:
                flush_paragraphs(carry_overlap=True)

        flush_paragraphs(carry_overlap=False)
        if pending_headings:
            hpath = current_heading_path()
            for loc, text in pending_headings:
                emit(
                    chunk_kind="paragraph",
                    page_or_section=loc,
                    raw_text=text,
                    heading_path=hpath,
                    row_anchor={"locators": [loc]},
                )
        return chunks, term_map
