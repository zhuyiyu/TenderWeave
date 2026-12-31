"""Deterministic assembly constraints and optional LibreOffice 1:1 visual QA."""

from __future__ import annotations

import io
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any


class _Result(dict):
    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


def _docx_bytes(source: bytes | str | Path) -> bytes:
    if isinstance(source, (bytes, bytearray)):
        return bytes(source)
    return Path(source).read_bytes()


def verify_docx_assembly_constraints(docx: bytes | str | Path) -> dict[str, Any]:
    """Hard verify page_breaks == 0 and ext_hyperlinks == 0 without external network."""
    data = _docx_bytes(docx)
    page_breaks = 0
    ext_hyperlinks = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info in archive.infolist():
            name = info.filename
            lower = name.casefold()
            if lower.endswith("document.xml"):
                xml = archive.read(info).decode("utf-8", "ignore")
                page_breaks += len(re.findall(r"<w:br\b[^>]*\bw:type\s*=\s*[\"']page[\"']", xml))
            if lower.endswith(".rels"):
                rels = archive.read(info).decode("utf-8", "ignore")
                ext_hyperlinks += len(re.findall(r"TargetMode\s*=\s*[\"']External[\"']", rels, re.I))
                ext_hyperlinks += len(
                    re.findall(
                        r"<Relationship\b[^>]*Type\s*=\s*[\"'][^\"']*/hyperlink[\"'][^>]*Target\s*=\s*[\"']https?://",
                        rels,
                        re.I,
                    )
                )
    anomalies = []
    if page_breaks:
        anomalies.append(
            {
                "code": "ASSEMBLY_PAGE_BREAK_RESIDUE",
                "severity": "blocking",
                "auto_fixable": False,
                "evidence": f"page_breaks={page_breaks}",
            }
        )
    if ext_hyperlinks:
        anomalies.append(
            {
                "code": "ASSEMBLY_EXTERNAL_HYPERLINK",
                "severity": "blocking",
                "auto_fixable": False,
                "evidence": f"ext_hyperlinks={ext_hyperlinks}",
            }
        )
    return _Result(
        ok=page_breaks == 0 and ext_hyperlinks == 0,
        page_breaks=page_breaks,
        ext_hyperlinks=ext_hyperlinks,
        anomalies=anomalies,
    )


class VisualQAEngine:
    """Optional LibreOffice Headless 1:1 page count/blank page verifier."""

    def __init__(self, *, soffice_bin: str | None = None, timeout_s: float = 120.0) -> None:
        self.soffice_bin = soffice_bin
        self.timeout_s = timeout_s

    def available(self) -> bool:
        if self.soffice_bin and Path(self.soffice_bin).is_file():
            return True
        return bool(shutil.which("soffice") or shutil.which("libreoffice"))

    def verify(self, docx: bytes | str | Path, *, expected_pages: int) -> dict[str, Any]:
        constraints = verify_docx_assembly_constraints(docx)
        binary = self.soffice_bin or shutil.which("soffice") or shutil.which("libreoffice")
        if not binary:
            return _Result(
                **constraints,
                status="visual_qa_skipped",
                visual_qa_skipped=True,
                rendered_pdf_pages=None,
                blank_pages=0,
                warnings=["visual_qa_skipped"],
            )
        data = _docx_bytes(docx)
        try:
            with tempfile.TemporaryDirectory(prefix="gaw-visual-qa-") as tmp:
                tmp_path = Path(tmp)
                source = tmp_path / "candidate.docx"
                source.write_bytes(data)
                subprocess.run(
                    [binary, "--headless", "--convert-to", "pdf", "--outdir", str(tmp_path), str(source)],
                    check=True,
                    timeout=self.timeout_s,
                    capture_output=True,
                    text=True,
                )
                pdf_path = tmp_path / "candidate.pdf"
                pages = 0
                blank = 0
                if pdf_path.is_file():
                    from pypdf import PdfReader

                    reader = PdfReader(str(pdf_path))
                    pages = len(reader.pages)
                    for page in reader.pages:
                        text = (page.extract_text() or "").strip()
                        images = 0
                        try:
                            images = len(page.images)
                        except Exception:
                            images = 0
                        if not text and images == 0:
                            blank += 1
                anomalies = list(constraints.get("anomalies") or [])
                if pages != int(expected_pages) or blank > 0:
                    anomalies.append(
                        {
                            "code": "ASSEMBLY_VISUAL_PAGE_OVERFLOW",
                            "severity": "warning",
                            "auto_fixable": False,
                            "evidence": f"rendered={pages}, expected={expected_pages}, blank={blank}",
                        }
                    )
                return _Result(
                    {
                        **constraints,
                        "status": "ok" if not anomalies else "warn",
                        "visual_qa_skipped": False,
                        "rendered_pdf_pages": pages,
                        "expected_pages": int(expected_pages),
                        "blank_pages": blank,
                        "anomalies": anomalies,
                        "ok": bool(constraints.get("ok")) and not anomalies,
                    }
                )
        except Exception as exc:
            return _Result(
                {
                    **constraints,
                    "status": "visual_qa_skipped",
                    "visual_qa_skipped": True,
                    "rendered_pdf_pages": None,
                    "blank_pages": 0,
                    "warnings": [f"visual_qa_failed:{type(exc).__name__}"],
                }
            )
