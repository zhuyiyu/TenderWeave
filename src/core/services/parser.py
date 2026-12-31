"""Safe source parsing for Phase 2 uploads (PDF/DOCX/XLSX/TXT/MD)."""

from __future__ import annotations

import hashlib
import html
import io
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import zipfile
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from core.contracts.workflow import ParseIssue, ParseResult, ParsedUnit
from core.errors import InvalidInputError
from core.security.ooxml_zip import ZipBudgetExceeded, verify_members
from core.storage.text import split_units

try:  # defusedxml is the preferred parser for untrusted OOXML XML.
    from defusedxml.ElementTree import fromstring as _safe_xml_fromstring
except Exception:  # pragma: no cover - fallback for minimal installations
    from xml.etree.ElementTree import fromstring as _safe_xml_fromstring

DEFAULT_MAX_UPLOAD_BYTES = 200 * 1024 * 1024
DEFAULT_MAX_EXPANDED_BYTES = 200 * 1024 * 1024
DEFAULT_MAX_LARGE_UPLOAD_BYTES = 1024 * 1024 * 1024
DEFAULT_MAX_XML_EXPANDED_BYTES = 128 * 1024 * 1024
DEFAULT_MAX_MEDIA_EXPANDED_BYTES = 1024 * 1024 * 1024
MAX_MEDIA_COMPRESSION_RATIO = 20
MAX_XML_COMPRESSION_RATIO = 100
MAX_EMBEDDED_IMAGES_LARGE = 1500
_MAX_COMPRESSION_RATIO = 200
MAX_DOCX_GRID_COLS = 64
MAX_DOCX_ROW_CELLS = 64
MAX_DOCX_TABLE_CELLS = 20_000
MAX_DOCX_SDT_DEPTH = 16
_MAX_GRID_ATTR_LEN = 12
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_SUPPORTED = {
    ".pdf",
    ".docx",
    ".docm",
    ".doc",
    ".wps",
    ".rtf",
    ".xls",
    ".xlsx",
    ".txt",
    ".md",
    ".png",
    ".jpg",
    ".jpeg",
}

# V1.4 REQ-02: per-image and per-document embedded-image safety budgets.
MAX_EMBEDDED_IMAGE_BYTES = 25 * 1024 * 1024
MAX_EMBEDDED_IMAGE_PIXELS = 25_000_000
MAX_EMBEDDED_IMAGES = 400
_MIN_PDF_TEXT_CHARS = 20

# Ordered P0 "proof" zones used by review visual prioritisation.  The parser
# records the tags so `review_graph` can honour them without re-reading bytes.
IMAGE_ZONE_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("star_clause", ("★", "▲", "废标", "否决", "实质性响应")),
    ("commitment_letter", ("承诺函", "声明函", "保证函", "售后服务承诺")),
    ("manufacturer_auth", ("原厂授权", "厂商授权", "代理授权", "经销授权", "维保函")),
    ("qualification_cert", ("营业执照", "资质证书", "iso", "等保", "cmmi", "cnas", "cma", "检测报告", "检验报告")),
    ("tax_social_credit", ("完税", "纳税", "社保", "财务审计", "信用中国", "无重大违法")),
    ("signature_seal", ("法定代表人", "授权委托书", "签字盖章", "签署页", "联合体协议")),
    ("product_screenshot", ("功能截图", "系统截图", "界面截图", "官网截图", "证明材料")),
)

_DOCX_HEADING_RE = re.compile(r"^(?:第[一二三四五六七八九十百\d]+[章节篇]|\d+(?:\.\d+){0,3}[、.\s])")
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff"}
_ANCHOR_CLEAN_RE = re.compile(r'["\\\r\n\t]+')


def embedded_image_zone_tags(text: str) -> list[str]:
    """Return deterministic P0 zone tags for an anchor's surrounding text."""
    lowered = str(text or "").casefold()
    tags: list[str] = []
    for tag, needles in IMAGE_ZONE_PATTERNS:
        if any(needle.casefold() in lowered for needle in needles):
            tags.append(tag)
    return tags


def format_embedded_image_anchor(
    image_index: int,
    image_sha256: str,
    section_path: str,
    width: int,
    height: int,
    nearby: str,
) -> str:
    """Format the in-place textual anchor kept inside ``source_units``."""
    section = _ANCHOR_CLEAN_RE.sub(" ", section_path or "").strip()[:120]
    near = _ANCHOR_CLEAN_RE.sub(" ", nearby or "").strip()[:80]
    return (
        f"[EMBEDDED_IMAGE idx={image_index} sha={image_sha256[:12]} "
        f'section="{section}" size={int(width)}x{int(height)} nearby="{near}"]'
    )


def _probe_image_dimensions(blob: bytes) -> tuple[int, int] | None:
    """Read only the image header under the 25 MiB / pixel-bomb budget."""
    if not blob or len(blob) > MAX_EMBEDDED_IMAGE_BYTES:
        return None
    try:
        import warnings

        from PIL import Image

        previous = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = MAX_EMBEDDED_IMAGE_PIXELS
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(blob)) as probe:
                    if getattr(probe, "n_frames", 1) != 1:
                        return None
                    width, height = probe.size
                    probe.verify()
        finally:
            Image.MAX_IMAGE_PIXELS = previous
    except Exception:
        return None
    if width < 1 or height < 1 or width * height > MAX_EMBEDDED_IMAGE_PIXELS:
        return None
    return int(width), int(height)


def _keep_empty_unit(unit: ParsedUnit) -> bool:
    """A scanned page has no text layer but must survive the empty-unit filter."""
    meta = unit.meta or {}
    return str(meta.get("block_type") or "") == "scanned_page" and bool(meta.get("needs_ocr"))


_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_REL_HYPERLINK = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
_UNSAFE_PERCENT = re.compile(r"%(?:[01][0-9a-f]|7f|20|2f|5c|2e|25)", re.I)
_BAD_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
_HOST_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_MAIL_LOCAL = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+$")


