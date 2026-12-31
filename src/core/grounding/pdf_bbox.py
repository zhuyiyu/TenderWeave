"""Poppler ``pdftotext -bbox-layout`` coordinate index for trusted anchors."""

from __future__ import annotations

import subprocess
import tempfile
import xml.etree.ElementTree as ET
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from pathlib import Path

from core.grounding.anchor_verifier import compact


@dataclass(frozen=True)
class WordBox:
    text: str
    page: int
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    height: float


def parse_bbox_layout(xml: str) -> list[WordBox]:
    if "<!ENTITY" in xml.upper():
        raise ValueError("bbox XML 禁止实体")
    # Poppler always emits the fixed XHTML transitional doctype; strip only
    # that exact declaration and reject any other doctype.
    if "<!DOCTYPE" in xml.upper():
        prefix = xml.lstrip()[:180]
        if not prefix.upper().startswith('<!DOCTYPE HTML PUBLIC "-//W3C//DTD XHTML 1.0 TRANSITIONAL//EN"'):
            raise ValueError("bbox XML 含未知 DTD")
        xml = xml[:xml.upper().find("<!DOCTYPE")] + xml[xml.upper().find(">", xml.upper().find("<!DOCTYPE")) + 1:]
    root = ET.fromstring(xml)
    words: list[WordBox] = []

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    pages = [node for node in root.iter() if local(node.tag) == "page"]
    for page_no, page in enumerate(pages, start=1):
        width = float(page.attrib.get("width", "0") or 0)
        height = float(page.attrib.get("height", "0") or 0)
        for word in (node for node in page.iter() if local(node.tag) == "word"):
            text = "".join(word.itertext()).strip()
            if not text:
                continue
            words.append(WordBox(
                text=text, page=page_no,
                x1=float(word.attrib.get("xMin", "0")), y1=float(word.attrib.get("yMin", "0")),
                x2=float(word.attrib.get("xMax", "0")), y2=float(word.attrib.get("yMax", "0")),
                width=width, height=height,
            ))
    return words


class PdfLayoutIndex:
    """Reusable normalized character offsets for the original word windows."""

    def __init__(self, words: list[WordBox]) -> None:
        self.words = words
        pieces = [compact(word.text) for word in words]
        self.text = "".join(pieces)
        self.offsets = [0]
        for piece in pieces:
            self.offsets.append(self.offsets[-1] + len(piece))
        self._cache: dict[tuple[str, int | None], list[dict]] = {}
        self.segment_end = [0] * len(words)
        end = len(words)
        for index in range(len(words) - 1, -1, -1):
            if index + 1 < len(words) and words[index].page != words[index + 1].page:
                end = index + 1
            self.segment_end[index] = end

    def locate(self, quote: str, *, page_hint: int | None = None,
               require_unique: bool = False) -> list[dict]:
        target = compact(quote)
        if not target or not self.words:
            return []
        key = (target, page_hint, require_unique)
        if key not in self._cache:
            self._cache[key] = self._locate(target, page_hint=page_hint, require_unique=require_unique)
        return [dict(item) for item in self._cache[key]]

    def _locate(self, target: str, *, page_hint: int | None = None,
                require_unique: bool = False) -> list[dict]:
        best: tuple[int, int] | None = None
        first_pos: int | None = None
        position = self.text.find(target)
        count = len(self.words)
        while position >= 0:
            match_end = position + len(target)
            first_word = min(count - 1, bisect_right(self.offsets, position) - 1)
            last_word = bisect_left(self.offsets, match_end, lo=1) - 1
            earliest = max(0, last_word - 119)
            if not require_unique and best is not None and earliest > best[0]:
                break
            matched_here: tuple[int, int] | None = None
            for start in range(earliest, first_word + 1):
                if not require_unique and best is not None and start >= best[0]:
                    break
                if page_hint is not None and self.words[start].page != page_hint:
                    continue
                max_end = min(start + 120, count)
                end = bisect_left(self.offsets, self.offsets[start] + len(target),
                                  lo=start + 1, hi=max_end + 1)
                if end > max_end or end > self.segment_end[start]:
                    continue
                if self.offsets[start] <= position and match_end <= self.offsets[end]:
                    matched_here = (start, end)
                    break
            if matched_here is not None:
                if best is None:
                    best = matched_here
                    first_pos = position
                elif require_unique and first_pos is not None and position > first_pos:
                    return []
                elif matched_here[0] < best[0]:
                    best = matched_here
            if not require_unique and best is not None and best[0] == 0:
                break
            position = self.text.find(target, position + 1)
        if best is None:
            return []
        pages: dict[int, list[WordBox]] = {}
        for word in self.words[best[0]:best[1]]:
            pages.setdefault(word.page, []).append(word)
        return [{"page": page, "x1": min(box.x1 for box in boxes), "y1": min(box.y1 for box in boxes),
                 "x2": max(box.x2 for box in boxes), "y2": max(box.y2 for box in boxes),
                 "width": boxes[0].width, "height": boxes[0].height}
                for page, boxes in sorted(pages.items())]


