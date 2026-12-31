"""DOCX Word revision (<w:del>/<w:ins>) aware extraction."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
import xml.etree.ElementTree as ET

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _attr(node: ET.Element, name: str) -> str:
    return str(node.attrib.get(f"{{{W_NS}}}{name}") or node.attrib.get(name) or "")


@dataclass(frozen=True)
class DocxRevisionSpan:
    kind: str
    text: str
    author: str = ""
    date: str = ""
    block_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "text": self.text,
            "author": self.author,
            "date": self.date,
            "block_id": self.block_id,
        }


def extract_docx_with_revisions(
    xml_root: ET.Element | bytes | str, mode: str = "accepted"
) -> tuple[str, list[DocxRevisionSpan]]:
    """Return (visible_text, revision_ledger).

    ``accepted`` skips deleted text and accepts insertions; ``both`` keeps the
    accepted view in ``text`` and records both before/after views in the ledger
    via ``before_text``/``after_text`` attributes on each span.
    """
    if mode not in {"accepted", "both"}:
        raise ValueError("mode must be accepted or both")
    if isinstance(xml_root, (bytes, str)):
        root = ET.fromstring(xml_root)
    else:
        root = xml_root
    accepted_parts: list[str] = []
    ledger: list[DocxRevisionSpan] = []
    paragraph_no = 0

    def walk(
        node: ET.Element,
        *,
        in_del: bool = False,
        in_ins: bool = False,
        author: str = "",
        date: str = "",
        block_id: str = "",
    ) -> None:
        nonlocal paragraph_no
        tag = _local(node.tag)
        if tag == "p":
            paragraph_no += 1
            block = block_id or f"P{paragraph_no}"
        else:
            block = block_id
        cur_author = _attr(node, "author") or author
        cur_date = _attr(node, "date") or date
        if tag in {"del", "moveFrom"}:
            for child in node:
                walk(child, in_del=True, in_ins=in_ins, author=cur_author, date=cur_date, block_id=block)
            return
        if tag in {"ins", "moveTo"}:
            for child in node:
                walk(child, in_del=in_del, in_ins=True, author=cur_author, date=cur_date, block_id=block)
            return
        if tag in {"t", "delText"}:
            text = node.text or ""
            if in_del:
                ledger.append(DocxRevisionSpan("del", text, cur_author, cur_date, block))
                return
            if text:
                accepted_parts.append(text)
                if in_ins:
                    ledger.append(DocxRevisionSpan("ins", text, cur_author, cur_date, block))
            return
        if tag == "tab":
            if not in_del:
                accepted_parts.append("\t")
            return
        if tag in {"br", "cr"}:
            if not in_del:
                accepted_parts.append("\n")
            return
        for child in node:
            walk(child, in_del=in_del, in_ins=in_ins, author=cur_author, date=cur_date, block_id=block)
        if tag == "p" and not in_del:
            accepted_parts.append("\n")

    walk(root)
    text = "".join(accepted_parts).strip()
    if mode == "both":
        deleted = "".join(span.text for span in ledger if span.kind == "del")
        inserted = "".join(span.text for span in ledger if span.kind == "ins")
        if deleted or inserted:
            text = f"{text}\n[修订前] {''.join(accepted_parts).strip().replace(inserted, '')}{deleted}\n[修订后] {text}"
    return text, ledger


def extract_revision_views(xml_root: ET.Element | bytes | str) -> dict[str, Any]:
    accepted, ledger = extract_docx_with_revisions(xml_root, mode="accepted")
    del_parts = [span.text for span in ledger if span.kind == "del"]
    ins_parts = [span.text for span in ledger if span.kind == "ins"]
    return {
        "accepted_text": accepted,
        "before_text": accepted.replace("".join(ins_parts), "") + "".join(del_parts),
        "after_text": accepted,
        "revision_ledger": [span.to_dict() for span in ledger],
    }