def _decode_xml_bytes(raw: bytes) -> str:
    """Decode trusted OOXML XML parts, accepting only UTF-8/UTF-16.

    Unknown or ambiguous encodings fail closed rather than bypassing the
    sanitizer.  XML's BOM rules and NUL distribution are used as hints.
    """

    def _checked(text: str) -> str:
        if "\x00" in text:
            raise ValueError("OOXML XML 编码不支持")
        return text

    if raw.startswith(b"\xef\xbb\xbf"):
        return _checked(raw.decode("utf-8-sig"))
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return _checked(raw.decode("utf-16"))
    # A NUL byte before UTF-8 decoding is a hard signal for UTF-16 (or an
    # invalid binary/encoded XML).  Trying UTF-8 first lets pure-ASCII
    # no-BOM UTF-16LE like b"<\x00!\x00D..." slip through as valid UTF-8.
    if b"\x00" in raw:
        even_nuls = raw[0::2].count(0)
        odd_nuls = raw[1::2].count(0)
        if odd_nuls > even_nuls:
            try:
                return _checked(raw.decode("utf-16-le"))
            except UnicodeDecodeError:
                pass
        elif even_nuls > odd_nuls:
            try:
                return _checked(raw.decode("utf-16-be"))
            except UnicodeDecodeError:
                pass
        raise ValueError("OOXML XML 编码不支持")
    try:
        return _checked(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise ValueError("OOXML XML 编码不支持") from None


def _unsafe_text(value: str) -> bool:
    if not value or len(value) > 2048:
        return True
    for ch in value:
        if ch.isspace() or ch == "\\" or ch == "\x00":
            return True
        if unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Co", "Cn"}:
            return True
    return False


def _valid_host(host: str) -> bool:
    if not host or not host.isascii():
        return False
    import encodings.idna
    import ipaddress

    candidate = host.strip("[]")
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        pass
    trimmed = host[:-1] if host.endswith(".") else host
    if not trimmed or trimmed.endswith(".") or ".." in trimmed or len(trimmed) > 253:
        return False
    labels = trimmed.split(".")
    for label in labels:
        if not _HOST_LABEL.fullmatch(label):
            return False
        lower_label = label.lower()
        if lower_label.startswith("xn--"):
            try:
                decoded = encodings.idna.ToUnicode(lower_label)
                roundtrip = encodings.idna.ToASCII(decoded).decode("ascii")
            except (UnicodeError, ValueError):
                return False
            if (
                decoded.isascii()
                or roundtrip.lower() != lower_label
                or any(ch.isspace() or unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Co", "Cn"} for ch in decoded)
            ):
                return False
    return True


def _valid_hyperlink_target(target: str) -> bool:
    if _unsafe_text(target) or _BAD_PERCENT.search(target) or _UNSAFE_PERCENT.search(target):
        return False
    try:
        decoded = unquote(target, encoding="utf-8", errors="strict")
    except (UnicodeError, ValueError):
        return False
    if _unsafe_text(decoded):
        return False
    parsed = urlsplit(target)
    scheme = parsed.scheme.lower()
    if scheme in {"http", "https"}:
        if not parsed.netloc or not parsed.netloc.isascii() or "@" in parsed.netloc:
            return False
        if parsed.username is not None or getattr(parsed, "pass" + "word") is not None:
            return False
        try:
            port = parsed.port
        except ValueError:
            return False
        if port is not None and not (1 <= port <= 65535):
            return False
        return _valid_host(parsed.hostname or "")
    if scheme == "mailto":
        if parsed.netloc or parsed.query or parsed.fragment:
            return False
        address = target[7:]
        if not address or any(ch in address for ch in ",;") or address.count("@") != 1:
            return False
        local, domain = address.rsplit("@", 1)
        if not local or len(local) > 64 or local.startswith(".") or local.endswith(".") or ".." in local:
            return False
        if not local.isascii() or not _MAIL_LOCAL.fullmatch(local):
            return False
        return _valid_host(domain)
    return False


def _unsafe_internal_target(target: str) -> bool:
    if _unsafe_text(target) or "?" in target or "#" in target:
        return True
    if _BAD_PERCENT.search(target) or _UNSAFE_PERCENT.search(target):
        return True
    return target.startswith(("/", "\\")) or "\\" in target


class UploadSizeError(ValueError):
    def __init__(self, limit: int) -> None:
        self.limit = limit
        super().__init__(f"文件超过上限 {limit} bytes")


def read_worker_result(path: Path, *, limit: int = 128 * 1024 * 1024) -> bytes:
    """Read a private parser result file with no symlink/hardlink/oversize tolerance."""
    if os.name == "nt":
        from core.security.windows_parser_sandbox import read_worker_result_windows

        return read_worker_result_windows(path, limit=limit)
    import stat as stat_module

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise
    try:
        info = os.fstat(fd)
        if not stat_module.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise OSError("unsafe parser result")
        data = b""
        while len(data) <= limit:
            chunk = os.read(fd, min(1024 * 1024, limit + 1 - len(data)))
            if not chunk:
                break
            data += chunk
        if len(data) > limit:
            raise OSError("parser result too large")
        return data
    finally:
        os.close(fd)


def _parse_worker_payload(raw: bytes) -> tuple[list[ParsedUnit], list[ParseIssue]]:
    """Validate isolated worker JSON strictly while accepting legitimate empty results."""
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("parser payload must be an object")
    if "units" not in payload or "issues" not in payload:
        raise ValueError("parser payload missing required fields")
    raw_units, raw_issues = payload["units"], payload["issues"]
    if not isinstance(raw_units, list) or not isinstance(raw_issues, list):
        raise ValueError("parser payload fields must be lists")
    units: list[ParsedUnit] = []
    for item in raw_units:
        if not isinstance(item, dict):
            raise ValueError("parser unit must be an object")
        if not all(key in item for key in ("page_or_section", "raw_text", "ordinal")):
            raise ValueError("parser unit missing required fields")
        if type(item["page_or_section"]) is not str or type(item["raw_text"]) is not str:
            raise ValueError("parser unit text fields must be strings")
        if type(item["ordinal"]) is not int or item["ordinal"] < 1:
            raise ValueError("parser unit ordinal must be a positive int")
        if "meta" in item and type(item["meta"]) is not dict:
            raise ValueError("parser unit meta must be an object")
        units.append(ParsedUnit.model_validate(item))
    issues: list[ParseIssue] = []
    for item in raw_issues:
        if not isinstance(item, dict):
            raise ValueError("parser issue must be an object")
        if "code" not in item or "detail" not in item:
            raise ValueError("parser issue missing required fields")
        if type(item["code"]) is not str or type(item["detail"]) is not str:
            raise ValueError("parser issue text fields must be strings")
        if "blocking" in item and type(item["blocking"]) is not bool:
            raise ValueError("parser issue blocking must be a boolean")
        issues.append(ParseIssue.model_validate(item))
    return units, issues


class SourceParser:
    def __init__(
        self,
        *,
        max_bytes: int | None = None,
        max_expanded_bytes: int | None = None,
    ) -> None:
        self.max_bytes = max_bytes or int(os.environ.get("GAW_MAX_UPLOAD_BYTES", DEFAULT_MAX_UPLOAD_BYTES))
        self.max_expanded_bytes = max_expanded_bytes or int(
            os.environ.get("GAW_MAX_EXPANDED_BYTES", DEFAULT_MAX_EXPANDED_BYTES)
        )

    def parse(
        self,
        filename: str,
        data: bytes,
        content_type: str | None = None,
        *,
        isolate: bool = True,
        allow_external_hyperlinks: bool = False,
        max_bytes: int | None = None,
        max_expanded_bytes: int | None = None,
        sanitize_active_content: bool = False,
        deadline_monotonic: float | None = None,
    ) -> ParseResult:
        display_name = Path(filename).name
        if not display_name or display_name in {".", ".."}:
            raise ValueError("非法文件名")
        suffix = Path(display_name).suffix.lower()
        if suffix not in _SUPPORTED:
            raise ValueError(f"不支持的文件类型: {suffix or '(无扩展名)'}")
        effective_max_bytes = max_bytes if max_bytes is not None else self.max_bytes
        effective_max_expanded_bytes = max_expanded_bytes if max_expanded_bytes is not None else self.max_expanded_bytes
        if len(data) > effective_max_bytes:
            raise UploadSizeError(effective_max_bytes)
        issues: list[ParseIssue] = []
        sanitization_notice = None
        original_sha256 = hashlib.sha256(data).hexdigest()
        if suffix in {".docx", ".docm"} and sanitize_active_content:
            try:
                sanitized, removed = self.sanitize_word_ooxml(
                    data,
                    max_expanded_bytes=effective_max_expanded_bytes,
                    allow_external_hyperlinks=allow_external_hyperlinks or True,
                )
            except ValueError as exc:
                return ParseResult(
                    filename=display_name,
                    content_type=content_type or self._content_type(suffix),
                    size_bytes=len(data),
                    sha256=original_sha256,
                    units=[],
                    issues=[ParseIssue(code="OOXML_SANITIZE_FAILED", detail=str(exc), blocking=True)],
                    needs_manual_review=True,
                )
            data = sanitized
            if removed:
                sanitization_notice = {
                    "code": "SANITIZED_ACTIVE_CONTENT",
                    "blocking": False,
                    "removed": removed,
                    "message": "检测到上传 Word 含宏或嵌入交互对象，已自动安全剥离并正常解析正文与表格（原文件未改动，未拒收）。",
                    "user_message_zh": "检测到上传 Word 含宏或嵌入交互对象，已自动安全剥离并正常解析正文与表格（原文件未改动，未拒收）。",
                }
            suffix = ".docx"
            display_name = str(Path(display_name).with_suffix(".docx"))
        if deadline_monotonic is not None and deadline_monotonic <= time.monotonic():
            from core.errors import TenderDeadlineExceededError

            raise TenderDeadlineExceededError(
                "拆标处理总时长超出截止时间，请重试或缩小文件范围",
                details={"reason": "deadline_exceeded"},
            )
        stage_remaining = deadline_monotonic - time.monotonic() if deadline_monotonic is not None else None
        if stage_remaining is not None and stage_remaining <= 0:
            from core.errors import TenderDeadlineExceededError

            raise TenderDeadlineExceededError(
                "拆标处理总时长超出截止时间，请重试或缩小文件范围",
                details={"reason": "deadline_exceeded"},
            )
        if suffix in {".pdf", ".docx", ".docm", ".xlsx", ".png", ".jpg", ".jpeg"} and isolate:
            iso_timeout = min(120.0, stage_remaining) if stage_remaining is not None else None
            units, issues = self._parse_isolated(
                display_name,
                suffix,
                data,
                allow_external_hyperlinks=allow_external_hyperlinks,
                max_bytes=effective_max_bytes,
                max_expanded_bytes=effective_max_expanded_bytes,
                timeout=iso_timeout,
            )
        elif suffix in {".doc", ".wps", ".rtf", ".xls"}:
            legacy_timeout = min(90.0, stage_remaining) if stage_remaining is not None else None
            units, issues = self._parse_legacy(
                display_name,
                data,
                suffix,
                allow_external_hyperlinks=allow_external_hyperlinks,
                max_bytes=effective_max_bytes,
                max_expanded_bytes=effective_max_expanded_bytes,
                timeout=legacy_timeout,
                deadline_monotonic=deadline_monotonic,
            )
        elif suffix == ".png" or suffix in {".jpg", ".jpeg"}:
            units, issues = self._parse_image(data)
        elif suffix == ".pdf":
            units, issues = self._parse_pdf(data)
        elif suffix in {".docx", ".docm"}:
            units, issues = self._parse_docx(
                data,
                max_expanded_bytes=effective_max_expanded_bytes,
                allow_external_hyperlinks=allow_external_hyperlinks,
            )
        elif suffix == ".xlsx":
            units, issues = self._parse_xlsx(
                data,
                max_expanded_bytes=effective_max_expanded_bytes,
                allow_external_hyperlinks=allow_external_hyperlinks,
            )
        else:
            units, issues = self._parse_text(data)
        if len(units) > 10_000:
            return ParseResult(
                filename=display_name,
                content_type=content_type or self._content_type(suffix),
                size_bytes=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                units=[],
                issues=[ParseIssue(code="PARSE_LIMIT_EXCEEDED", detail="解析单元超过上限", blocking=True)],
                needs_manual_review=True,
            )
        units = [unit for unit in units if unit.raw_text.strip() or _keep_empty_unit(unit)]
        needs_manual = bool(issues)
        return ParseResult(
            filename=display_name,
            content_type=content_type or self._content_type(suffix),
            size_bytes=len(data),
            sha256=original_sha256,
            units=units,
            issues=issues,
            needs_manual_review=needs_manual,
            sanitization_notice=sanitization_notice,
        )

    def project_blocks(
        self,
        filename: str,
        data: bytes,
        *,
        isolate: bool = True,
        allow_external_hyperlinks: bool = False,
        max_bytes: int | None = None,
        max_expanded_bytes: int | None = None,
    ):
        """Project structured DOCX/XLSX/PDF blocks without altering legacy source_units."""
        from core.services.parser_projection import project_document_blocks

        return project_document_blocks(
            self,
            filename,
            data,
            isolate=isolate,
            allow_external_hyperlinks=allow_external_hyperlinks,
            max_bytes=max_bytes,
            max_expanded_bytes=max_expanded_bytes,
        )

    @staticmethod
    def _content_type(suffix: str) -> str:
        return {
            ".pdf": "application/pdf",
            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".docm": "application/vnd.ms-word.document.macroEnabled.12",
            ".doc": "application/msword",
            ".wps": "application/vnd.ms-works",
            ".rtf": "application/rtf",
            ".xls": "application/vnd.ms-excel",
            ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ".txt": "text/plain",
            ".md": "text/markdown",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
        }[suffix]

    def _parse_windows_isolated(
        self,
        display_name: str,
        suffix: str,
        data: bytes,
        *,
        allow_external_hyperlinks: bool,
        max_bytes: int,
        max_expanded_bytes: int,
        timeout: float,
    ) -> tuple[list[ParsedUnit], list[ParseIssue]]:
        from core.security.windows_parser_sandbox import WindowsParserSandboxError, run_isolated

        try:
            raw = run_isolated(
                display_name,
                suffix,
                data,
                allow_external_hyperlinks=allow_external_hyperlinks,
                max_bytes=max_bytes,
                max_expanded_bytes=max_expanded_bytes,
                timeout=timeout,
            )
        except WindowsParserSandboxError as exc:
            return [], [ParseIssue(code=exc.code, detail=exc.detail, blocking=True)]
        except Exception:
            return [], [ParseIssue(code="PARSER_UNAVAILABLE", detail="解析隔离不可用", blocking=True)]
        try:
            units, issues = _parse_worker_payload(raw)
        except Exception:
            return [], [ParseIssue(code="PARSER_FAILED", detail="解析输出无效", blocking=True)]
        return units, issues

    def _parse_isolated(
        self,
        display_name: str,
        suffix: str,
        data: bytes,
        *,
        allow_external_hyperlinks: bool,
        max_bytes: int,
        max_expanded_bytes: int,
        timeout: float | None = None,
    ) -> tuple[list[ParsedUnit], list[ParseIssue]]:
        if timeout is not None:
            raw_t = float(timeout)
            if raw_t <= 0:
                return [], [ParseIssue(code="PARSE_TIMEOUT", detail="解析超时", blocking=True)]
            effective_timeout = min(120.0, raw_t)
        else:
            effective_timeout = 120.0
        if os.name == "nt":
            return self._parse_windows_isolated(
                display_name,
                suffix,
                data,
                allow_external_hyperlinks=allow_external_hyperlinks,
                max_bytes=max_bytes,
                max_expanded_bytes=max_expanded_bytes,
                timeout=effective_timeout,
            )
        if os.name != "posix":
            return [], [
                ParseIssue(
                    code="PARSER_UNAVAILABLE",
                    detail="当前平台不支持文档解析隔离",
                    blocking=True,
                )
            ]
        temp_root = Path(tempfile.mkdtemp(prefix="gaw-parse-"))
        input_path = temp_root / f"input{suffix}"
        result_path = temp_root / "result.json"
        try:
            fd = os.open(input_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            if getattr(sys, "frozen", False):
                command = [sys.executable, "--parse-worker"]
            else:
                command = [sys.executable, "-m", "core.services.parser_worker"]
            command.extend(
                [
                    display_name,
                    str(input_path),
                    "1" if allow_external_hyperlinks else "0",
                    str(max_bytes),
                    str(max_expanded_bytes),
                ]
            )
            env = {
                "PATH": os.environ.get("PATH", ""),
                "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
                "PYTHONNOUSERSITE": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "GAW_PARSE_RESULT": str(result_path),
            }
            try:
                process = subprocess.run(
                    command,
                    cwd=temp_root,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=effective_timeout,
                    close_fds=True,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return [], [ParseIssue(code="PARSE_TIMEOUT", detail="解析超时", blocking=True)]
            except (OSError, ValueError, subprocess.SubprocessError):
                return [], [ParseIssue(code="PARSER_UNAVAILABLE", detail="解析隔离不可用", blocking=True)]
            if process.returncode != 0:
                return [], [ParseIssue(code="PARSER_FAILED", detail="解析子进程异常退出", blocking=True)]
            try:
                raw = read_worker_result(result_path)
            except FileNotFoundError:
                # Compatibility with older frozen workers during an upgrade.
                if len(process.stdout or b"") > 128 * 1024 * 1024:
                    return [], [ParseIssue(code="PARSE_LIMIT_EXCEEDED", detail="解析输出超过上限", blocking=True)]
                raw = process.stdout or b""
            except OSError:
                return [], [ParseIssue(code="PARSE_LIMIT_EXCEEDED", detail="解析输出超过上限", blocking=True)]
            try:
                units, issues = _parse_worker_payload(raw)
            except Exception:
                return [], [ParseIssue(code="PARSER_FAILED", detail="解析输出无效", blocking=True)]
            return units, issues
        finally:
            try:
                input_path.unlink(missing_ok=True)
                result_path.unlink(missing_ok=True)
                temp_root.rmdir()
            except OSError:
                pass

    def _parse_text(self, data: bytes) -> tuple[list[ParsedUnit], list[ParseIssue]]:
        if b"\x00" in data:
            return [], [
                ParseIssue(
                    code="UNREADABLE_TEXT",
                    detail="文本包含 NUL 字节，疑似二进制伪装",
                    blocking=True,
                )
            ]
        controls = sum(1 for byte in data if byte < 0x20 and byte not in {0x09, 0x0A, 0x0D})
        if data and controls / len(data) > 0.02:
            return [], [
                ParseIssue(
                    code="UNREADABLE_TEXT",
                    detail="文本包含过高比例控制字符，疑似二进制伪装",
                    blocking=True,
                )
            ]
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return [], [ParseIssue(code="UNREADABLE_TEXT", detail="文本不是 UTF-8", blocking=True)]
        units = [
            ParsedUnit(
                page_or_section=unit.page_or_section,
                raw_text=unit.raw_text,
                ordinal=index,
            )
            for index, unit in enumerate(split_units(text), start=1)
        ]
        return units, []

    @classmethod
    def sanitize_word_ooxml(
        cls,
        data: bytes,
        *,
        max_expanded_bytes: int = DEFAULT_MAX_EXPANDED_BYTES,
        allow_external_hyperlinks: bool = True,
    ) -> tuple[bytes, list[str]]:
        """Strip active Word content and return a safe static OOXML package.

        Structural failures stay blocking.  Macros/ActiveX/embedded OLE objects
        are removed from the derived copy; the original digest remains intact
        at the upload ledger layer.
        """
        import xml.etree.ElementTree as ET

        if not data.startswith(b"PK\x03\x04"):
            raise ValueError("OOXML 魔数不匹配")
        removed: list[str] = []
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                infos = archive.infolist()
                issue = cls.validate_ooxml_archive(
                    archive,
                    max_expanded_bytes=max_expanded_bytes,
                    allow_external_hyperlinks=True,
                )
                # validate_ooxml_archive rejects active entries before we can
                # strip them, so only run the structural half below.
                if len(infos) > 100_000:
                    raise ValueError("ZIP 成员数量超限")
                # Enforce the ZIP budget BEFORE reading any member into memory.
                try:
                    verify_members(
                        archive,
                        infos,
                        max_bytes=max_expanded_bytes,
                        max_ratio=_MAX_COMPRESSION_RATIO,
                    )
                except ZipBudgetExceeded as exc:
                    raise ValueError("OOXML 解压预算或压缩比异常") from exc
                members: dict[str, bytes] = {}
                for info in infos:
                    name = info.filename
                    if stat.S_ISLNK((info.external_attr >> 16) & 0xFFFF):
                        raise ValueError("ZIP 不允许符号链接成员")
                    if name.endswith("/") and info.is_dir():
                        continue
                    if (
                        not name
                        or name != info.orig_filename
                        or name.startswith("/")
                        or "\\" in name
                        or any(part in {"", ".", ".."} for part in name.split("/"))
                    ):
                        raise ValueError("ZIP 成员路径非法")
                    members[name] = archive.read(info)
        except (zipfile.BadZipFile, EOFError, OSError, zlib.error) as exc:
            raise ValueError("ZIP 结构无效") from exc
        active_prefixes = (
            "word/vbaproject",
            "word/activex/",
            "word/embeddings/",
            "word/oleobject",
            "xl/macrosheets/",
            "xl/embeddings/",
            "xl/activex/",
        )
        dropped = {
            name
            for name in members
            if name.casefold().startswith(active_prefixes)
            or name.casefold().endswith(("vbaproject.bin", "vbadata.xml"))
        }
        if dropped:
            for name in dropped:
                members.pop(name, None)
            removed.append(
                "macro"
                if any("vbaproject" in name.casefold() or "vbadata" in name.casefold() for name in dropped)
                else "embedded_active"
            )
            if any("embeddings/" in name.casefold() or "oleobject" in name.casefold() for name in dropped) and "ole_object" not in removed:
                removed.append("ole_object")
        # A relationship part whose source part is gone is not a valid OPC
        # package member anymore; remove the orphan instead of weakening the
        # strict post-sanitize verifier.
        for name in list(members):
            if not name.endswith(".rels") or name == "_rels/.rels":
                continue
            if "/_rels/" in name:
                prefix, rest = name.split("/_rels/", 1)
                source = f"{prefix}/{rest[: -len('.rels')]}"
            elif name.startswith("_rels/"):
                source = name[len("_rels/") : -len(".rels")]
            else:
                continue
            if source not in members:
                members.pop(name, None)
        # Strip stateful control and OLE elements, preserving visible static text.
        for name in list(members):
            lower = name.casefold()
            if not lower.endswith(".xml") or lower.startswith(("word/vba", "word/activex")):
                continue
            if len(members[name]) > 8 * 1024 * 1024:
                raise ValueError("OOXML XML 部件超过上限")
            raw_xml = members[name]
            was_utf16 = raw_xml.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw_xml
            text = _decode_xml_bytes(raw_xml)
            if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
                raise ValueError("OOXML XML 禁止 DTD/实体")
            try:
                _safe_xml_fromstring(text)
            except Exception as exc:
                raise ValueError("OOXML XML 解析失败") from exc
            updated = re.sub(r"<w:control\b[^>]*>.*?</w:control>", "", text, flags=re.S | re.I)
            updated = re.sub(r"<w:activeX\b[^>]*/>|<w:activeX\b[^>]*>.*?</w:activeX>", "", updated, flags=re.S | re.I)
            before_ole = updated
            updated = re.sub(
                r"<o:OLEObject\b[^>]*/>|<o:OLEObject\b[^>]*>.*?</o:OLEObject>", "", updated, flags=re.S | re.I
            )
            updated = re.sub(r"<w:object\b[^>]*>.*?</w:object>|<w:object\b[^>]*/>", "", updated, flags=re.S | re.I)
            if updated != before_ole and "ole_object" not in removed:
                removed.append("ole_object")
            dangerous_field = re.compile(r"DDEAUTO?|INCLUDETEXT|INCLUDEPICTURE|\bLINK\b|\bIMPORT\b", re.I)
            joined_instr = html.unescape(
                "".join(re.findall(r"<w:instrText\b[^>]*>(.*?)</w:instrText>", updated, flags=re.S | re.I))
            )
            scan_text = html.unescape(updated)
            if dangerous_field.search(scan_text) or dangerous_field.search(joined_instr):
                updated = re.sub(r"<w:fldSimple\b[^>]*/>", "", updated, flags=re.S | re.I)
                updated = re.sub(r"<w:fldSimple\b[^>]*>.*?</w:fldSimple>", "", updated, flags=re.S | re.I)
                updated = re.sub(r"<w:instrText\b[^>]*>.*?</w:instrText>", "", updated, flags=re.S | re.I)
                updated = re.sub(r"<w:instrText\b[^>]*/>", "", updated, flags=re.S | re.I)
                if "unsafe_field" not in removed:
                    removed.append("unsafe_field")
            if updated != text or was_utf16:
                # UTF-16 declarations must not survive a UTF-8 re-encoding.
                updated = re.sub(
                    r'(<\?xml\b[^>]*\bencoding\s*=\s*["\'])[^"\']*(["\'])',
                    r"\1UTF-8\2",
                    updated,
                    flags=re.I,
                )
                members[name] = updated.encode("utf-8")
                if "activex" not in removed:
                    removed.append("activex")
        # Remove external relationships everywhere and references to dropped parts.
        removed_targets = {name.removeprefix("/") for name in dropped}
        for name in list(members):
            if not name.endswith(".rels"):
                continue
            text = _decode_xml_bytes(members[name])
            try:
                root = _safe_xml_fromstring(text)
            except ET.ParseError as exc:
                raise ValueError("关系文件损坏") from exc
            changed = False
            external_removed = False
            source_part = None
            if "/_rels/" in name:
                prefix, rest = name.split("/_rels/", 1)
                source_part = f"{prefix}/{rest[: -len('.rels')]}"
            elif name.startswith("_rels/"):
                source_part = name[len("_rels/") : -len(".rels")]
            base = posixpath.dirname(source_part or "")
            for parent in list(root):
                raw_target = parent.attrib.get("Target") or ""
                target_text = raw_target.replace("\\", "/")
                absolute = target_text.startswith("/")
                if absolute:
                    target = posixpath.normpath(target_text.lstrip("/"))
                else:
                    target = posixpath.normpath(posixpath.join(base, target_text))
                external = parent.attrib.get("TargetMode") == "External" or bool(urlsplit(raw_target).scheme)
                if external:
                    root.remove(parent)
                    external_removed = True
                    changed = True
                elif target in removed_targets:
                    root.remove(parent)
                    changed = True
            if changed:
                ET.register_namespace("", _REL_NS)
                members[name] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
                if external_removed and "external_link" not in removed:
                    removed.append("external_link")
        # Remove content-type overrides for dropped parts and demote docm main type.
        if "[Content_Types].xml" in members:
            text = members["[Content_Types].xml"].decode("utf-8-sig")
            for target in removed_targets:
                text = re.sub(r"<Override\b[^>]*PartName=\"/" + re.escape(target) + r"\"[^>]*/>", "", text, flags=re.I)
            text = text.replace(
                "application/vnd.ms-word.document.macroEnabled.main+xml",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
            )
            members["[Content_Types].xml"] = text.encode("utf-8")
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, strict_timestamps=False) as archive:
            for name in sorted(members):
                archive.writestr(name, members[name])
        sanitized = output.getvalue()
        with zipfile.ZipFile(io.BytesIO(sanitized)) as archive:
            issue = cls.validate_ooxml_archive(
                archive,
                max_expanded_bytes=max_expanded_bytes,
                allow_external_hyperlinks=True,
            )
            if issue is not None:
                raise ValueError(issue.detail)
        return sanitized, list(dict.fromkeys(removed))

    @classmethod
    def validate_ooxml_archive(
        cls,
        archive: zipfile.ZipFile,
        *,
        max_expanded_bytes: int = DEFAULT_MAX_EXPANDED_BYTES,
        allow_external_hyperlinks: bool = False,
        ignored_hyperlinks: list[str] | None = None,
        allow_active_members: bool = False,
        allow_missing_targets: bool = False,
    ) -> ParseIssue | None:
        """Shared strict ZIP/OOXML checks used by every trusted entry point.

        Names are validated from ``infolist()`` before any set folding or read;
        duplicate/case-colliding members, unsafe paths, macro/ActiveX/external
        links and relationship source/target ambiguities are all fail-closed.
        """
        try:
            infos = archive.infolist()
        except Exception:
            return ParseIssue(code="ZIP_INVALID", detail="ZIP 目录不可读取", blocking=True)
        if len(infos) > 100_000:
            return ParseIssue(code="ZIP_BOMB_SUSPECTED", detail="ZIP 成员数量超限", blocking=True)
        names: set[str] = set()
        folded: set[str] = set()
        for info in infos:
            name = info.filename
            if stat.S_ISLNK((info.external_attr >> 16) & 0xFFFF):
                return ParseIssue(code="ZIP_INVALID", detail="ZIP 不允许符号链接成员", blocking=True)
            if name.endswith("/") and info.is_dir():
                continue
            if (
                not name
                or name != info.orig_filename
                or name.startswith("/")
                or "\\" in name
                or any(part in {"", ".", ".."} for part in name.split("/"))
                or _BAD_PERCENT.search(name)
                or _UNSAFE_PERCENT.search(name)
                or any(unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Co", "Cn"} for ch in name)
            ):
                return ParseIssue(code="ZIP_INVALID", detail="ZIP 成员路径非法", blocking=True)
            folded_name = name.casefold()
            if name in names or folded_name in folded:
                return ParseIssue(code="ZIP_INVALID", detail="ZIP 成员名称重复或大小写冲突", blocking=True)
            names.add(name)
            folded.add(folded_name)
            lower = folded_name
            if lower.startswith("xl/externallinks/"):
                return ParseIssue(code="EXTERNAL_RELATIONSHIP", detail="XLSX 含外部链接", blocking=True)
            if not allow_active_members and (
                lower.startswith(("word/vbaproject", "word/embeddings/", "word/activex/", "word/oleobject"))
                or lower.startswith(("xl/macrosheets/", "xl/embeddings/", "xl/activex/"))
                or lower.endswith(("vbaproject.bin", "vbadata.xml"))
                or "oleobject" in lower
            ):
                return ParseIssue(code="MACRO_OR_EMBEDDED_OBJECT", detail="OOXML 含宏/嵌入对象/ActiveX", blocking=True)
        try:
            verify_members(archive, infos, max_bytes=max_expanded_bytes, max_ratio=_MAX_COMPRESSION_RATIO)
        except ZipBudgetExceeded as exc:
            detail = "OOXML 解压预算超限" if exc.size_limit else "OOXML 解压预算或压缩比异常"
            return ParseIssue(code="ZIP_BOMB_SUSPECTED", detail=detail, blocking=True)
        except (zipfile.BadZipFile, EOFError, OSError, ValueError, NotImplementedError, zlib.error):
            return ParseIssue(code="ZIP_INVALID", detail="ZIP 成员完整性校验失败", blocking=True)
        return cls._validate_relationships(
            archive,
            names,
            allow_external_hyperlinks=allow_external_hyperlinks,
            ignored_hyperlinks=ignored_hyperlinks,
            allow_missing_targets=allow_missing_targets,
        )

    @staticmethod
    def _validate_relationships(
        archive: zipfile.ZipFile,
        names: set[str],
        *,
        allow_external_hyperlinks: bool = False,
        ignored_hyperlinks: list[str] | None = None,
        allow_missing_targets: bool = False,
    ) -> ParseIssue | None:
        import xml.etree.ElementTree as ET

        for name in sorted(names):
            if not name.lower().endswith(".rels"):
                continue
            if not name.endswith(".rels"):
                return ParseIssue(
                    code="RELATIONSHIP_INVALID",
                    detail="关系部件扩展名必须为小写 .rels",
                    blocking=True,
                )
            source_part: str | None = None
            if name == "_rels/.rels":
                source_part = None
            elif name.startswith("_rels/") and "/" not in name[len("_rels/") : -len(".rels")]:
                source_part = name[len("_rels/") : -len(".rels")]
            elif "/_rels/" in name:
                prefix, rest = name.split("/_rels/", 1)
                if not prefix or "/" in rest[: -len(".rels")] or not rest.endswith(".rels"):
                    return ParseIssue(
                        code="RELATIONSHIP_INVALID",
                        detail="关系部件路径非法",
                        blocking=True,
                    )
                source_part = f"{prefix}/{rest[: -len('.rels')]}"
            else:
                return ParseIssue(
                    code="RELATIONSHIP_INVALID",
                    detail="关系部件路径非法",
                    blocking=True,
                )
            if source_part is not None and (
                not source_part or source_part.lower().endswith(".rels") or source_part not in names
            ):
                if allow_missing_targets:
                    continue
                return ParseIssue(
                    code="RELATIONSHIP_INVALID",
                    detail="关系来源部件不存在",
                    blocking=True,
                )
            try:
                if archive.getinfo(name).file_size > 2 * 1024 * 1024:
                    return ParseIssue(code="RELATIONSHIP_INVALID", detail="关系文件超过上限", blocking=True)
                text = archive.read(name).decode("utf-8-sig")
                if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
                    return ParseIssue(code="RELATIONSHIP_INVALID", detail="关系文件禁止 DTD/实体", blocking=True)
                root = ET.fromstring(text)
            except Exception:
                return ParseIssue(code="RELATIONSHIP_INVALID", detail="关系文件无法严格解析", blocking=True)
            if root.tag != f"{{{_REL_NS}}}Relationships":
                return ParseIssue(code="RELATIONSHIP_INVALID", detail="关系文件命名空间或根元素非法", blocking=True)
            seen_ids: set[str] = set()
            for rel in list(root):
                if rel.tag != f"{{{_REL_NS}}}Relationship":
                    return ParseIssue(code="RELATIONSHIP_INVALID", detail="关系元素非法", blocking=True)
                attrs = dict(rel.attrib)
                if not {"Id", "Type", "Target"} <= set(attrs):
                    return ParseIssue(code="RELATIONSHIP_INVALID", detail="关系缺少必要属性", blocking=True)
                if set(attrs) - {"Id", "Type", "Target", "TargetMode"}:
                    return ParseIssue(code="RELATIONSHIP_INVALID", detail="关系含未知属性", blocking=True)
                rel_id = attrs["Id"]
                if not rel_id or rel_id in seen_ids:
                    return ParseIssue(code="RELATIONSHIP_INVALID", detail="关系 ID 重复或为空", blocking=True)
                seen_ids.add(rel_id)
                mode = attrs.get("TargetMode", "Internal")
                if mode != "Internal":
                    hyperlink_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
                    target_value = attrs["Target"]
                    if (
                        allow_external_hyperlinks
                        and mode == "External"
                        and attrs.get("Type") == hyperlink_type
                        and _valid_hyperlink_target(target_value)
                    ):
                        if ignored_hyperlinks is not None:
                            ignored_hyperlinks.append(target_value)
                        continue
                    return ParseIssue(code="EXTERNAL_RELATIONSHIP", detail=f"OOXML 含外部关系: {name}", blocking=True)
                target = attrs["Target"]
                absolute = target.startswith("/")
                candidate = target.lstrip("/") if absolute else target
                if _unsafe_internal_target(candidate):
                    return ParseIssue(code="RELATIONSHIP_INVALID", detail="关系目标含编码/分隔符歧义", blocking=True)
                parsed = urlsplit(target)
                if parsed.scheme or parsed.netloc:
                    return ParseIssue(code="EXTERNAL_RELATIONSHIP", detail=f"OOXML 含外部目标: {name}", blocking=True)
                if absolute:
                    normalized = posixpath.normpath(candidate.replace("\\", "/"))
                elif name == "_rels/.rels":
                    base = ""
                    normalized = posixpath.normpath(posixpath.join(base, candidate.replace("\\", "/")))
                elif "/_rels/" in name:
                    base = posixpath.dirname(source_part or "")
                    normalized = posixpath.normpath(posixpath.join(base, candidate.replace("\\", "/")))
                else:
                    normalized = posixpath.normpath(candidate.replace("\\", "/"))
                if normalized.startswith("../") or normalized == ".." or normalized.startswith("/"):
                    return ParseIssue(code="RELATIONSHIP_INVALID", detail="关系目标越出包根", blocking=True)
                if normalized not in names and not allow_missing_targets:
                    return ParseIssue(code="RELATIONSHIP_INVALID", detail="关系目标不在包内", blocking=True)
        return None

    def _parse_legacy(
        self,
        display_name: str,
        data: bytes,
        ext: str,
        *,
        allow_external_hyperlinks: bool = False,
        max_bytes: int | None = None,
        max_expanded_bytes: int,
        timeout: float | None = None,
        deadline_monotonic: float | None = None,
    ) -> tuple[list[ParsedUnit], list[ParseIssue]]:
        """.doc / .wps / .rtf / .xls via the offline LibreOffice sandbox.

        ZIP-based ``.wps`` files are OOXML already; they are sanitized and
        parsed like ``.docx`` instead of being sent through conversion.
        """
        from core.security.word_cfb import MAGIC

        suffix = str(ext or "").lower()
        is_zip_wps = suffix == ".wps" and data.startswith(b"PK\x03\x04")
        if not is_zip_wps:
            if suffix == ".rtf":
                if data[:64].lstrip()[:5] != b"{\\rtf":
                    return [], [ParseIssue(code="TYPE_MISMATCH", detail=".rtf 文件 RTF 魔数不匹配", blocking=True)]
            elif not data.startswith(MAGIC):
                return [], [
                    ParseIssue(
                        code="TYPE_MISMATCH",
                        detail=f"{suffix} 文件 OLE2 魔数不匹配",
                        blocking=True,
                    )
                ]
        derived_suffix = ".docx" if suffix in {".doc", ".wps", ".rtf"} else ".xlsx"
        if is_zip_wps:
            converted = data
        else:
            if timeout is not None and float(timeout) <= 0:
                return [], [ParseIssue(code="TIMEOUT", detail=f"{suffix} 转换超时", blocking=True)]
            try:
                effective = min(90.0, float(timeout)) if timeout is not None else 90.0
                if suffix == ".doc":
                    from core.services.lo_worker import convert_doc_to_docx

                    converted = (
                        convert_doc_to_docx(data, timeout=effective)
                        if timeout is not None
                        else convert_doc_to_docx(data)
                    )
                    derived_suffix = ".docx"
                else:
                    from core.services.lo_worker import convert_legacy_office

                    converted, derived_suffix = convert_legacy_office(data, suffix, timeout=effective)
            except ValueError:
                return [], [
                    ParseIssue(
                        code="ACTIVE_CONTENT_REJECTED",
                        detail=f"{suffix} 文件结构或活动内容未通过安全检查",
                        blocking=True,
                    )
                ]
            except TimeoutError:
                return [], [ParseIssue(code="TIMEOUT", detail=f"{suffix} 转换超时", blocking=True)]
            except RuntimeError as exc:
                code = str(exc)
                return [], [
                    ParseIssue(
                        code=code if code in {"CONVERTER_UNAVAILABLE", "CONVERT_FAILED"} else "CONVERT_FAILED",
                        detail=f"{suffix} 转换不可用或失败，请另存为 {derived_suffix}",
                        blocking=True,
                    )
                ]
        iso_timeout: float | None = None
        if deadline_monotonic is not None:
            remaining = deadline_monotonic - time.monotonic()
            if remaining <= 0:
                return [], [ParseIssue(code="PARSE_TIMEOUT", detail="解析超时", blocking=True)]
            iso_timeout = min(120.0, remaining)
        issues_note = ""
        if derived_suffix == ".docx":
            try:
                converted, removed = self.sanitize_word_ooxml(converted, max_expanded_bytes=max_expanded_bytes)
            except ValueError:
                # A converter output that is not a valid package is reported by
                # the isolated parser below instead of being pre-judged here.
                removed = []
            if any(item in {"macro", "embedded_active", "activex"} for item in removed):
                issues_note = f"已从 {suffix} 派生文档剥离宏/嵌入交互对象后解析"
        units, issues = self._parse_isolated(
            Path(display_name).with_suffix(derived_suffix).name,
            derived_suffix,
            converted,
            allow_external_hyperlinks=False,
            max_bytes=max(len(converted), max_bytes or 0),
            max_expanded_bytes=max_expanded_bytes,
            timeout=iso_timeout,
        )
        if issues_note:
            issues.append(ParseIssue(code="SANITIZED_ACTIVE_CONTENT", detail=issues_note, blocking=False))
        if units:
            issues.append(
                ParseIssue(
                    code="DERIVED_FROM_DOC" if suffix == ".doc" else "DERIVED_FROM_LEGACY_FORMAT",
                    detail=f"已从 {suffix} 受控派生 {derived_suffix} 后解析；原件 SHA-256 保持不变",
                    blocking=False,
                )
            )
        return units, issues

    def _parse_doc(
        self,
        display_name: str,
        data: bytes,
        *,
        max_expanded_bytes: int,
        timeout: float | None = None,
        deadline_monotonic: float | None = None,
    ) -> tuple[list[ParsedUnit], list[ParseIssue]]:
        """Backward-compatible ``.doc`` entry point."""
        return self._parse_legacy(
            display_name,
            data,
            ".doc",
            max_expanded_bytes=max_expanded_bytes,
            timeout=timeout,
            deadline_monotonic=deadline_monotonic,
        )

    def _parse_image(self, data: bytes) -> tuple[list[ParsedUnit], list[ParseIssue]]:
        is_png = data.startswith(b"\x89PNG\r\n\x1a\n")
        is_jpeg = data.startswith(b"\xff\xd8\xff")
        if not (is_png or is_jpeg):
            return [], [ParseIssue(code="TYPE_MISMATCH", detail="图片魔数不匹配 PNG/JPEG", blocking=True)]
        try:
            import warnings

            from PIL import Image, ImageOps

            Image.MAX_IMAGE_PIXELS = 25_000_000
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data), formats=("PNG", "JPEG")) as probe:
                    if getattr(probe, "n_frames", 1) > 1:
                        return [], [ParseIssue(code="IMAGE_CORRUPT", detail="禁止动画/多帧图片", blocking=True)]
                    width, height = probe.size
                    if width * height > 25_000_000:
                        return [], [ParseIssue(code="LIMIT_PIXELS", detail="图片像素超过上限", blocking=True)]
                    probe.verify()
                with Image.open(io.BytesIO(data), formats=("PNG", "JPEG")) as image:
                    ImageOps.exif_transpose(image).load()
                    width, height = image.size
        except Exception as exc:
            return [], [ParseIssue(code="IMAGE_CORRUPT", detail=f"图片解码失败: {type(exc).__name__}", blocking=True)]
        return [], [
            ParseIssue(
                code="IMAGE_ONLY",
                detail=f"图片资料 {width}×{height}，无文本层，需人工查看或启用 OCR",
                blocking=False,
            )
        ]

    @staticmethod
    def _pdf_line_layout_meta(text: str, spans: list[tuple[float, float, float, str]]) -> dict[str, Any]:
        """Map extracted PDF lines to baseline Y/font-size metrics for hard-break detection."""
        if not text or not spans:
            return {}
        rows: list[list[Any]] = []
        for y_coord, x_coord, size, compact_part in spans:
            if rows and abs(rows[-1][0] - y_coord) <= 2.5:
                rows[-1][1].append((x_coord, y_coord, size, compact_part))
            else:
                rows.append([y_coord, [(x_coord, y_coord, size, compact_part)]])
        visual_rows: list[tuple[float, float, str]] = []
        for _y, items in rows:
            y_avg = sum(item[1] for item in items) / len(items)
            fs_avg = sum(item[2] for item in items) / len(items)
            joined = "".join(item[3] for item in items)
            visual_rows.append((round(y_avg, 2), round(fs_avg, 2), joined))
        layouts: list[dict[str, Any]] = []
        cursor = 0
        for raw_line in text.splitlines():
            compact_line = re.sub(r"\s+", "", raw_line)
            if not compact_line:
                continue
            matched: tuple[float, float] | None = None
            for idx in range(cursor, min(len(visual_rows), cursor + 8)):
                row_y, row_fs, row_text = visual_rows[idx]
                if compact_line in row_text or row_text in compact_line or compact_line[:8] in row_text:
                    matched = (row_y, row_fs)
                    cursor = idx + 1
                    break
            if matched is not None:
                layouts.append({"c": compact_line[:64], "y": matched[0], "fs": matched[1]})
            else:
                layouts.append({"c": compact_line[:64], "y": None, "fs": 11.0})
        return {"line_layouts": layouts} if layouts else {}

    @staticmethod
    def _pdf_page_image_count(page: Any) -> int:
        """Count raster images declared on a page without decoding pixels."""
        try:
            resources = page.get("/Resources")
        except Exception:
            resources = None

        def walk(node: Any, depth: int) -> int:
            if depth > 4 or node is None:
                return 0
            try:
                resolved = node.get_object() if hasattr(node, "get_object") else node
                xobjects = resolved.get("/XObject")
            except Exception:
                return 0
            if xobjects is None:
                return 0
            try:
                xobjects = xobjects.get_object() if hasattr(xobjects, "get_object") else xobjects
            except Exception:
                return 0
            total = 0
            try:
                items = list(xobjects.items())
            except Exception:
                return 0
            for _name, ref in items:
                try:
                    obj = ref.get_object() if hasattr(ref, "get_object") else ref
                    subtype = str(obj.get("/Subtype") or "")
                except Exception:
                    continue
                if subtype == "/Image":
                    total += 1
                elif subtype == "/Form":
                    total += walk(obj.get("/Resources"), depth + 1)
            return total

        return walk(resources, 0)

    @classmethod
    def _pdf_page_images(cls, page: Any, page_no: int) -> list[dict[str, Any]]:
        """Decode page raster images with the per-image size/pixel budget."""
        records: list[dict[str, Any]] = []
        try:
            images = list(page.images)
        except Exception:
            return records
        for order, image_file in enumerate(images, start=1):
            try:
                blob = bytes(image_file.data)
            except Exception:
                continue
            dims = _probe_image_dimensions(blob)
            if dims is None:
                continue
            records.append(
                {
                    "media_path": str(getattr(image_file, "name", "") or f"page{page_no}-image{order}"),
                    "image_sha256": hashlib.sha256(blob).hexdigest(),
                    "width_px": dims[0],
                    "height_px": dims[1],
                }
            )
        return records

    @staticmethod
    def _compress_page_ranges(pages: list[int]) -> str:
        ordered = sorted({int(page) for page in pages if int(page) > 0})
        if not ordered:
            return ""
        parts: list[str] = []
        start = previous = ordered[0]
        for page in ordered[1:]:
            if page == previous + 1:
                previous = page
                continue
            parts.append(f"{start}" if start == previous else f"{start}–{previous}")
            start = previous = page
        parts.append(f"{start}" if start == previous else f"{start}–{previous}")
        return "、".join(f"第{part}页" for part in parts)

    def _parse_pdf(self, data: bytes) -> tuple[list[ParsedUnit], list[ParseIssue]]:
        if not data.startswith(b"%PDF-"):
            return [], [ParseIssue(code="INVALID_MAGIC", detail="PDF 魔数不匹配", blocking=True)]
        try:
            from pypdf import PdfReader
        except ImportError:
            return [], [ParseIssue(code="PARSER_UNAVAILABLE", detail="pypdf 未安装", blocking=True)]
        try:
            reader = PdfReader(io.BytesIO(data), strict=False)
            if reader.is_encrypted:
                return [], [ParseIssue(code="ENCRYPTED_DOCUMENT", detail="PDF 已加密", blocking=True)]
            if len(reader.pages) > 5000:
                return [], [ParseIssue(code="PAGE_BUDGET_EXCEEDED", detail="PDF 页数超限", blocking=True)]
            units: list[ParsedUnit] = []
            issues: list[ParseIssue] = []
            scanned_pages: list[int] = []
            embedded_total = 0
            image_index = 0
            section_path = ""
            for index, page in enumerate(reader.pages, start=1):
                spans: list[tuple[float, float, float, str]] = []

                def _visit_pdf_text(
                    text_part: str,
                    _cm: Any,
                    tm: Any,
                    _font_dict: Any,
                    font_size: Any,
                    collector: list[tuple[float, float, float, str]] = spans,
                ) -> None:
                    if not text_part or not text_part.strip():
                        return
                    try:
                        y_coord = float(tm[5])
                        x_coord = float(tm[4])
                        size = float(font_size or 11.0)
                    except (TypeError, ValueError, IndexError):
                        return
                    compact_part = re.sub(r"\s+", "", text_part)
                    if compact_part:
                        collector.append((y_coord, x_coord, size if size > 0 else 11.0, compact_part))

                try:
                    text = page.extract_text(visitor_text=_visit_pdf_text) or ""
                except Exception as exc:
                    issues.append(
                        ParseIssue(
                            code="PAGE_EXTRACTION_FAILED",
                            detail=f"第 {index} 页提取失败: {type(exc).__name__}",
                            blocking=False,
                        )
                    )
                    text = ""
                stripped_len = len(text.strip())
                if stripped_len >= _MIN_PDF_TEXT_CHARS:
                    for line in text.splitlines():
                        candidate = re.sub(r"\s+", " ", line).strip()
                        if candidate and len(candidate) <= 48 and _DOCX_HEADING_RE.match(candidate):
                            section_path = candidate[:120]
                            break
                image_count = self._pdf_page_image_count(page)
                embedded: list[dict[str, Any]] = []
                if image_count and embedded_total < MAX_EMBEDDED_IMAGES:
                    for record in self._pdf_page_images(page, index)[: MAX_EMBEDDED_IMAGES - embedded_total]:
                        image_index += 1
                        embedded_total += 1
                        nearby = text.strip().splitlines()[-1][:80] if text.strip() else ""
                        record.update(
                            {
                                "image_index": image_index,
                                "section_path": section_path or f"第{index}页",
                                "nearby_heading": section_path or "",
                                "nearby_caption": nearby,
                                "block_index": index,
                                "page_no": index,
                            }
                        )
                        embedded.append(record)
                if stripped_len < _MIN_PDF_TEXT_CHARS:
                    if image_count:
                        scanned_pages.append(index)
                        units.append(
                            ParsedUnit(
                                page_or_section=f"第{index}页",
                                raw_text="",
                                ordinal=len(units) + 1,
                                meta={
                                    "block_type": "scanned_page",
                                    "page_no": index,
                                    "needs_ocr": True,
                                    "image_count": image_count,
                                    "embedded_images": embedded,
                                },
                            )
                        )
                        continue
                    if text.strip():
                        units.append(
                            ParsedUnit(
                                page_or_section=f"第{index}页",
                                raw_text=text,
                                ordinal=len(units) + 1,
                                meta={"block_type": "text", "page_no": index},
                            )
                        )
                    else:
                        issues.append(
                            ParseIssue(
                                code="SCANNED_PAGE_OR_EMPTY",
                                detail=f"第 {index} 页无可提取文本，需人工核验",
                                blocking=False,
                            )
                        )
                    continue
                anchors = [
                    format_embedded_image_anchor(
                        int(record["image_index"]),
                        str(record["image_sha256"]),
                        str(record["section_path"]),
                        int(record["width_px"]),
                        int(record["height_px"]),
                        str(record["nearby_caption"]),
                    )
                    for record in embedded
                ]
                raw_text = "\n".join([text, *anchors]) if anchors else text
                line_meta = self._pdf_line_layout_meta(text, spans)
                meta = dict(line_meta)
                if embedded:
                    meta["embedded_images"] = embedded
                units.append(
                    ParsedUnit(
                        page_or_section=f"第{index}页",
                        raw_text=raw_text,
                        ordinal=len(units) + 1,
                        meta=meta,
                    )
                )
            if scanned_pages:
                issues.append(
                    ParseIssue(
                        code="SCANNED_PAGE_UNOCR",
                        detail=f"检出 {len(scanned_pages)} 页扫描图（{self._compress_page_ranges(scanned_pages)}）"
                        "无可提取文本层，需启用视觉/OCR 或人工核验",
                        blocking=False,
                    )
                )
            return units, issues
        except Exception as exc:
            return [], [ParseIssue(code="PDF_PARSE_FAILED", detail=type(exc).__name__, blocking=True)]

    def _parse_xlsx(
        self,
        data: bytes,
        *,
        max_expanded_bytes: int,
        allow_external_hyperlinks: bool = False,
    ) -> tuple[list[ParsedUnit], list[ParseIssue]]:
        """Parse an untrusted XLSX with OPC/XML/formula/macro controls."""
        import posixpath
        import xml.etree.ElementTree as ET

        if not data.startswith(b"PK\x03\x04"):
            return [], [ParseIssue(code="INVALID_MAGIC", detail="XLSX 魔数不匹配", blocking=True)]
        ns = {
            "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
            "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
            "p": "http://schemas.openxmlformats.org/package/2006/relationships",
        }
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                ignored_hyperlinks: list[str] = []
                issue = self.validate_ooxml_archive(
                    archive,
                    max_expanded_bytes=max_expanded_bytes,
                    allow_external_hyperlinks=allow_external_hyperlinks,
                    ignored_hyperlinks=ignored_hyperlinks,
                )
                if issue is not None:
                    return [], [issue]
                names = {info.filename for info in archive.infolist()}
                if "xl/workbook.xml" not in names:
                    return [], [ParseIssue(code="XLSX_PARSE_FAILED", detail="XLSX 缺少 workbook.xml", blocking=True)]
                for part in names:
                    if not part.lower().endswith(".xml"):
                        continue
                    if archive.getinfo(part).file_size > 8 * 1024 * 1024:
                        return [], [
                            ParseIssue(code="XLSX_PARSE_FAILED", detail=f"XLSX XML 部件超过上限: {part}", blocking=True)
                        ]
                    part_text = archive.read(part).decode("utf-8-sig")
                    if "<!DOCTYPE" in part_text.upper() or "<!ENTITY" in part_text.upper():
                        return [], [
                            ParseIssue(code="XML_INVALID", detail=f"XLSX XML 禁止 DTD/实体: {part}", blocking=True)
                        ]

                def read_xml(part: str) -> ET.Element:
                    raw = archive.read(part)
                    text = raw.decode("utf-8-sig")
                    upper = text.upper()
                    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
                        raise ValueError("XLSX XML 禁止 DTD/实体")
                    return ET.fromstring(text)

                shared: list[str] = []
                if "xl/sharedStrings.xml" in names:
                    root = read_xml("xl/sharedStrings.xml")
                    for item in root.findall("m:si", ns):
                        shared.append("".join(node.text or "" for node in item.iterfind(".//m:t", ns)))
                workbook = read_xml("xl/workbook.xml")
                rels: dict[str, str] = {}
                if "xl/_rels/workbook.xml.rels" in names:
                    rel_root = read_xml("xl/_rels/workbook.xml.rels")
                    for rel in rel_root.findall("p:Relationship", ns):
                        target = str(rel.attrib.get("Target", ""))
                        if target.startswith("/"):
                            target = target.lstrip("/")
                        else:
                            target = posixpath.normpath(posixpath.join("xl", target))
                        rels[str(rel.attrib.get("Id", ""))] = target
                units: list[ParsedUnit] = []
                ordinal = 0
                for sheet in workbook.findall("m:sheets/m:sheet", ns):
                    name = str(sheet.attrib.get("name", "Sheet"))
                    rel_id = sheet.attrib.get(
                        "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id", ""
                    )
                    target = rels.get(rel_id, "")
                    if target not in names:
                        return [], [
                            ParseIssue(code="XLSX_PARSE_FAILED", detail=f"工作表关系目标无效: {name}", blocking=True)
                        ]
                    sheet_root = read_xml(target)
                    formulas = sheet_root.findall(".//m:f", ns)
                    if formulas:
                        from core.services.excel_export import is_safe_formula

                        for formula in formulas:
                            expression = "=" + (formula.text or "")
                            if not is_safe_formula(expression):
                                return [], [
                                    ParseIssue(
                                        code="FORMULA_INJECTION_BLOCKED",
                                        detail=f"工作表 {name} 含未授权公式，拒绝导入",
                                        blocking=True,
                                    )
                                ]
                    lines: list[str] = []
                    for row in sheet_root.findall("m:sheetData/m:row", ns):
                        values: dict[int, str] = {}
                        for cell in row.findall("m:c", ns):
                            ref = str(cell.attrib.get("r", ""))
                            letters = "".join(ch for ch in ref if ch.isalpha())
                            col = 0
                            for ch in letters:
                                col = col * 26 + (ord(ch.upper()) - 64)
                            index = max(col - 1, 0)
                            kind = cell.attrib.get("t", "")
                            if kind == "s":
                                raw_value = cell.findtext("m:v", default="", namespaces=ns)
                                try:
                                    value = shared[int(raw_value)]
                                except (ValueError, IndexError):
                                    value = ""
                            elif kind == "inlineStr":
                                value = "".join(node.text or "" for node in cell.iterfind(".//m:t", ns))
                            elif kind == "b":
                                value = "TRUE" if cell.findtext("m:v", default="0", namespaces=ns) == "1" else "FALSE"
                            else:
                                value = cell.findtext("m:v", default="", namespaces=ns)
                            values[index] = str(value).strip()
                        if values:
                            lines.append(" | ".join(values.get(index, "") for index in range(max(values) + 1)))
                    if lines:
                        ordinal += 1
                        units.append(
                            ParsedUnit(page_or_section=f"工作表:{name}", raw_text="\n".join(lines), ordinal=ordinal)
                        )
                if not units:
                    return [], [ParseIssue(code="NO_EXTRACTABLE_TEXT", detail="XLSX 无可提取文本", blocking=False)]
                if ignored_hyperlinks:
                    distinct = len(dict.fromkeys(ignored_hyperlinks))
                    issues: list[ParseIssue] = [
                        ParseIssue(
                            code="EXTERNAL_HYPERLINK_IGNORED",
                            detail=f"已读取表格文字，忽略 {distinct} 个只读外部超链接（未发起网络访问）",
                            blocking=False,
                        )
                    ]
                    return units, issues
                return units, []
        except (zipfile.BadZipFile, KeyError, ET.ParseError, UnicodeDecodeError, ValueError) as exc:
            return [], [
                ParseIssue(code="XLSX_PARSE_FAILED", detail=f"XLSX 结构无效: {type(exc).__name__}", blocking=True)
            ]

    @staticmethod
    def _strict_docx_xml(raw: bytes, *, part_name: str) -> Any:
        text = _decode_xml_bytes(raw)
        upper = text.upper()
        if any(token in upper for token in ("<!DOCTYPE", "<!ENTITY", "<!ELEMENT", "<!ATTLIST", "<!NOTATION")):
            raise ValueError(f"{part_name} 禁止 DTD/实体")
        return _safe_xml_fromstring(text)

    @classmethod
    def _docx_style_outlines(cls, archive: zipfile.ZipFile) -> tuple[dict[str, int], dict[str, str]]:
        if "word/styles.xml" not in archive.namelist():
            return {}, {}
        info = archive.getinfo("word/styles.xml")
        if info.file_size > 8 * 1024 * 1024:
            raise ValueError("styles.xml 超过上限")
        root = cls._strict_docx_xml(archive.read("word/styles.xml"), part_name="word/styles.xml")
        raw_outlines: dict[str, int | None] = {}
        based_on: dict[str, str] = {}
        style_names: dict[str, str] = {}
        w_type = f"{{{_W_NS}}}type"
        w_style_id = f"{{{_W_NS}}}styleId"
        w_val = f"{{{_W_NS}}}val"
        for style in root.findall(f"{{{_W_NS}}}style"):
            if style.attrib.get(w_type) != "paragraph":
                continue
            sid = style.attrib.get(w_style_id)
            if not sid:
                continue
            name_el = style.find(f"{{{_W_NS}}}name")
            if name_el is not None and name_el.attrib.get(w_val):
                style_names[sid] = name_el.attrib[w_val]
            base_el = style.find(f"{{{_W_NS}}}basedOn")
            if base_el is not None and base_el.attrib.get(w_val):
                based_on[sid] = base_el.attrib[w_val]
            p_pr = style.find(f"{{{_W_NS}}}pPr")
            ol_el = p_pr.find(f"{{{_W_NS}}}outlineLvl") if p_pr is not None else None
            if ol_el is not None:
                raw_val = (ol_el.attrib.get(w_val) or "").strip()
                if len(raw_val) <= _MAX_GRID_ATTR_LEN and re.fullmatch(r"\d+", raw_val):
                    lvl = int(raw_val)
                    raw_outlines[sid] = lvl if 0 <= lvl <= 8 else None
        resolved: dict[str, int] = {}
        for sid in set(raw_outlines) | set(based_on) | set(style_names):
            cur: str | None = sid
            visited: set[str] = set()
            lvl_found: int | None = None
            while cur and cur not in visited and len(visited) < 16:
                visited.add(cur)
                if cur in raw_outlines:
                    lvl_found = raw_outlines[cur]
                    break
                cur = based_on.get(cur)
            if lvl_found is None:
                for candidate in (sid, style_names.get(sid, "")):
                    match = re.fullmatch(r"(?:heading|标题)\s*([1-9])", candidate.strip(), re.I)
                    if match:
                        lvl_found = int(match.group(1)) - 1
                        break
            if lvl_found is not None:
                resolved[sid] = lvl_found
        return resolved, style_names

    @classmethod
    def _docx_paragraph_text(cls, p_elem: Any, *, sdt_depth: int = 0) -> str:
        chunks: list[str] = []
        w_t = f"{{{_W_NS}}}t"
        w_tab = f"{{{_W_NS}}}tab"
        w_br = f"{{{_W_NS}}}br"
        w_cr = f"{{{_W_NS}}}cr"
        w_nbh = f"{{{_W_NS}}}noBreakHyphen"
        w_sdt = f"{{{_W_NS}}}sdt"
        w_sdt_content = f"{{{_W_NS}}}sdtContent"
        skip_tags = {
            f"{{{_W_NS}}}pPr",
            f"{{{_W_NS}}}rPr",
            f"{{{_W_NS}}}del",
            f"{{{_W_NS}}}delText",
            f"{{{_W_NS}}}moveFrom",
            f"{{{_W_NS}}}instrText",
            f"{{{_W_NS}}}fldChar",
            f"{{{_W_NS}}}sectPr",
            f"{{{_W_NS}}}sdtPr",
            f"{{{_W_NS}}}tbl",
            f"{{{_MC_NS}}}Fallback",
        }

        def _walk(node: Any, depth: int) -> None:
            for child in list(node):
                tag = child.tag
                if tag in skip_tags or tag == f"{{{_W_NS}}}p":
                    continue
                if tag == w_t:
                    chunks.append(child.text or "")
                elif tag == w_tab:
                    chunks.append("\t")
                elif tag in (w_br, w_cr):
                    chunks.append("\n")
                elif tag == w_nbh:
                    chunks.append("-")
                elif tag == w_sdt:
                    if depth >= MAX_DOCX_SDT_DEPTH:
                        raise ValueError("DOCX_SDT_DEPTH_EXCEEDED")
                    for sdt_child in list(child):
                        if sdt_child.tag == w_sdt_content:
                            _walk(sdt_child, depth + 1)
                else:
                    _walk(child, depth)

        _walk(p_elem, sdt_depth)
        return "".join(chunks).strip()

    @classmethod
    def _docx_paragraph_outline(
        cls,
        p_elem: Any,
        style_outlines: dict[str, int],
        style_names: dict[str, str],
    ) -> tuple[int | None, str | None]:
        w_val = f"{{{_W_NS}}}val"
        p_pr = p_elem.find(f"{{{_W_NS}}}pPr")
        if p_pr is None:
            return None, None
        style_el = p_pr.find(f"{{{_W_NS}}}pStyle")
        style_id = style_el.attrib.get(w_val) if style_el is not None else None
        ol_el = p_pr.find(f"{{{_W_NS}}}outlineLvl")
        if ol_el is not None:
            raw_val = (ol_el.attrib.get(w_val) or "").strip()
            if len(raw_val) <= _MAX_GRID_ATTR_LEN and re.fullmatch(r"\d+", raw_val):
                lvl = int(raw_val)
                return (lvl if 0 <= lvl <= 8 else None), style_id
        if style_id and style_id in style_outlines:
            return style_outlines[style_id], style_id
        if style_id:
            for candidate in (style_id, style_names.get(style_id, "")):
                match = re.fullmatch(r"(?:heading|标题)\s*([1-9])", candidate.strip(), re.I)
                if match:
                    return int(match.group(1)) - 1, style_id
        return None, style_id

    @staticmethod
    def _parse_bounded_docx_int(
        elem: Any,
        *,
        min_val: int,
        max_val: int,
        default: int,
        label: str,
    ) -> int:
        if elem is None:
            return default
        raw = elem.attrib.get(f"{{{_W_NS}}}val")
        if raw is None:
            return default
        text = raw.strip()
        if not text:
            return default
        if len(text) > _MAX_GRID_ATTR_LEN or not re.fullmatch(r"[+-]?\d+", text):
            raise ValueError(f"DOCX_GRID_INVALID:{label}")
        try:
            value = int(text)
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"DOCX_GRID_INVALID:{label}") from exc
        if value < min_val or value > max_val:
            raise ValueError(f"DOCX_GRID_LIMIT_EXCEEDED:{label}")
        return value

    @classmethod
    def _docx_cell_text(cls, tc_elem: Any, *, sdt_depth: int = 0) -> str:
        para_texts: list[str] = []
        w_p = f"{{{_W_NS}}}p"
        w_sdt = f"{{{_W_NS}}}sdt"
        w_sdt_content = f"{{{_W_NS}}}sdtContent"

        def _collect(container: Any, depth: int) -> None:
            for child in list(container):
                if child.tag == w_p:
                    text = cls._docx_paragraph_text(child, sdt_depth=depth)
                    if text:
                        para_texts.append(text)
                elif child.tag == w_sdt:
                    if depth >= MAX_DOCX_SDT_DEPTH:
                        raise ValueError("DOCX_SDT_DEPTH_EXCEEDED")
                    for sdt_child in list(child):
                        if sdt_child.tag == w_sdt_content:
                            _collect(sdt_child, depth + 1)

        _collect(tc_elem, sdt_depth)
        return "\n".join(para_texts).strip()

    @classmethod
    def _extract_docx_table_physical(
        cls,
        tbl_elem: Any,
        *,
        sdt_depth: int = 0,
    ) -> tuple[str, list[dict[str, Any]]]:
        w_tbl_grid = f"{{{_W_NS}}}tblGrid"
        w_grid_col = f"{{{_W_NS}}}gridCol"
        w_tr = f"{{{_W_NS}}}tr"
        w_tr_pr = f"{{{_W_NS}}}trPr"
        w_grid_before = f"{{{_W_NS}}}gridBefore"
        w_grid_after = f"{{{_W_NS}}}gridAfter"
        w_tc = f"{{{_W_NS}}}tc"
        w_tc_pr = f"{{{_W_NS}}}tcPr"
        w_grid_span = f"{{{_W_NS}}}gridSpan"
        w_vmerge = f"{{{_W_NS}}}vMerge"
        w_val = f"{{{_W_NS}}}val"

        tbl_grid = tbl_elem.find(w_tbl_grid)
        if tbl_grid is not None and len(tbl_grid.findall(w_grid_col)) > MAX_DOCX_GRID_COLS:
            raise ValueError("DOCX_GRID_LIMIT_EXCEEDED:tblGrid")
        cumulative_projected = 0
        parsed_rows: list[dict[str, Any]] = []
        chunks: list[str] = []
        cursor = 0
        for row_index, tr_elem in enumerate(tbl_elem.findall(w_tr)):
            tr_pr = tr_elem.find(w_tr_pr)
            grid_before = cls._parse_bounded_docx_int(
                tr_pr.find(w_grid_before) if tr_pr is not None else None,
                min_val=0,
                max_val=MAX_DOCX_GRID_COLS,
                default=0,
                label="gridBefore",
            )
            grid_after = cls._parse_bounded_docx_int(
                tr_pr.find(w_grid_after) if tr_pr is not None else None,
                min_val=0,
                max_val=MAX_DOCX_GRID_COLS,
                default=0,
                label="gridAfter",
            )
            tcs = tr_elem.findall(w_tc)
            if len(tcs) > MAX_DOCX_ROW_CELLS:
                raise ValueError("DOCX_GRID_LIMIT_EXCEEDED:row_cells")
            col_cursor = grid_before
            temp_cells: list[dict[str, Any]] = []
            for tc_elem in tcs:
                tc_pr = tc_elem.find(w_tc_pr)
                span = cls._parse_bounded_docx_int(
                    tc_pr.find(w_grid_span) if tc_pr is not None else None,
                    min_val=1,
                    max_val=MAX_DOCX_GRID_COLS,
                    default=1,
                    label="gridSpan",
                )
                if col_cursor + span + grid_after > MAX_DOCX_ROW_CELLS:
                    raise ValueError("DOCX_GRID_LIMIT_EXCEEDED:row_width")
                vm_el = tc_pr.find(w_vmerge) if tc_pr is not None else None
                vmerge_state: str | None = None
                if vm_el is not None:
                    vm_val = (vm_el.attrib.get(w_val) or "").strip().lower()
                    vmerge_state = "restart" if vm_val == "restart" else "continue"
                cell_text = "" if vmerge_state == "continue" else cls._docx_cell_text(tc_elem, sdt_depth=sdt_depth)
                temp_cells.append(
                    {
                        "col": col_cursor,
                        "span": span,
                        "vmerge": vmerge_state,
                        "text": cell_text,
                    }
                )
                col_cursor += span
            projected_width = col_cursor + grid_after
            if projected_width > MAX_DOCX_ROW_CELLS:
                raise ValueError("DOCX_GRID_LIMIT_EXCEEDED:row_width")
            cumulative_projected += max(len(tcs), projected_width)
            if cumulative_projected > MAX_DOCX_TABLE_CELLS:
                raise ValueError("DOCX_GRID_LIMIT_EXCEEDED:table_cells")
            if any(item["text"] for item in temp_cells):
                if parsed_rows:
                    chunks.append("\n")
                    cursor += 1
                meta_cells: list[dict[str, Any]] = []
                for c_idx, cell in enumerate(temp_cells):
                    if c_idx > 0:
                        chunks.append(" | ")
                        cursor += 3
                    c_text = cell["text"]
                    start = cursor
                    chunks.append(c_text)
                    cursor += len(c_text)
                    end = cursor
                    entry: dict[str, Any] = {
                        "col": cell["col"],
                        "span": cell["span"],
                        "start": start,
                        "end": end,
                    }
                    if cell["vmerge"] is not None:
                        entry["vmerge"] = cell["vmerge"]
                    meta_cells.append(entry)
                row_meta: dict[str, Any] = {"row_index": row_index, "cells": meta_cells}
                if grid_before:
                    row_meta["grid_before"] = grid_before
                if grid_after:
                    row_meta["grid_after"] = grid_after
                parsed_rows.append(row_meta)
        return "".join(chunks), parsed_rows

    @classmethod
    def _iter_docx_body_blocks(cls, container: Any, *, depth: int = 0) -> list[tuple[str, Any, int]]:
        w_p = f"{{{_W_NS}}}p"
        w_tbl = f"{{{_W_NS}}}tbl"
        w_sdt = f"{{{_W_NS}}}sdt"
        w_sdt_content = f"{{{_W_NS}}}sdtContent"
        blocks: list[tuple[str, Any, int]] = []
        for child in list(container):
            tag = child.tag
            if tag == w_p:
                blocks.append(("p", child, depth))
            elif tag == w_tbl:
                blocks.append(("tbl", child, depth))
            elif tag == w_sdt:
                if depth >= MAX_DOCX_SDT_DEPTH:
                    raise ValueError("DOCX_SDT_DEPTH_EXCEEDED")
                for sdt_child in list(child):
                    if sdt_child.tag == w_sdt_content:
                        blocks.extend(cls._iter_docx_body_blocks(sdt_child, depth=depth + 1))
        return blocks

    @staticmethod
    def _docx_heading_level(text: str, outline_level: int | None) -> int | None:
        if outline_level is not None:
            return min(9, int(outline_level) + 1)
        stripped = re.sub(r"\s+", " ", str(text or "")).strip()
        if not stripped or len(stripped) > 48 or stripped.endswith(("。", "；", ";", "，", ",")):
            return None
        matched = _DOCX_HEADING_RE.match(stripped)
        if matched is None:
            return None
        head = matched.group(0)
        if head.startswith("第"):
            return 1
        return min(6, head.count(".") + 1)

    @classmethod
    def _docx_block_image_rids(cls, block: Any) -> list[str]:
        """Collect image relationship ids in a block, skipping deleted revisions."""
        r_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
        w_tr_pr = f"{{{_W_NS}}}trPr"
        w_del = f"{{{_W_NS}}}del"
        found: list[str] = []

        def visit(element: Any) -> None:
            local = str(element.tag).rsplit("}", 1)[-1]
            if local in {"del", "moveFrom"}:
                return
            if local == "tr":
                properties = element.find(w_tr_pr)
                if properties is not None and properties.find(w_del) is not None:
                    return
            if local in {"blip", "imagedata"}:
                ref = element.get(f"{r_ns}embed") or element.get(f"{r_ns}id") or element.get(f"{r_ns}link")
                if ref:
                    found.append(str(ref))
            for child in element:
                visit(child)

        visit(block)
        return found

    @staticmethod
    def _docx_document_image_rels(archive: zipfile.ZipFile, names: set[str]) -> dict[str, str]:
        """Map ``r:embed`` ids from document.xml.rels to package media paths."""
        rels_name = "word/_rels/document.xml.rels"
        mapping: dict[str, str] = {}
        if rels_name not in names:
            return mapping
        try:
            rels_root = _safe_xml_fromstring(archive.read(rels_name))
        except Exception:
            return mapping
        for rel in rels_root.iter(f"{{{_REL_NS}}}Relationship"):
            if str(rel.get("TargetMode") or "Internal") != "Internal":
                continue
            if not str(rel.get("Type") or "").endswith("/image"):
                continue
            raw_target = str(rel.get("Target") or "")
            if not raw_target:
                continue
            resolved = (
                posixpath.normpath(raw_target.lstrip("/"))
                if raw_target.startswith("/")
                else posixpath.normpath(posixpath.join("word", raw_target))
            )
            if resolved.startswith("../") or resolved.startswith("/") or resolved not in names:
                continue
            mapping[str(rel.get("Id") or "")] = resolved
        return mapping

    def _parse_docx(
        self,
        data: bytes,
        *,
        max_expanded_bytes: int,
        allow_external_hyperlinks: bool = False,
    ) -> tuple[list[ParsedUnit], list[ParseIssue]]:
        if not data.startswith(b"PK\x03\x04"):
            return [], [ParseIssue(code="INVALID_MAGIC", detail="DOCX 魔数不匹配", blocking=True)]
        issues: list[ParseIssue] = []
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                ignored_hyperlinks: list[str] = []
                issue = self.validate_ooxml_archive(
                    archive,
                    max_expanded_bytes=max_expanded_bytes,
                    allow_external_hyperlinks=allow_external_hyperlinks,
                    ignored_hyperlinks=ignored_hyperlinks,
                )
                if issue is not None:
                    return [], [issue]
                names = set(archive.namelist())
                if "word/document.xml" not in names:
                    return [], [ParseIssue(code="DOCX_PARSE_FAILED", detail="缺少 word/document.xml", blocking=True)]
                if "[Content_Types].xml" in names:
                    ct_root = self._strict_docx_xml(
                        archive.read("[Content_Types].xml"),
                        part_name="[Content_Types].xml",
                    )
                    ct_entries = list(ct_root)
                    has_doc_ct = any(
                        "word/document.xml" in str(el.attrib.get("PartName") or "").lower() for el in ct_entries
                    )
                    if not ct_entries or (
                        not has_doc_ct
                        and not any(
                            "wordprocessingml" in str(el.attrib.get("ContentType") or "").lower() for el in ct_entries
                        )
                    ):
                        return [], [ParseIssue(code="DOCX_PARSE_FAILED", detail="DOCX 内容类型清单无效", blocking=True)]
                style_outlines, style_names = self._docx_style_outlines(archive)
                doc_root = self._strict_docx_xml(
                    archive.read("word/document.xml"),
                    part_name="word/document.xml",
                )
                if doc_root.tag != f"{{{_W_NS}}}document":
                    return [], [ParseIssue(code="DOCX_PARSE_FAILED", detail="DOCX 文档根元素非法", blocking=True)]
                body = doc_root.find(f"{{{_W_NS}}}body")
                if body is None:
                    return [], [ParseIssue(code="DOCX_PARSE_FAILED", detail="DOCX 缺少正文容器", blocking=True)]
                rel_images = self._docx_document_image_rels(archive, names)
                prepared: list[tuple[str, Any, int, str, list[dict[str, Any]]]] = []
                for block_kind, elem, sdt_depth in self._iter_docx_body_blocks(body):
                    if block_kind == "p":
                        prepared.append(
                            (block_kind, elem, sdt_depth, self._docx_paragraph_text(elem, sdt_depth=sdt_depth), [])
                        )
                    else:
                        raw_table, rows_meta = self._extract_docx_table_physical(elem, sdt_depth=sdt_depth)
                        text = raw_table if rows_meta and raw_table.strip() else ""
                        prepared.append((block_kind, elem, sdt_depth, text, rows_meta))
                units: list[ParsedUnit] = []
                ordinal = 0
                paragraph_count = 0
                table_count = 0
                image_index = 0
                skipped_images = 0
                cap_exceeded = False
                section_stack: list[tuple[int, str]] = []
                previous_text = ""
                for position, (block_kind, elem, _block_sdt, text, rows_meta) in enumerate(prepared):
                    section_path = "/".join(title for _level, title in section_stack)
                    next_text = prepared[position + 1][3] if position + 1 < len(prepared) else ""
                    outline_level: int | None = None
                    style_id = ""
                    if block_kind == "p":
                        paragraph_count += 1
                        outline_level, style_id = self._docx_paragraph_outline(elem, style_outlines, style_names)
                        heading_level = self._docx_heading_level(text, outline_level)
                        if heading_level is not None and text.strip():
                            while section_stack and section_stack[-1][0] >= heading_level:
                                section_stack.pop()
                            section_stack.append((heading_level, text.strip()[:80]))
                            section_path = "/".join(title for _level, title in section_stack)
                    else:
                        table_count += 1
                    block_index = position + 1
                    embedded_images: list[dict[str, Any]] = []
                    anchors: list[str] = []
                    nearby_heading = section_stack[-1][1] if section_stack else ""
                    caption_source = (
                        next_text
                        if 0 < len(next_text.strip()) <= 80
                        else (text.strip().splitlines()[-1][:80] if text.strip() else previous_text[-80:])
                    )
                    nearby_caption = re.sub(r"\s+", " ", caption_source or "").strip()[:80]
                    if rel_images:
                        zone_context = " ".join(
                            filter(
                                None,
                                [
                                    section_path,
                                    nearby_heading,
                                    text,
                                    previous_text,
                                    next_text,
                                ],
                            )
                        )[:1200]
                        zone_tags = embedded_image_zone_tags(zone_context)
                        for rel_id in self._docx_block_image_rids(elem):
                            media_path = rel_images.get(rel_id)
                            if not media_path:
                                skipped_images += 1
                                continue
                            if image_index >= MAX_EMBEDDED_IMAGES:
                                cap_exceeded = True
                                break
                            try:
                                blob = archive.read(media_path)
                            except KeyError:
                                skipped_images += 1
                                continue
                            dimensions = _probe_image_dimensions(blob)
                            if dimensions is None:
                                skipped_images += 1
                                continue
                            image_index += 1
                            record = {
                                "image_index": image_index,
                                "media_path": media_path,
                                "image_sha256": hashlib.sha256(blob).hexdigest(),
                                "section_path": section_path,
                                "nearby_heading": nearby_heading,
                                "nearby_caption": nearby_caption,
                                "width_px": dimensions[0],
                                "height_px": dimensions[1],
                                "block_index": block_index,
                                "page_no": None,
                                "is_sensitive_zone": bool(zone_tags),
                                "zone_tags": zone_tags,
                            }
                            embedded_images.append(record)
                            anchors.append(
                                format_embedded_image_anchor(
                                    image_index,
                                    record["image_sha256"],
                                    section_path,
                                    dimensions[0],
                                    dimensions[1],
                                    nearby_caption,
                                )
                            )
                    raw_text = "\n".join([text, *anchors]) if text else "\n".join(anchors)
                    if not raw_text.strip():
                        previous_text = text or previous_text
                        continue
                    ordinal += 1
                    meta: dict[str, Any] = {
                        "block_type": "paragraph" if block_kind == "p" else "table",
                        "block_index": paragraph_count if block_kind == "p" else table_count,
                        "document_block_index": block_index,
                    }
                    if block_kind == "p":
                        if outline_level is not None:
                            meta["outline_level"] = outline_level
                            meta["heading_level"] = outline_level + 1
                    else:
                        meta["rows"] = rows_meta
                    if style_id:
                        meta["style_id"] = style_id
                    if section_path:
                        meta["section_path"] = section_path
                    if embedded_images:
                        meta["embedded_images"] = embedded_images
                    units.append(
                        ParsedUnit(
                            page_or_section=f"段落{paragraph_count}" if block_kind == "p" else f"表格{table_count}",
                            raw_text=raw_text,
                            ordinal=ordinal,
                            meta=meta,
                        )
                    )
                    previous_text = text or previous_text
            if not units:
                issues.append(ParseIssue(code="NO_EXTRACTABLE_TEXT", detail="DOCX 无可提取文本", blocking=False))
            if skipped_images:
                issues.append(
                    ParseIssue(
                        code="EMBEDDED_IMAGE_SKIPPED",
                        detail=f"已跳过 {skipped_images} 个不可安全解码或超出 25 MiB 的内嵌图片",
                        blocking=False,
                    )
                )
            if cap_exceeded:
                issues.append(
                    ParseIssue(
                        code="EMBEDDED_IMAGE_LIMIT",
                        detail=f"内嵌图片超过 {MAX_EMBEDDED_IMAGES} 张安全上限，超出部分未纳入视觉核验",
                        blocking=False,
                    )
                )
            if ignored_hyperlinks:
                distinct = len(dict.fromkeys(ignored_hyperlinks))
                issues.append(
                    ParseIssue(
                        code="EXTERNAL_HYPERLINK_IGNORED",
                        detail=f"已读取文档文字，忽略 {distinct} 个只读外部超链接（未发起网络访问）",
                        blocking=False,
                    )
                )
            return units, issues
        except ValueError as exc:
            detail = str(exc)
            if detail.startswith("DOCX_GRID_LIMIT_EXCEEDED"):
                return [], [
                    ParseIssue(code="DOCX_GRID_LIMIT_EXCEEDED", detail="DOCX 表格网格结构超出安全上限", blocking=True)
                ]
            if detail.startswith("DOCX_GRID_INVALID"):
                return [], [ParseIssue(code="DOCX_GRID_INVALID", detail="DOCX 表格网格属性无效", blocking=True)]
            if detail == "DOCX_SDT_DEPTH_EXCEEDED":
                return [], [
                    ParseIssue(
                        code="DOCX_SDT_DEPTH_EXCEEDED", detail="DOCX 内容控件嵌套深度超出安全上限", blocking=True
                    )
                ]
            return [], [ParseIssue(code="DOCX_PARSE_FAILED", detail=detail or type(exc).__name__, blocking=True)]
        except Exception as exc:
            return [], [ParseIssue(code="DOCX_PARSE_FAILED", detail=type(exc).__name__, blocking=True)]


def parse_review_document_path(
    path: Path, text: str | None = None, *, max_expanded_bytes: int | None = None, suffix: str | None = None
) -> tuple[str, dict[str, Any]]:
    """Stream-parse a review DOCX path with bounded memory (no media bytes loaded).

    XML parts are bounded by the 128 MiB XML budget; embedded images are only
    indexed from ZIP metadata and relationships for on-demand one-image reads.
    """
    from core.security.ooxml_document import open_safe_docx_path
    from defusedxml import ElementTree as SafeET

    target = Path(path)
    effective_suffix = (suffix if suffix is not None else target.suffix).lower()
    if effective_suffix not in {".docx", ".docm"}:
        if effective_suffix in {".txt", ".md"}:
            return target.read_text(encoding="utf-8-sig"), {"ooxml": False}
        return text or "", {"ooxml": False}
    archive = open_safe_docx_path(
        target,
        max_xml_bytes=min(DEFAULT_MAX_XML_EXPANDED_BYTES, int(max_expanded_bytes or DEFAULT_MAX_XML_EXPANDED_BYTES)),
        max_xml_ratio=MAX_XML_COMPRESSION_RATIO,
        max_media_bytes=DEFAULT_MAX_MEDIA_EXPANDED_BYTES,
        max_media_ratio=MAX_MEDIA_COMPRESSION_RATIO,
        max_members=4000,
    )
    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    a_ns = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    r_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    v_ns = "{urn:schemas-microsoft-com:vml}"
    manifest: list[dict[str, Any]] = []
    clues: dict[str, Any] = {"ooxml": True, "image_manifest": manifest, "embedded_images": manifest}
    paragraphs: list[str] = []
    section_path = ""
    try:
        with archive:
            names = set(archive.namelist())
            rel_targets: dict[str, str] = {}
            rels_name = "word/_rels/document.xml.rels"
            if rels_name in names:
                try:
                    rel_root = SafeET.fromstring(archive.read(rels_name))
                    for rel in rel_root:
                        rid = rel.attrib.get("Id")
                        target_ref = rel.attrib.get("Target")
                        if not rid or not target_ref or rel.attrib.get("TargetMode") == "External":
                            continue
                        member = (
                            target_ref.lstrip("/")
                            if target_ref.startswith("/")
                            else posixpath.normpath(posixpath.join("word", target_ref))
                        )
                        rel_targets[rid] = member
                except Exception:
                    pass
            ordered = [
                name
                for name in names
                if name.startswith("word/")
                and name.endswith(".xml")
                and not name.startswith("word/comments")
                and name not in {"word/people.xml"}
            ]
            ordered.sort(
                key=lambda name: (
                    0
                    if name == "word/document.xml"
                    else 1
                    if name.startswith("word/header")
                    else 2
                    if name.startswith("word/footer")
                    else 3,
                    name,
                )
            )
            image_index = 0
            for name in ordered:
                raw = archive.read(name)
                if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
                    raise InvalidInputError("Word XML 包含禁止的 DTD/实体声明", field="file")
                try:
                    root = SafeET.fromstring(raw)
                except Exception:
                    raise InvalidInputError("Word XML 解析失败", field="file") from None
                if name == "word/document.xml":
                    for paragraph in root.iter(f"{w_ns}p"):
                        value = "".join(str(t.text or "") for t in paragraph.iter(f"{w_ns}t"))
                        style = paragraph.find(f"{w_ns}pPr/{w_ns}pStyle")
                        style_val = style.attrib.get(f"{w_ns}val", "") if style is not None else ""
                        if style_val.lower().startswith("heading") and value.strip():
                            section_path = value.strip()[:200]
                        if value.strip():
                            paragraphs.append(value)
                        rel_ids: list[str] = []
                        for blip in paragraph.iter(f"{a_ns}blip"):
                            rid = blip.attrib.get(f"{r_ns}embed") or blip.attrib.get(f"{r_ns}link")
                            if rid:
                                rel_ids.append(rid)
                        for image_data in paragraph.iter(f"{v_ns}imagedata"):
                            rid = image_data.attrib.get(f"{r_ns}id")
                            if rid:
                                rel_ids.append(rid)
                        for rid in rel_ids:
                            member = rel_targets.get(rid) or ""
                            if not member:
                                continue
                            try:
                                info = archive.getinfo(member)
                                approx = int(info.file_size)
                            except KeyError:
                                approx = 0
                            image_index += 1
                            zone_tags = embedded_image_zone_tags(value)
                            item = {
                                "rId": rid,
                                "member_name": member,
                                "approx_bytes": approx,
                                "zone_tag": zone_tags,
                                "section_path": section_path,
                                "page_hint": None,
                            }
                            manifest.append(item)
                            paragraphs.append(
                                f"[EMBEDDED_IMAGE_MANIFEST idx={image_index} rId={rid} "
                                f'member={member} approx_bytes={approx} section="{section_path}"]'
                            )
                else:
                    text_values = [str(t.text or "") for t in root.iter(f"{w_ns}t")]
                    joined = "".join(text_values).strip()
                    if joined:
                        paragraphs.append(joined)
        clues["image_manifest_count"] = len(manifest)
        return "\n".join(paragraphs), clues
    except InvalidInputError:
        raise
    except Exception as exc:
        raise InvalidInputError(f"Word 流式解析失败：{type(exc).__name__}", field="file") from exc
