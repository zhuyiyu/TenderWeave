"""Companion PDF+DOCX calibration helpers (dedup + vMerge/★/continuation recovery)."""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from typing import Any

from core.services.parsing.table_html import _docx_rows


@dataclass
class CompanionCalibrationResult:
    deduplicated: bool = False
    merged_units: list[Any] | None = None
    vmerge_cells: list[dict[str, Any]] | None = None
    recovered_marks: list[str] | None = None
    warnings: list[dict[str, Any]] | None = None


def _norm(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", str(text or "")).casefold()


def text_3gram_jaccard(left: str, right: str) -> float:
    a, b = _norm(left), _norm(right)
    if not a or not b:
        return 0.0
    if len(a) < 3 or len(b) < 3:
        return 1.0 if a == b else 0.0
    ga = {a[i : i + 3] for i in range(len(a) - 2)}
    gb = {b[i : i + 3] for i in range(len(b) - 2)}
    return len(ga & gb) / max(1, len(ga | gb))


def _is_companion_kind(source: dict[str, Any], ext: str) -> bool:
    kind = str(source.get("kind") or "").strip().lower()
    filename = str(source.get("filename") or "").strip().lower()
    return kind == ext or kind.endswith(f".{ext}") or filename.endswith(f".{ext}")


def detect_companion_pairs(sources: list[dict[str, Any]], *, threshold: float = 0.78) -> list[dict[str, Any]]:
    pairs: list[dict[str, Any]] = []
    pdfs = [s for s in sources if _is_companion_kind(s, "pdf")]
    docxs = [s for s in sources if _is_companion_kind(s, "docx")]
    for pdf in pdfs:
        for docx in docxs:
            if pdf.get("companion_source_doc_id") == docx.get("source_doc_id"):
                score = 1.0
            else:
                score = text_3gram_jaccard(str(pdf.get("text") or ""), str(docx.get("text") or ""))
            if score >= threshold:
                pairs.append(
                    {
                        "pdf_source_doc_id": pdf.get("source_doc_id"),
                        "docx_source_doc_id": docx.get("source_doc_id"),
                        "jaccard": round(score, 4),
                        "deduplicate": True,
                    }
                )
    return pairs


def extract_docx_vmerge(docx_data: bytes) -> list[dict[str, Any]]:
    with zipfile.ZipFile(io.BytesIO(docx_data)):
        from docx import Document

        doc = Document(io.BytesIO(docx_data))
        cells: list[dict[str, Any]] = []
        for t_idx, table in enumerate(doc.tables, start=1):
            rows = _docx_rows(table)
            for r_idx, row in enumerate(rows, start=1):
                col = 0
                for text, rowspan, colspan in row:
                    if rowspan > 1 or colspan > 1:
                        cells.append(
                            {
                                "table_index": t_idx,
                                "row": r_idx,
                                "col": col,
                                "text": text,
                                "rowspan": rowspan,
                                "colspan": colspan,
                            }
                        )
                    col += colspan
    return cells


def companion_marks(primary_text: str, docx_text: str) -> list[str]:
    recovered = []
    for sym in ("★", "▲", "#"):
        if primary_text.count(sym) < docx_text.count(sym):
            recovered.append(sym)
    return recovered


def calibrate_companion_units(
    primary_units: list[Any], companion_data: bytes, *, primary_text: str = ""
) -> CompanionCalibrationResult:
    docx_text = ""
    try:
        with zipfile.ZipFile(io.BytesIO(companion_data)) as archive:
            xml = archive.read("word/document.xml").decode("utf-8", "ignore")
        texts = re.findall(r"<w:t\b[^>]*>(.*?)</w:t>", xml, re.S)
        docx_text = "".join(texts)
    except Exception:
        docx_text = ""
    merged = list(primary_units)
    warnings: list[dict[str, Any]] = []
    recovered = companion_marks(primary_text or "", docx_text)
    for sym in recovered:
        for unit in merged:
            raw = str(getattr(unit, "raw_text", "") or "")
            if sym not in raw and docx_text:
                for sentence in re.split(r"[。；;\n]", docx_text):
                    if sym in sentence and _norm(sentence[:20]) and _norm(sentence[:20]) in _norm(raw):
                        try:
                            unit.raw_text = f"{sym} {raw}"
                        except Exception:
                            pass
                        break
    if primary_text and docx_text and text_3gram_jaccard(primary_text, docx_text) >= 0.78:
        warnings.append({"code": "COMPANION_DEDUP_APPLIED", "message": "同源 PDF/DOCX 已去重，保留 PDF 权威正文"})
    if primary_text and docx_text:
        nums_pdf = re.findall(r"\d+(?:\.\d+)?", primary_text)
        nums_docx = re.findall(r"\d+(?:\.\d+)?", docx_text)
        if nums_pdf and nums_docx and nums_pdf[:50] != nums_docx[:50]:
            warnings.append({"code": "COMPANION_TEXT_DIVERGENCE", "message": "PDF 与 DOCX 数值不一致，保留 PDF 为准"})
    return CompanionCalibrationResult(
        deduplicated=bool(primary_text and docx_text and text_3gram_jaccard(primary_text, docx_text) >= 0.78),
        merged_units=merged,
        vmerge_cells=extract_docx_vmerge(companion_data),
        recovered_marks=recovered,
        warnings=warnings,
    )
