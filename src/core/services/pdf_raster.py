"""Shared PDF page-range validation and sandbox tool configuration."""

from __future__ import annotations

from collections.abc import Iterable

PDFTOPPM = "/usr/bin/pdftoppm"
PDFINFO = "/usr/bin/pdfinfo"
BWRAP = "/usr/bin/bwrap"
PRLIMIT = "/usr/bin/prlimit"
MAX_PAGES_PER_TASK = 600
MIN_DPI, MAX_DPI = 200, 300
MAX_PIXELS = 25_000_000


class PdfRasterError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def parse_page_ranges(
    spec: str, page_count: int, *, max_pages: int = MAX_PAGES_PER_TASK,
) -> list[int]:
    """Parse `1-4,6` / `1,3,5-6` into ordered unique physical page numbers."""
    if page_count < 1:
        raise PdfRasterError("PAGE_RANGE_INVALID")
    limit = min(max_pages, MAX_PAGES_PER_TASK)
    pages: list[int] = []
    seen: set[int] = set()
    for token in str(spec).replace("，", ",").split(","):
        token = token.strip()
        if not token:
            raise PdfRasterError("PAGE_RANGE_INVALID")
        if "-" in token:
            left, _, right = token.partition("-")
            if not left.isdecimal() or not right.isdecimal():
                raise PdfRasterError("PAGE_RANGE_INVALID")
            start, end = int(left), int(right)
            if start > end:
                raise PdfRasterError("PAGE_RANGE_INVALID")
            values: Iterable[int] = range(start, end + 1)
        else:
            if not token.isdecimal():
                raise PdfRasterError("PAGE_RANGE_INVALID")
            values = (int(token),)
        for page in values:
            if page < 1 or page > page_count:
                raise PdfRasterError("PAGE_RANGE_INVALID")
            if page in seen:
                raise PdfRasterError("PAGE_RANGE_INVALID")
            seen.add(page)
            pages.append(page)
            if len(pages) > limit:
                raise PdfRasterError("LIMIT_COUNT")
    if not pages:
        raise PdfRasterError("LIMIT_COUNT")
    return pages
