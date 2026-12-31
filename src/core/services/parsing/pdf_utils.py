"""PDF primitive facade: workbench modules import from parsing, never pypdf directly."""
from __future__ import annotations


def PdfReader(*args, **kwargs):
    from pypdf import PdfReader as _PdfReader
    return _PdfReader(*args, **kwargs)


def PdfWriter(*args, **kwargs):
    from pypdf import PdfWriter as _PdfWriter
    return _PdfWriter(*args, **kwargs)


__all__ = ["PdfReader", "PdfWriter"]
