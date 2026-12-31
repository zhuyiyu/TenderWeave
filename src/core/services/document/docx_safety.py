"""DOCX archive safety validation shared by preview projections."""

from __future__ import annotations

import io
import re
import zipfile

from core.errors import ActiveContentBlockedError
from core.services.parser import SourceParser

_DANGEROUS_FIELD = re.compile(r"(?i)\b(INCLUDETEXT|DDE|DDEAUTO|LINK|HYPERLINK|INCLUDEPICTURE|DATABASE|MERGEFIELD)\b")
_ALLOWED_FIELD = re.compile(r"(?i)^(PAGE|NUMPAGES|TOC|SECTIONPAGES|STYLEREF)\b")
def _safe_docx(data: bytes, *, max_expanded: int = 200 * 1024 * 1024) -> None:
    if not data.startswith(b"PK\x03\x04"):
        raise ActiveContentBlockedError("模板不是合法 DOCX/ZIP 容器")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            issue = SourceParser.validate_ooxml_archive(
                archive, max_expanded_bytes=max_expanded
            )
            if issue is not None:
                raise ActiveContentBlockedError(f"DOCX 关系不安全: {issue.code}")
            names = [info.filename for info in archive.infolist()]
            for name in names:
                if not name.lower().endswith((".xml", ".rels")):
                    continue
                raw = archive.read(name)
                text = raw.decode("utf-8", errors="strict")
                upper = text.upper()
                if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
                    raise ActiveContentBlockedError("DOCX XML 禁止 DTD/实体")
                for field in re.findall(r"<w:instrText[^>]*>(.*?)</w:instrText>", text, re.S):
                    cleaned = re.sub(r"<[^>]+>", "", field).strip()
                    if not cleaned:
                        continue
                    if _DANGEROUS_FIELD.search(cleaned) or not _ALLOWED_FIELD.search(cleaned):
                        raise ActiveContentBlockedError(f"DOCX 含未授权域代码: {cleaned[:80]}")
    except zipfile.BadZipFile as exc:
        raise ActiveContentBlockedError("模板 ZIP 结构损坏") from exc
    except UnicodeDecodeError as exc:
        raise ActiveContentBlockedError("模板 XML 编码非法") from exc