class _IndexedWordBoxes(list[WordBox]):
    def __init__(self, words: list[WordBox]) -> None:
        super().__init__(words)
        self._layout_index: PdfLayoutIndex | None = None
        self.profile_seconds: dict[str, float] = {}

    @property
    def layout_index(self) -> PdfLayoutIndex:
        if self._layout_index is None:
            self._layout_index = PdfLayoutIndex(self)
        return self._layout_index

    def append(self, item: WordBox) -> None:
        super().append(item)
        self._layout_index = None

    def extend(self, values) -> None:
        super().extend(values)
        self._layout_index = None

    def insert(self, index: int, item: WordBox) -> None:
        super().insert(index, item)
        self._layout_index = None

    def pop(self, index: int = -1) -> WordBox:
        result = super().pop(index)
        self._layout_index = None
        return result

    def remove(self, item: WordBox) -> None:
        super().remove(item)
        self._layout_index = None

    def clear(self) -> None:
        super().clear()
        self._layout_index = None

    def reverse(self) -> None:
        super().reverse()
        self._layout_index = None

    def sort(self, *args, **kwargs) -> None:
        super().sort(*args, **kwargs)
        self._layout_index = None

    def __setitem__(self, index, value) -> None:
        super().__setitem__(index, value)
        self._layout_index = None

    def __delitem__(self, index) -> None:
        super().__delitem__(index)
        self._layout_index = None

    def __iadd__(self, values):
        result = super().__iadd__(values)
        self._layout_index = None
        return result

    def __imul__(self, value):
        result = super().__imul__(value)
        self._layout_index = None
        return result


def locate_quote(words: list[WordBox], quote: str, *, page_hint: int | None = None,
                 require_unique: bool = False) -> list[dict]:
    """Return one rectangle per page touched by the original 120-word window."""
    index = words.layout_index if isinstance(words, _IndexedWordBoxes) else PdfLayoutIndex(words)
    return index.locate(quote, page_hint=page_hint, require_unique=require_unique)


def index_pdf(pdf: bytes, quote: str, *, page_hint: int | None = None) -> list[dict]:
    with tempfile.TemporaryDirectory(prefix="gaw-bbox-") as root:
        path = Path(root) / "preview.pdf"
        path.write_bytes(pdf)
        result = subprocess.run(
            ["pdftotext", "-bbox-layout", str(path), "-"],
            capture_output=True, text=True, timeout=30, check=False,
        )
    if result.returncode != 0:
        raise RuntimeError("BBOX_INDEX_FAILED")
    return locate_quote(parse_bbox_layout(result.stdout), quote, page_hint=page_hint)


def extract_pdf_words(pdf: bytes, *, timeout: float | None = 60) -> list[WordBox]:
    """Run Poppler once and return the reusable word index for a preview."""
    import subprocess
    import tempfile

    if timeout is not None and float(timeout) <= 0:
        raise TimeoutError("BBOX_INDEX_TIMEOUT")
    effective_timeout = 60.0 if timeout is None else float(timeout)
    with tempfile.TemporaryDirectory(prefix="gaw-bbox-") as root:
        path = Path(root) / "preview.pdf"
        path.write_bytes(pdf)
        result = subprocess.run(
            ["pdftotext", "-bbox-layout", str(path), "-"],
            capture_output=True, text=True, timeout=effective_timeout, check=False,
        )
    if result.returncode != 0:
        raise RuntimeError("BBOX_INDEX_FAILED")
    return parse_bbox_layout(result.stdout)


def parse_pdf_layout(pdf: bytes, *, timeout: float | None = 60) -> list[WordBox]:
    """Compatibility name for a one-pass PDF layout index."""
    import time
    start = time.monotonic()
    result = _IndexedWordBoxes(extract_pdf_words(pdf, timeout=timeout))
    parsed = time.monotonic()
    _ = result.layout_index
    result.profile_seconds = {"poppler": parsed - start, "layout_index": time.monotonic() - parsed}
    return result


def locate_in_layout(layout: list[WordBox], quote: str, *, page_hint: int | None = None,
                     require_unique: bool = False) -> list[dict]:
    return locate_quote(layout, quote, page_hint=page_hint, require_unique=require_unique)
