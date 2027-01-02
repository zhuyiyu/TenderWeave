"""Four deterministic zero-LLM referee services (Wave 3 REQ-08)."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import zipfile
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from core.errors import InvalidInputError
from core.models import ActorContext, Scope
from core.services.workbench.repository import WorkbenchRepository, json_load
from core.contracts.receipt import anomaly, quality_gate_for


def _result(
    anomalies: list[dict[str, Any]], next_actions: list[dict[str, Any]], *, details: dict[str, Any] | None = None
) -> dict[str, Any]:
    gate = quality_gate_for(anomalies)
    exit_code = 6 if gate == "fail" else (5 if gate == "warn" else 0)
    payload = {
        "quality_gate": gate,
        "anomalies": anomalies,
        "next_actions": next_actions,
        "exit_code": exit_code,
    }
    if details:
        payload.update(details)
    return payload


_PROC_FD_PATH_RE = re.compile(r"^(?:/proc/self/fd/\d+|/dev/fd/\d+)$")
_PROC_FD_NUM_RE = re.compile(r"^(?:/proc/self/fd/|/dev/fd/)(\d+)$")


def _copy_fixed_fd_to_private_file(fd_num: int, dest: Path) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    out_fd = os.open(dest, flags, 0o600)
    try:
        fchmod = getattr(os, "fchmod", None)
        if fchmod is not None:
            fchmod(out_fd, 0o600)
        pread = getattr(os, "pread", None)
        offset = 0
        while True:
            chunk = pread(fd_num, 1024 * 1024, offset) if pread is not None else os.read(fd_num, 1024 * 1024)
            if not chunk:
                break
            offset += len(chunk)
            view = memoryview(chunk)
            while view:
                written = os.write(out_fd, view)
                if written <= 0:
                    raise OSError("validation temp copy made no progress")
                view = view[written:]
        os.fsync(out_fd)
    finally:
        os.close(out_fd)


_OFFICECLI_ENGINE = "officecli"
_OFFICECLI_PATH_RE = re.compile(r"(?<![\w])(?:[A-Za-z]:\\|/)[^\s'\"<>|,;)]+")
_OFFICECLI_SENSITIVE_RE = re.compile(
    r"(?i)\b(?:(?:token|secret|password|passwd|api[_-]?key|authorization)\s*[=:]\s*"
    r"(?:(?:bearer|basic)\s+)?|(?:bearer|basic)\s+)\S+"
)


def _sanitize_officecli_error_line(text: str) -> str:
    first = ""
    for line in str(text or "").splitlines():
        if line.strip():
            first = line.strip()
            break
    if not first:
        return ""
    sanitized = _OFFICECLI_SENSITIVE_RE.sub("[REDACTED]", first)
    sanitized = _OFFICECLI_PATH_RE.sub("<path>", sanitized)
    return re.sub(r"\s+", " ", sanitized).strip()[:200]


def _officecli_error_entries(returncode: int, text: str) -> list[dict[str, Any]]:
    lines = [line for line in (_sanitize_officecli_error_line(raw) for raw in text.splitlines()) if line]
    prefix = f"{_OFFICECLI_ENGINE} validate 失败（engine={_OFFICECLI_ENGINE}, returncode={returncode}）"
    first = {
        "code": "OFFICE_SCHEMA_ERROR",
        "message": f"{prefix}：{lines[0]}" if lines else prefix,
        "returncode": returncode,
        "engine": _OFFICECLI_ENGINE,
    }
    return [first, *({"code": "OFFICE_SCHEMA_ERROR", "message": line} for line in lines[1:])][:100]


def _officecli_validate(officecli: str, target: Path) -> tuple[bool, list[dict[str, Any]], str]:
    completed = subprocess.run(
        [officecli, "validate", str(target)],
        timeout=30,
        shell=False,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "OFFICECLI_NO_AUTO_RESIDENT": "1"},
    )
    if completed.returncode == 0:
        return True, [], _OFFICECLI_ENGINE
    text = (completed.stdout or "") + "\n" + (completed.stderr or "")
    if completed.returncode < 0 or completed.returncode >= 126:
        first_line = _sanitize_officecli_error_line(text)
        detail = (
            f"{_OFFICECLI_ENGINE} validate 工具异常终止"
            f"（engine={_OFFICECLI_ENGINE}, returncode={completed.returncode}）"
        )
        if first_line:
            detail += f"：{first_line}"
        raise subprocess.SubprocessError(detail)
    return False, _officecli_error_entries(completed.returncode, text), _OFFICECLI_ENGINE


def validate_ooxml_artifact(path: Path, *, allow_proc_fd: bool = False) -> tuple[bool, list[dict[str, Any]], str]:
    """Validate Office artifact: officecli if present, deterministic builtin fallback."""
    target = Path(path)
    proc_fd_path = _PROC_FD_PATH_RE.fullmatch(str(target)) is not None
    if proc_fd_path and not allow_proc_fd:
        return False, [{"code": "OFFICE_SCHEMA_ERROR", "message": "文件不存在或路径不安全"}], "builtin_ooxml"
    if not target.is_file() or (target.is_symlink() and not (allow_proc_fd and proc_fd_path)):
        return False, [{"code": "OFFICE_SCHEMA_ERROR", "message": "文件不存在或路径不安全"}], "builtin_ooxml"
    fd_num: int | None = None
    if proc_fd_path:
        match = _PROC_FD_NUM_RE.fullmatch(str(target))
        if match is None:
            return False, [{"code": "OFFICE_SCHEMA_ERROR", "message": "文件不存在或路径不安全"}], "builtin_ooxml"
        fd_num = int(match.group(1))
        try:
            info = os.fstat(fd_num)
        except OSError:
            return False, [{"code": "OFFICE_SCHEMA_ERROR", "message": "文件不存在或路径不安全"}], "builtin_ooxml"
        if not stat.S_ISREG(info.st_mode):
            return False, [{"code": "OFFICE_SCHEMA_ERROR", "message": "文件不存在或路径不安全"}], "builtin_ooxml"
    officecli = shutil.which("officecli")
    if officecli:
        if fd_num is not None:
            try:
                with tempfile.TemporaryDirectory(prefix="gaw-ooxml-validate-") as tmpdir:
                    tmp_path = Path(tmpdir)
                    os.chmod(tmp_path, 0o700)
                    tmp_file = tmp_path / "artifact.docx"
                    _copy_fixed_fd_to_private_file(fd_num, tmp_file)
                    return _officecli_validate(officecli, tmp_file)
            except (OSError, subprocess.SubprocessError):
                pass
        else:
            try:
                return _officecli_validate(officecli, target)
            except (OSError, subprocess.SubprocessError):
                pass
    errors: list[dict[str, Any]] = []
    try:
        with zipfile.ZipFile(target) as archive:
            bad = archive.testzip()
            if bad is not None:
                errors.append({"code": "OFFICE_SCHEMA_ERROR", "message": f"CRC 校验失败：{bad}"})
            names = set(archive.namelist())
            if "[Content_Types].xml" not in names:
                errors.append({"code": "OFFICE_SCHEMA_ERROR", "message": "缺少 [Content_Types].xml"})
            if "_rels/.rels" not in names:
                errors.append({"code": "OFFICE_SCHEMA_ERROR", "message": "缺少 _rels/.rels"})
            from defusedxml import ElementTree as SafeET

            for name in sorted(names):
                if name.lower().endswith((".xml", ".rels")):
                    try:
                        SafeET.fromstring(archive.read(name))
                    except Exception as exc:
                        errors.append(
                            {"code": "OFFICE_SCHEMA_ERROR", "message": f"XML 无法解析：{name}（{type(exc).__name__}）"}
                        )
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        errors.append({"code": "OFFICE_SCHEMA_ERROR", "message": f"ZIP 结构损坏：{type(exc).__name__}"})
        return False, errors, "builtin_ooxml"
    if not errors:
        try:
            suffix = ".docx" if fd_num is not None else target.suffix.lower()
            if suffix == ".xlsx":
                from openpyxl import load_workbook

                workbook = load_workbook(target, read_only=True, data_only=False, rich_text=True)
                list(workbook.worksheets)
                workbook.close()
            elif suffix in {".docx", ".docm"}:
                from docx import Document

                Document(str(target))
            elif suffix == ".pptx":
                import importlib

                importlib.import_module("pptx").Presentation(str(target))
        except Exception as exc:
            errors.append({"code": "OFFICE_SCHEMA_ERROR", "message": f"Office 回读失败：{type(exc).__name__}"})
    return (not errors), errors, "builtin_ooxml"


def _bad_anomalies_for_text(
    text: str, *, target_id: str | None, code: str, evidence_prefix: str = ""
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    patterns = [
        (
            r"REQ-[A-Za-z0-9_-]+|GAP-[A-Za-z0-9_-]+|MOD-[A-Za-z0-9_-]+|BLK-[A-Za-z0-9_-]+|"
            r"ROW-[A-Za-z0-9_-]+|\[\s*(?:normal|star_disqualify|triangle_key|scoring)\s*\]|"
            r"\{\{\s*GAP:",
            "INTERNAL_ID_LEAK",
        ),
        (
            r"≥|≤|>=|<=|我方将|我们将|我司将|待补充证据|结论为待确认|尚未取得规格书|"
            r"暂缺佐证|建议向厂商核实|本条存在风险需核实",
            "WORK_ORDER_TONE_LEAK",
        ),
    ]
    for pattern, anomaly_code in patterns:
        match = re.search(pattern, text)
        if match is not None:
            found.append(anomaly(anomaly_code, target_id=target_id, evidence=f"{evidence_prefix}{match.group(0)[:60]}"))
    return found


def _norm_verify_text(value: Any) -> str:
    import unicodedata

    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return re.sub(r"[\s\W_]+", "", text)


def _ngram_coverage(line: str, corpus: str) -> float:
    norm = _norm_verify_text(line)
    if not norm:
        return 1.0
    if norm in corpus:
        return 1.0
    if len(norm) < 3:
        return 1.0 if norm in corpus else 0.0
    grams = {norm[i : i + 3] for i in range(len(norm) - 2)}
    if not grams:
        return 0.0
    return sum(1 for gram in grams if gram in corpus) / len(grams)


_FORMAT_SAMPLE_RE = re.compile(
    r"(?:合同(?:范本|格式|文本|样本)|投标文件格式|响应文件格式|格式范本|"
    r"格式[一二三四五六七八九十0-9]+|样表|（格式|\(格式|（此表|\(此表|"
    r"（签字|\(签字|（盖章|\(盖章|签字盖章|法定代表人（|授权代表（|"
    r"年\s*月\s*日|_{3,}|（盖单位章|\(盖单位章|"
    r"（可附|\(可附|（由投标人|\(由投标人|"
    r"（由供应商|\(由供应商|（此处|\(此处)"
)
_IMAGE_PLACEHOLDER_RE = re.compile(r"^[\[\(（【]?\s*(?:图片|图像|插图|照片|logo|LOGO|图)\s*(?:\d+)?\s*[\]\)）】]?$")
_TOC_PLAIN_RE = re.compile(
    r"^(?:目录|第?[一二三四五六七八九十百\d]+[章节部分篇]|"
    r"[一二三四五六七八九十]+、|\d+(?:\.\d+)+)\s*.{0,80}\s\d{1,4}$"
)


def _is_noise_unmatched_line(text: str, chapter_classification: str = "") -> bool:
    """Filter TOC/cover/image/format-sample noise before unmatched-line checks.

    Any line carrying a mandatory/key symbol (★/▲/#) is ALWAYS exempt from noise
    filtering so symbol conservation and unmatched-line gates never miss real
    disqualifying clauses, including clauses placed in template-named chapters.
    """
    classification = str(chapter_classification or "")
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    if not value:
        return True
    if any(sym in value for sym in ("★", "▲", "#")):
        return False
    if _IMAGE_PLACEHOLDER_RE.match(value):
        return True
    if re.fullmatch(r"[\W_]+", value):
        return True
    if value in {"目录", "封面", "正文", "附件", "附录"}:
        return True
    if re.search(r"\.{3,}|…{2,}|·{3,}", value):
        return True
    if _TOC_PLAIN_RE.match(value):
        return True
    if (
        len(value) <= 120
        and re.search(r"(?:第[一二三四五六七八九十百\d]+[章节部分篇]|目录)", value)
        and re.search(r"\s\d{1,4}$", value)
    ):
        return True
    if classification == "technical_core":
        return False
    return bool(_FORMAT_SAMPLE_RE.search(value))


def _line_chapter_map(conn, scope: Scope, rows: list[Any]) -> dict[tuple[str, int], tuple[str, str]]:
    """Best-effort chapter path/classification per (source_doc_id, ordinal) using the same chapter map rules."""
    from types import SimpleNamespace

    from core.services.workbench.tender.chapter_map import _build_chapter_map

    mapping: dict[tuple[str, int], tuple[str, str]] = {}
    by_doc: dict[str, list[Any]] = {}
    for row in rows:
        by_doc.setdefault(str(row["source_doc_id"] or ""), []).append(row)
    for doc_id, doc_rows in by_doc.items():
        ordered = sorted(doc_rows, key=lambda item: int(item["ordinal"] or 0))
        base_units = [
            SimpleNamespace(
                raw_text=str(item["raw_text"] or ""),
                page_or_section=str(item["page_or_section"] or ""),
                ordinal=int(item["ordinal"] or 0),
                block_type=None,
                meta=None,
            )
            for item in ordered
        ]
        try:
            entries = _build_chapter_map(base_units)
        except Exception:
            entries = []
        chapter_by_index: dict[int, tuple[str, str]] = {}
        for entry in entries:
            start = max(0, int(entry.get("ordinal_start") or 0))
            end = min(len(ordered) - 1, int(entry.get("ordinal_end") or start))
            for idx in range(start, end + 1):
                chapter_by_index[idx] = (
                    str(entry.get("path") or ""),
                    str(entry.get("classification") or ""),
                )
        for idx, item in enumerate(ordered):
            mapping[(doc_id, int(item["ordinal"] or 0))] = chapter_by_index.get(idx, ("", ""))
    return mapping


def _tender_coverage_probe(
    conn, scope: Scope, reqs: list[Any], anomalies: list[dict[str, Any]], actions: list[dict[str, Any]]
) -> dict[str, Any]:
    lines: list[dict[str, Any]] = []
    try:
        rows = conn.execute(
            "SELECT unit_id,source_doc_id,page_or_section,ordinal,raw_text FROM source_units "
            "WHERE project_id=? AND lot_id=? ORDER BY source_doc_id,ordinal",
            (scope.project_id, scope.lot_id),
        ).fetchall()
    except Exception:
        rows = []
    chapter_lookup = _line_chapter_map(conn, scope, list(rows))
    for row in rows:
        raw = str(row["raw_text"] or "")
        page = str(row["page_or_section"] or "")
        doc_id = str(row["source_doc_id"] or "")
        chapter_path, chapter_class = chapter_lookup.get((doc_id, int(row["ordinal"] or 0)), ("", ""))
        for idx, line in enumerate(raw.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            lines.append(
                {
                    "source_doc_id": doc_id,
                    "element_id": f"unit-{row['unit_id']}-line-{idx}",
                    "page_no": page,
                    "text": stripped,
                    "chapter_path": chapter_path,
                    "chapter_classification": chapter_class,
                }
            )
    try:
        art_rows = conn.execute(
            "SELECT * FROM document_parse_artifacts WHERE project_id=? AND lot_id=?",
            (scope.project_id, scope.lot_id),
        ).fetchall()
    except Exception:
        art_rows = []
    for art in art_rows:
        path_text = str(art["evidence_index_path"] or "")
        path = Path(path_text)
        if not path_text or not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        for element in payload.get("elements") or []:
            if isinstance(element, dict):
                lines.append(
                    {
                        "source_doc_id": str(element.get("source_doc_id") or art["source_doc_id"] or ""),
                        "element_id": str(element.get("element_id") or "element"),
                        "page_no": str(element.get("page_no") or ""),
                        "text": str(element.get("extra", {}).get("raw_text") or element.get("text") or ""),
                        "chapter_path": "",
                        "chapter_classification": "",
                    }
                )
    req_corpus = _norm_verify_text(" ".join(f"{row['title'] or ''} {row['source_quote'] or ''}" for row in reqs))
    source_symbols = {"★": 0, "▲": 0, "#": 0}
    extracted_symbols = {"★": 0, "▲": 0, "#": 0}
    for row in reqs:
        quote = str(row["source_quote"] or "")
        marker = str(row["original_marker"] or "")
        for sym in source_symbols:
            count = quote.count(sym)
            extracted_symbols[sym] += count
            if sym in marker and count == 0:
                extracted_symbols[sym] += 1
    substantive: list[dict[str, Any]] = []
    noise_filtered = 0
    for item in lines:
        text = item["text"]
        if _is_noise_unmatched_line(text, str(item.get("chapter_classification") or "")):
            noise_filtered += 1
            continue
        if re.fullmatch(r"\d{1,4}", text) or re.fullmatch(r"[\d.\s]+", text):
            continue
        if "....." in text or ("……" in text and len(text) < 80):
            continue
        if len(_norm_verify_text(text)) < 2:
            continue
        for sym in source_symbols:
            source_symbols[sym] += text.count(sym)
        substantive.append(item)
    unmatched: list[dict[str, Any]] = []
    for item in substantive:
        cov = _ngram_coverage(item["text"], req_corpus)
        if cov < 0.72:
            mandatory = any(sym in item["text"] for sym in ("★", "▲", "#"))
            unmatched.append(
                {
                    "page_no": item["page_no"],
                    "element_id": item["element_id"],
                    "snippet": item["text"][:200],
                    "has_mandatory_symbol": mandatory,
                    "source_doc_id": item["source_doc_id"],
                    "chapter_path": item.get("chapter_path") or "",
                    "chapter_classification": item.get("chapter_classification") or "",
                }
            )
    mismatch = any(extracted_symbols[sym] < source_symbols[sym] for sym in source_symbols)
    if mismatch:
        missing = {
            sym: source_symbols[sym] - extracted_symbols[sym]
            for sym in source_symbols
            if extracted_symbols[sym] < source_symbols[sym]
        }
        anomalies.append(
            anomaly(
                "TENDER_SYMBOL_COUNT_MISMATCH",
                target_id=scope.lot_id,
                evidence=(
                    f"源文符号计数 {source_symbols} 与已抽需求 {extracted_symbols} 不一致，"
                    f"缺失 {missing}；缺失页/片段：{unmatched[:3]}"
                ),
            )
        )
        actions.append(
            {
                "actor": "agent",
                "command": "tw tender extract-chapter",
                "reason": "补抽缺失 ★/▲/# 关键条款并重新核对符号守恒",
            }
        )
    mandatory_unmatched = [item for item in unmatched if item["has_mandatory_symbol"]]
    core_unmatched = [item for item in unmatched if str(item.get("chapter_classification") or "") == "technical_core"]
    core_substantive = [
        item for item in substantive if str(item.get("chapter_classification") or "") == "technical_core"
    ]
    core_ratio = len(core_unmatched) / max(1, len(core_substantive))
    core_large_gap = len(core_unmatched) >= 15 and core_ratio >= 0.25
    chapter_counts: dict[str, int] = {}
    for item in unmatched:
        key = str(item.get("chapter_path") or "未分章")
        chapter_counts[key] = chapter_counts.get(key, 0) + 1
    chapter_summary = "；".join(
        f"{path} {count} 行" for path, count in sorted(chapter_counts.items(), key=lambda pair: (-pair[1], pair[0]))[:8]
    )
    if unmatched and (mandatory_unmatched or core_large_gap):
        reason = (
            "含未抽取的 ★/▲/# 强制符号条款"
            if mandatory_unmatched
            else f"技术核心章大面积漏抽（{len(core_unmatched)}/{len(core_substantive)}，{core_ratio:.0%}）"
        )
        anomalies.append(
            anomaly(
                "TENDER_UNMATCHED_LINES",
                target_id=scope.lot_id,
                evidence=(
                    f"未命中实质要求行 {len(unmatched)} 行（{reason}）；按章统计：{chapter_summary or '未分章'}；"
                    f"示例：{unmatched[:3]}"
                ),
            )
        )
        actions.append(
            {
                "actor": "agent",
                "command": "tw tender extract-chapter",
                "reason": "根据 unmatched_lines 逐行补抽未入库条款",
            }
        )
    elif unmatched:
        anomalies.append(
            anomaly(
                "TENDER_UNMATCHED_LINES",
                severity="warning",
                target_id=scope.lot_id,
                evidence=(
                    f"符号守恒已通过，残余未命中 {len(unmatched)} 行（非核心/边角说明，建议人工抽查）；"
                    f"按章统计：{chapter_summary or '未分章'}；示例：{unmatched[:3]}"
                ),
            )
        )
        actions.append(
            {
                "actor": "human",
                "command": "tw tender view",
                "reason": "抽查未命中残余行是否包含需补抽的实质条款",
            }
        )
    declared = [
        int(m.group(1))
        for item in substantive
        for m in [
            re.search(r"(?:共|合计|总计)?\s*(\d{1,3})\s*(?:项|条)(?:技术参数|技术指标|指标|参数|条款)", item["text"])
        ]
        if m
    ]
    declared_mismatch = bool(
        declared and reqs and any(abs(value - len(reqs)) > max(2, int(value * 0.15)) for value in declared)
    )
    if declared_mismatch:
        anomalies.append(
            anomaly(
                "TENDER_DECLARED_COUNT_MISMATCH",
                severity="warning",
                target_id=scope.lot_id,
                evidence=f"声明总数 {declared} 与已抽 {len(reqs)} 偏差过大",
            )
        )
    return {
        "source_symbol_counts": source_symbols,
        "extracted_symbol_counts": extracted_symbols,
        "unmatched_lines": unmatched,
        "unmatched_by_chapter": chapter_counts,
        "unmatched_noise_filtered": noise_filtered,
        "declared_counts": declared,
        "source_line_count": len(substantive),
    }


def _resolve_tender_bid_deadline(conn, scope: Scope, baseline_revision: int | None = None) -> str | None:
    """Unified deadline truth: tender_timelines -> lot_workbench_state -> lots.ext_json."""
    try:
        if baseline_revision is not None:
            row = conn.execute(
                "SELECT * FROM tender_timelines WHERE project_id=? AND lot_id=? "
                "AND baseline_revision<=? ORDER BY baseline_revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, int(baseline_revision)),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM tender_timelines WHERE project_id=? AND lot_id=? "
                "ORDER BY baseline_revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id),
            ).fetchone()
        if row is not None:
            manual = json_load(row["manual_json"], {}) or {}
            if isinstance(manual, dict):
                manual_value = manual.get("bid_deadline")
                if manual_value is not None and str(manual_value).strip():
                    return str(manual_value).strip()
            extracted = row["extracted_bid_deadline"]
            if extracted is not None and str(extracted).strip():
                return str(extracted).strip()
    except Exception:
        pass
    try:
        row = conn.execute(
            "SELECT deadline_at FROM lot_workbench_state WHERE project_id=? AND lot_id=?",
            (scope.project_id, scope.lot_id),
        ).fetchone()
        if row is not None and row["deadline_at"] is not None and str(row["deadline_at"]).strip():
            return str(row["deadline_at"]).strip()
    except Exception:
        pass
    try:
        lot_row = conn.execute(
            "SELECT ext_json FROM lots WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)
        ).fetchone()
        ext = json_load(lot_row["ext_json"], {}) if lot_row is not None else {}
        if isinstance(ext, dict) and ext.get("bid_deadline") is not None and str(ext.get("bid_deadline")).strip():
            return str(ext["bid_deadline"]).strip()
    except Exception:
        pass
    return None


_PLACEHOLDER_RESPONSE_RE = re.compile(
    r"^(?:"
    r"tbd|todo|tba|n/?a|none|null|x{2,}|"
    r"待填|待填写|待定|待确定|待补|待补充|待确认|待回复|待核|待核实|待完善|待原厂确认|待补充证据|"
    r"证据待补充|证据待补|补充证据|暂无证据|没有证据|无证据|无依据|待补证|待补依据|缺证据|缺少证据|无佐证|佐证待补|"
    r"占位|占位符|空|空白|暂无|暂缺|无|略|不适用|请参考|详见|参考"
    r")$",
    re.IGNORECASE,
)
_INLINE_PLACEHOLDER_RE = re.compile(
    r"\{\{\s*GAP:|【待填[^】]*】|【待补充[^】]*】|\[\s*(?:TBD|TODO|待填|待定)\s*\]", re.IGNORECASE
)
_RESPONSE_WRAPPER_CHARS = " \t\r\n[](){}（）【】《》<>「」『』.,;:!?。，；：！？、·_-—–/\\|\"'`~"


@lru_cache(maxsize=1)
def _verdict_shell_pattern() -> re.Pattern[str]:
    from core.services.workbench.deviation.sheet_structure import _VERDICT_ONLY_BARE

    base = sorted((str(p).casefold() for p in _VERDICT_ONLY_BARE), key=len, reverse=True)
    tail = r"(?:(?:招标文件|采购文件|招标|采购)?的?(?:技术要求|技术需求|技术规格|技术参数|要求|需求|规格|参数))?"
    forms = r"(?:完全不|不完全|完全|全部|基本|部分|实质性|不|未|非)?(?:满足|符合|响应|偏离|偏差)" + tail
    return re.compile(r"(?:(?:" + "|".join(map(re.escape, base)) + r")|" + forms + r")+")


def _is_substantive_deviation_response(text: str) -> bool:
    """Standalone placeholder/verdict shells (不满足/完全满足要求/无偏离...) are not substantive;
    short domain statements containing 证据 (e.g. 证据保存三年) remain valid."""
    raw = str(text or "").strip()
    if not raw:
        return False
    if _INLINE_PLACEHOLDER_RE.search(raw):
        return False
    if not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", raw):
        return False
    core = raw.strip(_RESPONSE_WRAPPER_CHARS).rstrip("。.")
    if not core:
        return False
    if _PLACEHOLDER_RESPONSE_RE.fullmatch(core) is not None:
        return False
    import unicodedata

    normalized = re.sub(r"\s+", "", unicodedata.normalize("NFKC", core).casefold())
    tokens = [seg for seg in re.split(r"[\W_]+", normalized) if seg]
    return not (tokens and all(_verdict_shell_pattern().fullmatch(seg) is not None for seg in tokens))


def _load_active_deviation_template(conn, scope: Scope, domain: str, applicable: Any = None) -> dict[str, Any] | None:
    """Active template spec only (is_active=1), isolated by project/lot and applicable domain."""
    allowed = applicable if applicable is not None else (("technical", "commercial") if domain == "all" else (domain,))
    domains = tuple(dict.fromkeys([*allowed, "all"]))
    placeholders = ",".join("?" for _ in domains)
    row = conn.execute(
        "SELECT * FROM deviation_template_specs WHERE project_id=? AND lot_id=? AND is_active=1 "
        f"AND domain IN ({placeholders}) ORDER BY CASE WHEN domain='all' THEN 1 ELSE 0 END, "
        "updated_at DESC, spec_id DESC LIMIT 1",
        (scope.project_id, scope.lot_id, *domains),
    ).fetchone()
    if row is None:
        return None
    return {
        "spec_id": row["spec_id"],
        "domain": row["domain"],
        "is_active": int(row["is_active"]),
        "table_title": row["table_title"],
        "column_count": int(row["column_count"] or 0),
        "columns": json_load(row["columns_json"], []) or [],
        "raw_headers": json_load(row["raw_headers_json"], []) or [],
    }


def _executable_sheet_actions(raw_actions: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """Map sheet_structure human-readable follow-ups to real executable tw commands."""
    actions: list[dict[str, Any]] = []
    for item in raw_actions or []:
        if not isinstance(item, Mapping):
            continue
        reason = str(item.get("reason") or "")
        actor = str(item.get("actor") or "human")
        if "模板" in reason:
            command = "tw deviation template-show"
        elif "工作簿" in reason or "工作表" in reason:
            command = "tw deviation verify --file <偏离表.xlsx>"
        elif "主表" in reason or "数据行" in reason or "缺失列" in reason:
            command = "tw deviation draft --kind technical --resume"
        else:
            command = "tw deviation verify --file <偏离表.xlsx>"
        actions.append({"actor": actor, "command": command, "reason": reason})
    return actions


def _standard_main_template() -> dict[str, Any]:
    from core.services.workbench.deviation.sheet_structure import standard_main_template

    return standard_main_template()


_RED_READINESS = {"red_pending", "needs_vendor_confirm"}


def _is_red_color(color: Any) -> bool:
    rgb = str(getattr(color, "rgb", color) or "").strip().upper()
    return bool(rgb) and rgb.endswith("FF0000")


def _cell_red_segments(value: Any, cell_font: Any) -> list[str]:
    from openpyxl.cell.rich_text import CellRichText, TextBlock

    base_red = _is_red_color(getattr(cell_font, "color", None))
    if isinstance(value, CellRichText):
        segments: list[str] = []
        for part in value:
            text = str(getattr(part, "text", part) or "")
            if not text:
                continue
            if isinstance(part, TextBlock):
                run_color = getattr(getattr(part, "font", None), "color", None)
                is_red = _is_red_color(run_color) if run_color is not None else base_red
            else:
                is_red = base_red
            if is_red:
                segments.append(text)
        return segments
    return [str(value or "")] if base_red else []


def _expected_red_segments(
    body: Mapping[str, Any], readiness: str, response_text: str, raw_spans: Any = None
) -> tuple[list[str], bool]:
    spans = body.get("rich_spans")
    if not isinstance(spans, list) or not spans:
        spans = raw_spans if isinstance(raw_spans, list) else []
    red_segments = [
        str(span.get("text") or "")
        for span in spans
        if isinstance(span, Mapping)
        and str(span.get("color") or "").lower() == "red"
        and str(span.get("text") or "").strip()
    ]
    has_black = any(
        isinstance(span, Mapping)
        and str(span.get("color") or "").lower() != "red"
        and str(span.get("text") or "").strip()
        for span in spans
    )
    pending = str(readiness or "") in _RED_READINESS or str(body.get("readiness_color") or "") in _RED_READINESS
    if pending and not red_segments:
        text = str(response_text or "").strip()
        if text:
            red_segments = [text]
    return red_segments, bool(red_segments and has_black)


def _norm_color_text(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def _match_ledger_row(
    cell_value: str, ledger: list[dict[str, Any]], used: set[str], position: int
) -> dict[str, Any] | None:
    norm = _norm_color_text(cell_value)
    if not norm:
        return None
    for item in ledger:
        if item["row_id"] not in used and norm == item["quote_norm"]:
            return item
    for item in ledger:
        if item["row_id"] in used or not item["quote_norm"]:
            continue
        if norm in item["quote_norm"] or item["quote_norm"] in norm:
            return item
    if 0 <= position < len(ledger) and ledger[position]["row_id"] not in used:
        return ledger[position]
    return None


def _check_deviation_red_text(
    workbook: Any,
    mains: list[dict[str, Any]],
    ledger_rows: Sequence[Any],
    *,
    requested_domain: str,
    anomalies: list[dict[str, Any]],
    actions: list[dict[str, Any]],
) -> None:
    from core.services.workbench.deviation.exporter import _sanitize_export_text
    from core.services.workbench.deviation.sheet_structure import cell_text

    for main in mains:
        sheet_name = str(main.get("sheet") or "")
        ws = workbook[sheet_name]
        cols = dict(main.get("columns") or {})
        bid_col = int(cols.get("bid_spec") or 0)
        tender_col = int(cols.get("tender_spec") or 3)
        seq_col = int(cols.get("seq") or 1)
        header_row = int(main.get("header_row") or 1)
        if bid_col < 1:
            continue
        sheet_domain = str(main.get("domain") or "")
        domain_filter = (
            sheet_domain
            if sheet_domain in {"technical", "commercial"}
            else (requested_domain if requested_domain in {"technical", "commercial"} else "")
        )
        ledger: list[dict[str, Any]] = []
        for row in ledger_rows:
            row_domain = str(row["row_domain"] or row["requirement_domain"] or "")
            if domain_filter and row_domain != domain_filter:
                continue
            body = json_load(row["body_json"], {}) or {}
            raw_spans = body.get("rich_spans")
            if not isinstance(raw_spans, list) or not raw_spans:
                raw_spans = json_load(row["current_rich_spans_json"], []) or []
            quote = str(body.get("requirement_text") or row["source_quote"] or row["title"] or "")
            ledger.append(
                {
                    "row_id": str(row["row_id"]),
                    "quote_norm": _norm_color_text(_sanitize_export_text(quote)),
                    "readiness": str(row["readiness"] or ""),
                    "response_text": str(row["response_text"] or ""),
                    "body": body,
                    "raw_spans": raw_spans,
                }
            )
        if not ledger:
            continue
        used: set[str] = set()
        sheet_lost: list[str] = []
        for offset, row_idx in enumerate(range(header_row + 1, int(ws.max_row) + 1)):
            answer_cell = ws.cell(row=row_idx, column=bid_col)
            if not cell_text(answer_cell.value):
                continue
            tender_text = cell_text(ws.cell(row=row_idx, column=tender_col).value)
            matched = _match_ledger_row(tender_text, ledger, used, offset)
            if matched is None:
                continue
            used.add(matched["row_id"])
            expected, mixed = _expected_red_segments(
                matched["body"], matched["readiness"], matched["response_text"], matched["raw_spans"]
            )
            if not expected:
                continue
            actual = _cell_red_segments(answer_cell.value, answer_cell.font)
            actual_norm = _norm_color_text("".join(actual))
            missing = [seg for seg in expected if _norm_color_text(seg) not in actual_norm]
            if not missing:
                continue
            seq_text = cell_text(ws.cell(row=row_idx, column=seq_col).value) or str(offset + 1)
            kind = "红黑混排" if mixed else "待核红字"
            user_message = (
                f"工作表「{ws.title}」第 {row_idx} 行（序号 {seq_text}）本应保留红黑混排，"
                "但红字色段丢失、整格变成了全黑；请从系统重新导出偏离表后再核验，不要手工把红字改成黑字。"
                if mixed
                else f"工作表「{ws.title}」第 {row_idx} 行（序号 {seq_text}）本应标红待核，"
                "但红字颜色丢失、变成了全黑；请从系统重新导出偏离表后再核验，不要手工把红字改成黑字。"
            )
            anomalies.append(
                anomaly(
                    "DEVIATION_FILE_RED_TEXT_LOST",
                    severity="blocking",
                    auto_fixable=True,
                    target_id=f"{ws.title}!{answer_cell.coordinate}",
                    evidence=(
                        f"工作表「{ws.title}」第 {row_idx} 行（序号 {seq_text}）台账为{kind}，"
                        f"但投标应答单元格未检出应有红字片段（缺失 {len(missing)}/{len(expected)} 段："
                        f"{'；'.join(seg[:30] for seg in missing)[:160]}）"
                    ),
                    user_message=user_message,
                    sheet=ws.title,
                    row=row_idx,
                )
            )
            sheet_lost.append(f"{row_idx}({seq_text})")
        if sheet_lost:
            export_domain = requested_domain if requested_domain in {"technical", "commercial"} else "both"
            actions.append(
                {
                    "actor": "human",
                    "command": f"tw deviation export-xlsx --domain {export_domain} --out <偏离表.xlsx>",
                    "reason": f"工作表「{ws.title}」第 {'、'.join(sheet_lost[:8])} 行红字丢失，请重新导出完整工作簿后再核验",
                }
            )


def validate_deviation_workbook_bytes(
    data: bytes,
    *,
    template: Mapping[str, Any] | None = None,
    template_loader: Any = None,
) -> dict[str, Any]:
    """Pre-publish export gate reusing sheet_structure main-sheet and row-substantive checks."""
    from openpyxl import load_workbook

    from core.services.workbench.deviation.sheet_structure import collect_main_row_validity, recognize_main_sheet

    base_details: dict[str, Any] = {
        "main_sheet": None,
        "main_header_row": None,
        "main_columns": {},
        "evidence_sheets": [],
        "main_data_row_count": None,
        "main_valid_row_count": None,
    }
    try:
        workbook = load_workbook(io.BytesIO(data), data_only=False, read_only=False, rich_text=True)
    except Exception as exc:
        anomaly_item = anomaly("OFFICE_SCHEMA_ERROR", evidence=f"导出工作簿回读失败：{type(exc).__name__}")
        action_item = {
            "actor": "human",
            "command": "tw deviation export-xlsx --out <偏离表.xlsx>",
            "reason": "导出工作簿无法回读，请重新导出后核验",
        }
        return _result([anomaly_item], [action_item], details=base_details)
    try:
        active_template = template if isinstance(template, Mapping) else _standard_main_template()
        recognition = recognize_main_sheet(workbook, template=active_template, template_loader=template_loader)
        anomalies: list[dict[str, Any]] = list(recognition.get("anomalies") or [])
        actions: list[dict[str, Any]] = _executable_sheet_actions(recognition.get("actions") or [])
        if not recognition.get("ok"):
            return _result(
                anomalies,
                actions,
                details={**base_details, "evidence_sheets": recognition.get("evidence_sheets") or []},
            )
        mains = list(recognition.get("main_sheets") or [])
        if not mains and recognition.get("main_sheet"):
            mains = [
                {
                    "sheet": str(recognition.get("main_sheet") or ""),
                    "domain": None,
                    "header_row": int(recognition.get("main_header_row") or 1),
                    "columns": dict(recognition.get("main_columns") or {}),
                }
            ]
        main_details: list[dict[str, Any]] = []
        total_data_rows = 0
        total_valid_rows = 0
        for main in mains:
            main_sheet = str(main.get("sheet") or "")
            header_row = int(main.get("header_row") or 1)
            columns = dict(main.get("columns") or {})
            audit = collect_main_row_validity(
                workbook[main_sheet],
                header_row=header_row,
                tender_col=int(columns.get("tender_spec") or 0),
                bid_col=int(columns.get("bid_spec") or 0),
                is_response_ok=_is_substantive_deviation_response,
            )
            total_data_rows += int(audit["data_row_count"])
            total_valid_rows += int(audit["valid_row_count"])
            main_details.append(
                {
                    "sheet": main_sheet,
                    "domain": main.get("domain"),
                    "header_row": header_row,
                    "columns": columns,
                    "data_row_count": audit["data_row_count"],
                    "valid_row_count": audit["valid_row_count"],
                }
            )
            if audit["valid_row_count"] == 0:
                anomalies.append(
                    anomaly(
                        "DEVIATION_FILE_NO_SUBSTANTIVE_ROWS",
                        severity="blocking",
                        auto_fixable=False,
                        target_id=f"{main_sheet}:{header_row}",
                        evidence=(
                            f"偏离主表「{main_sheet}」第 {header_row} 行表头下方候选数据行 {audit['data_row_count']} 行中，"
                            f"有效实质应答行数为 0（招标锚点缺失/无效 {audit['missing_anchor_count']} 行，投标应答非实质 "
                            f"{audit['weak_response_count']} 行；仅表头/仅佐证页/纯判定词、占位词、公式及 Excel 错误值均不计入）。"
                            f"示例：{'；'.join(audit['invalid_samples']) or '无数据行'}"
                        ),
                    )
                )
                draft_kind = str(main.get("domain") or "technical")
                if draft_kind not in {"technical", "commercial"}:
                    draft_kind = "technical"
                actions.append(
                    {
                        "actor": "agent",
                        "command": f"tw deviation draft --kind {draft_kind} --resume",
                        "reason": f"补齐主表「{main_sheet}」实质应答后重新导出并核验，目标文件未发布",
                    }
                )
        primary = mains[0] if mains else {}
        columns = dict(primary.get("columns") or {})
        details = {
            **base_details,
            "main_sheet": primary.get("sheet"),
            "main_header_row": primary.get("header_row"),
            "main_columns": columns,
            "tender_spec_col": columns.get("tender_spec"),
            "bid_spec_col": columns.get("bid_spec"),
            "evidence_sheets": recognition.get("evidence_sheets") or [],
            "main_sheets": main_details,
            "main_data_row_count": total_data_rows,
            "main_valid_row_count": total_valid_rows,
        }
        return _result(anomalies, actions, details=details)
    finally:
        workbook.close()


def deviation_workbook_has_only_header(data: bytes) -> bool:
    """Compatibility helper backed by the domain export gate (not a CLI-side heuristic)."""
    result = validate_deviation_workbook_bytes(data)
    if result.get("anomalies"):
        return True
    return int(result.get("main_valid_row_count") or 0) == 0


class WorkbenchVerifyService:
    def __init__(self, core: Any, *, repo: WorkbenchRepository | None = None) -> None:
        self.core = core
        self.repo = repo or WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))

    # ------------------------------------------------------------------ tender
    def verify_tender(self, scope: Scope, actor: ActorContext) -> dict[str, Any]:
        anomalies: list[dict[str, Any]] = []
        actions: list[dict[str, Any]] = []
        with self.repo.open_readonly(scope, actor) as (_paths, conn, _repo):
            try:
                state = self.repo.state(conn, scope)
            except Exception:
                state = {"baseline_revision": 0}
            chapters = []
            for sql in (
                "SELECT chapter_id,path AS title,path AS chapter_path FROM tender_chapters_v11 "
                "WHERE project_id=? AND lot_id=? ORDER BY ordinal_start,chapter_id",
                "SELECT chapter_id,path AS title,path AS chapter_path FROM tender_chapter_map "
                "WHERE project_id=? AND lot_id=? ORDER BY ordinal_start,chapter_id",
                "SELECT chapter_id,title FROM tender_chapters WHERE project_id=? AND lot_id=? ORDER BY chapter_id",
            ):
                try:
                    chapters = conn.execute(sql, (scope.project_id, scope.lot_id)).fetchall()
                    if chapters:
                        break
                except Exception:
                    continue
            chapter_list = [dict(row) for row in chapters]
            if len(chapter_list) < 2 or (
                len(chapter_list) == 1
                and str(chapter_list[0].get("title") or chapter_list[0].get("chapter_path") or "") == "正文"
            ):
                target = str(chapter_list[0].get("chapter_id") or scope.lot_id) if chapter_list else scope.lot_id
                anomalies.append(
                    anomaly(
                        "CHAPTER_COLLAPSED_SINGLE_BODY",
                        target_id=target,
                        evidence=f"当前仅识别到 {len(chapter_list)} 个章节（疑似塌缩为单一正文）",
                    )
                )
                actions.append(
                    {
                        "actor": "agent",
                        "command": "tw tender ingest --kind procurement --file <招标文件>",
                        "reason": "重新拆分章节并确认章节树结构",
                    }
                )
            reqs = conn.execute(
                "SELECT req_id,title,requirement_domain,source_quote,material_kind,requirement_level,"
                "original_marker,score_points FROM v11_requirements WHERE project_id=? AND lot_id=? "
                "AND is_current=1",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            technical = [
                row
                for row in reqs
                if str(row["requirement_domain"] or "") == "technical" and str(row["source_quote"] or "").strip()
            ]
            external_anomaly = conn.execute(
                "SELECT * FROM tender_intake_anomalies WHERE project_id=? AND lot_id=? "
                "AND resolved_at IS NULL AND anomaly_code='EXTERNAL_TECH_SPEC_ATTACHMENT_REQUIRED' "
                "ORDER BY created_at DESC LIMIT 1",
                (scope.project_id, scope.lot_id),
            ).fetchone()
            if not technical:
                if external_anomaly is not None:
                    target = str(external_anomaly["source_doc_id"] or scope.lot_id)
                    anomalies.append(
                        anomaly(
                            "EXTERNAL_TECH_SPEC_ATTACHMENT_REQUIRED",
                            target_id=target,
                            evidence=str(external_anomaly["summary"] or "运营商/政企分离式技术规范书未上传"),
                            actor="human",
                        )
                    )
                    actions.append(
                        {
                            "actor": "human",
                            "command": "tw tender ingest --kind procurement --file <独立技术规范书.docx>",
                            "reason": "请补充上传独立技术规范书，否则技术需求域为空",
                        }
                    )
                else:
                    anomalies.append(
                        anomaly(
                            "TECH_DOMAIN_EMPTY",
                            target_id=scope.lot_id,
                            evidence="存在技术需求线索但 technical 域条款数为 0",
                        )
                    )
                    actions.append(
                        {
                            "actor": "agent",
                            "command": "tw tender extract-chapter",
                            "reason": "提取技术规范章节并重新归类 technical 域",
                        }
                    )
            warnings = conn.execute(
                "SELECT * FROM tender_extraction_warnings WHERE project_id=? AND lot_id=? AND state='open' "
                "ORDER BY created_at",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            for anomaly_row in conn.execute(
                "SELECT * FROM tender_intake_anomalies WHERE project_id=? AND lot_id=? "
                "AND resolved_at IS NULL AND severity='blocking'",
                (scope.project_id, scope.lot_id),
            ).fetchall():
                if str(anomaly_row["anomaly_code"] or "") == "SCANNED_PDF_NEEDS_OCR":
                    anomalies.append(
                        anomaly(
                            "SCANNED_PDF_NEEDS_OCR",
                            target_id=str(anomaly_row["source_doc_id"] or anomaly_row["anomaly_id"]),
                            evidence=str(anomaly_row["summary"] or "扫描页未完成 OCR"),
                        )
                    )
                    actions.append(
                        {
                            "actor": "agent",
                            "command": "tw tender ingest --kind procurement --file <扫描版招标文件.pdf>",
                            "reason": "使用 DeepSeek 视觉 OCR 重新识别扫描页",
                        }
                    )
            for row in warnings:
                kind = str(row["warning_kind"] or "")
                if kind == "scanned_page_unocr":
                    anomalies.append(
                        anomaly(
                            "SCANNED_PDF_NEEDS_OCR",
                            target_id=str(row["source_doc_id"] or row["warning_id"]),
                            evidence=f"扫描页未完成 OCR：{row['page_or_section'] or row['detail_message']}",
                        )
                    )
                    actions.append(
                        {
                            "actor": "agent",
                            "command": "tw tender ingest --kind procurement --file <扫描版招标文件.pdf>",
                            "reason": "使用 DeepSeek 视觉 OCR 重新识别扫描页",
                        }
                    )
                if str(row["importance_level"] or "") in {"star_disqualify", "blocking"}:
                    anomalies.append(
                        anomaly(
                            "STAR_CLAUSE_UNCOVERED",
                            target_id=str(row["created_req_id"] or row["warning_id"]),
                            evidence=str(row["detail_message"] or row["source_quote"] or "存在未处理 ★ 阻断告警")[:200],
                        )
                    )
                    actions.append(
                        {
                            "actor": "agent",
                            "command": "tw tender warnings",
                            "reason": "处理未解决的 ★/▲ 关键条款告警",
                        }
                    )
            deadline = _resolve_tender_bid_deadline(conn, scope, int(state["baseline_revision"]))
            if not deadline:
                anomalies.append(
                    anomaly(
                        "BID_DEADLINE_MISSING",
                        severity="warning",
                        auto_fixable=True,
                        target_id=scope.lot_id,
                        evidence="投标截止时间未设置",
                    )
                )
                actions.append(
                    {
                        "actor": "agent",
                        "command": 'tw tender timeline --set-json \'{"bid_deadline":"YYYY-MM-DD"}\'',
                        "reason": "补充投标截止时间",
                    }
                )
            if reqs:
                covered = sum(1 for row in reqs if str(row["material_kind"] or "").strip())
                if covered / max(1, len(reqs)) < 0.60:
                    anomalies.append(
                        anomaly(
                            "MATERIAL_KIND_COVERAGE_LOW",
                            severity="warning",
                            auto_fixable=True,
                            target_id=scope.lot_id,
                            evidence=f"material_kind 覆盖率 {covered}/{len(reqs)} < 60%",
                        )
                    )
        coverage = {}
        with self.repo.open_readonly(scope, actor) as (_p2, conn2, _r2):
            coverage = _tender_coverage_probe(conn2, scope, list(reqs), anomalies, actions)
        return _result(
            anomalies,
            actions,
            details={
                "chapter_count": len(chapter_list),
                "requirement_count": len(reqs),
                "technical_requirement_count": len(technical),
                "baseline_revision": int(state["baseline_revision"]),
                **coverage,
            },
        )

    # --------------------------------------------------------------- deviation
    def verify_deviation(
        self, scope: Scope, actor: ActorContext, *, file_path: Path | str | None = None, domain: str = "all"
    ) -> dict[str, Any]:
        if domain not in {"all", "technical", "commercial"}:
            raise InvalidInputError("domain 仅支持 technical / commercial / all", field="domain")
        anomalies: list[dict[str, Any]] = []
        actions: list[dict[str, Any]] = []
        target_domains: tuple[str, ...] = ("technical", "commercial") if domain == "all" else (domain,)
        domain_labels = {"technical": "技术", "commercial": "商务"}
        applicable_domains: list[str] = []
        not_applicable_domains: list[str] = []
        domain_status: dict[str, dict[str, Any]] = {}
        unknown_req_count = 0
        orphan_row_count = 0
        stale_revision_row_count = 0
        human_locked_row_count = 0
        pending_evidence_row_count = 0
        has_text_cleanup_issue = False
        with self.repo.open_readonly(scope, actor) as (_paths, conn, _repo):
            current_reqs = conn.execute(
                "SELECT req_id,revision,requirement_domain,requirement_level,original_marker "
                "FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 "
                "ORDER BY req_id",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            req_by_domain: dict[str, list[Any]] = {"technical": [], "commercial": []}
            unknown_reqs: list[Any] = []
            for req in current_reqs:
                req_domain = str(req["requirement_domain"] or "").strip()
                if req_domain in req_by_domain:
                    req_by_domain[req_domain].append(req)
                else:
                    unknown_reqs.append(req)
            unknown_req_count = len(unknown_reqs)

            rows = conn.execute(
                "SELECT c.row_id,c.display_order,c.human_locked,c.readiness,c.verdict AS current_verdict,"
                "c.domain AS row_domain,c.rich_spans_json AS current_rich_spans_json,"
                "d.req_id,d.response_text,d.verdict,d.body_json,d.requirement_revision,"
                "r.revision AS current_req_revision,"
                "r.requirement_level,r.original_marker,r.source_quote,r.requirement_domain,r.material_kind,r.title "
                "FROM deviation_current c JOIN deviation_rows_v11 d ON d.project_id=c.project_id "
                "AND d.lot_id=c.lot_id AND d.row_id=c.row_id AND d.revision=c.current_revision "
                "LEFT JOIN v11_requirements r ON r.project_id=c.project_id AND r.lot_id=c.lot_id "
                "AND r.req_id=d.req_id AND r.is_current=1 "
                "WHERE c.project_id=? AND c.lot_id=? AND c.is_deleted=0 ORDER BY c.display_order,c.row_id",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            filtered = [row for row in rows if domain == "all" or str(row["requirement_domain"] or "") == domain]

            valid_row_counts: dict[str, int] = {"technical": 0, "commercial": 0}
            covered_req_ids_by_domain: dict[str, set[str]] = {"technical": set(), "commercial": set()}
            for row in rows:
                if bool(row["human_locked"]):
                    human_locked_row_count += 1
                body = json_load(row["body_json"], {}) or {}
                if (
                    str(row["readiness"] or "") == "red_pending"
                    or str(row["verdict"] or "") == "needs_review"
                    or str(row["current_verdict"] or "") == "needs_review"
                    or str(body.get("deviation_flag") or "") == "pending_evidence"
                ):
                    pending_evidence_row_count += 1
                req_id = str(row["req_id"] or "").strip()
                current_req_rev = row["current_req_revision"]
                row_req_rev = row["requirement_revision"]
                if not req_id or current_req_rev is None:
                    orphan_row_count += 1
                    continue
                if row_req_rev is None or int(row_req_rev) != int(current_req_rev):
                    stale_revision_row_count += 1
                    continue
                req_domain = str(row["requirement_domain"] or "").strip()
                row_domain = str(row["row_domain"] or "").strip()
                if req_domain not in valid_row_counts:
                    continue
                if row_domain and row_domain != req_domain:
                    continue
                if not _is_substantive_deviation_response(str(row["response_text"] or "")):
                    continue
                covered_req_ids_by_domain[req_domain].add(req_id)
                valid_row_counts[req_domain] += 1

            for row in filtered:
                row_id = str(row["row_id"])
                response = str(row["response_text"] or "")
                body = json_load(row["body_json"], {}) or {}
                note = str(body.get("deviation_note") or "")
                combined = f"{response}\n{note}"
                if re.search(r"[≥≤]|>=|<=|我方将|我们将|我司将|待补充证据", combined):
                    has_text_cleanup_issue = True
                    anomalies.append(
                        anomaly(
                            "DEVIATION_INEQUALITY_REMAINING",
                            target_id=row_id,
                            evidence=f"投标规格/应答含未清洗比较符或工单承诺：{combined[:100]}",
                        )
                    )
                if "|" in combined or re.search(
                    r"REQ-[A-Za-z0-9_-]+|ROW-[A-Za-z0-9_-]+|GAP-[A-Za-z0-9_-]+|MOD-[A-Za-z0-9_-]+",
                    combined,
                ):
                    has_text_cleanup_issue = True
                    anomalies.append(
                        anomaly(
                            "INTERNAL_ID_LEAK",
                            target_id=row_id,
                            evidence=f"单元格残留管道符或内部 ID：{combined[:100]}",
                        )
                    )
                if not row_id:
                    continue

            total_known_reqs = len(req_by_domain["technical"]) + len(req_by_domain["commercial"])
            if not current_reqs:
                anomalies.append(
                    anomaly(
                        "DEVIATION_INEQUALITY_REMAINING",
                        target_id=scope.lot_id,
                        auto_fixable=False,
                        evidence="当前项目标段无有效招标条款，无法判定偏离表适用性或通过校验",
                    )
                )
                actions.append(
                    {
                        "actor": "agent",
                        "command": "tw tender ingest --kind procurement --file <招标文件>",
                        "reason": "先导入并拆分当前标段招标条款，再生成并核验偏离表",
                    }
                )
            elif unknown_reqs:
                unknown_ids = [str(req["req_id"]) for req in unknown_reqs[:5]]
                anomalies.append(
                    anomaly(
                        "DEVIATION_INEQUALITY_REMAINING",
                        target_id=unknown_ids[0],
                        auto_fixable=False,
                        evidence=f"存在域未知的当前条款 {len(unknown_reqs)} 条（示例：{','.join(unknown_ids)}），无法豁免或证明通过",
                    )
                )
                actions.append(
                    {
                        "actor": "human",
                        "command": "tw tender view",
                        "reason": "核实并修正域未知条款的 technical/commercial 归属后重新核验",
                    }
                )

            markers = [
                req
                for req in current_reqs
                if str(req["requirement_domain"] or "").strip() in target_domains
                and (
                    str(req["original_marker"] or "") in {"★", "▲", "#"}
                    or str(req["requirement_level"] or "") in {"star_disqualify", "triangle_key"}
                )
            ]

            for d in target_domains:
                d_label = domain_labels[d]
                req_count = len(req_by_domain[d])
                valid_count = valid_row_counts[d]
                d_markers = [req for req in markers if str(req["requirement_domain"] or "").strip() == d]
                covered_markers = sum(1 for req in d_markers if str(req["req_id"]) in covered_req_ids_by_domain[d])
                uncovered_markers = len(d_markers) - covered_markers

                if not current_reqs:
                    status = "unknown"
                    reason = "当前标段无有效条款"
                elif unknown_reqs and req_count == 0:
                    status = "unknown"
                    reason = "存在域未知条款，不能豁免"
                elif req_count == 0 and total_known_reqs > 0 and not unknown_reqs:
                    status = "not_applicable"
                    reason = f"当前标段无{d_label}条款，该域不适用"
                    not_applicable_domains.append(d)
                else:
                    status = "applicable"
                    reason = ""
                    applicable_domains.append(d)
                    if valid_count == 0:
                        anomalies.append(
                            anomaly(
                                "DEVIATION_INEQUALITY_REMAINING",
                                target_id=f"{scope.lot_id}:{d}",
                                evidence=(
                                    f"{d_label}偏离表缺少关联当前条款版本且含实质内容的有效应答"
                                    f"（条款 {req_count} 条，有效应答 0 条，孤行 {orphan_row_count} 条，旧版行 {stale_revision_row_count} 条）"
                                ),
                            )
                        )
                        actions.append(
                            {
                                "actor": "agent",
                                "command": f"tw deviation draft --kind {d} --resume",
                                "reason": f"补齐{d_label}偏离表当前条款版本的实质应答并重新核验",
                            }
                        )
                domain_status[d] = {
                    "status": status,
                    "requirement_count": req_count,
                    "valid_row_count": valid_count,
                    "covered_marker_count": covered_markers,
                    "uncovered_marker_count": uncovered_markers,
                    **({"reason": reason} if reason else {}),
                }

            for marker in markers:
                req_id = str(marker["req_id"])
                marker_domain = str(marker["requirement_domain"] or "").strip()
                if req_id not in covered_req_ids_by_domain.get(marker_domain, set()):
                    anomalies.append(
                        anomaly(
                            "STAR_CLAUSE_UNCOVERED",
                            target_id=req_id,
                            evidence=f"{domain_labels.get(marker_domain, marker_domain)} ★/▲/# 关键条款未覆盖于同域当前版本偏离表",
                        )
                    )
                    actions.append(
                        {
                            "actor": "agent",
                            "command": f"tw deviation draft --kind {marker_domain} --resume",
                            "reason": f"补齐 {req_id} 同域关键条款应答并重新核验",
                        }
                    )
        if has_text_cleanup_issue:
            actions.append(
                {
                    "actor": "agent",
                    "command": f"tw deviation draft --kind {domain} --resume",
                    "reason": "清洗比较符/工单腔并重新执行 deviation verify",
                }
            )
        engine: str | None = None
        file_structure: dict[str, Any] | None = None
        if file_path:
            target = Path(file_path)
            ok, errors, engine = validate_ooxml_artifact(target)
            if not ok:
                anomalies.append(
                    anomaly(
                        "OFFICE_SCHEMA_ERROR",
                        target_id=str(target),
                        evidence=errors[0].get("message", "OOXML 校验失败"),
                    )
                )
            else:
                file_structure = self._verify_deviation_file_structure(
                    target,
                    scope=scope,
                    actor=actor,
                    domain=domain,
                    applicable_domains=applicable_domains,
                    markers=list(markers),
                    anomalies=anomalies,
                    actions=actions,
                    ledger_rows=list(rows),
                )
        details: dict[str, Any] = {
            "row_count": len(filtered),
            "ooxml_validator": engine if file_path else None,
            "domain": domain,
            "applicable_domains": applicable_domains,
            "not_applicable_domains": not_applicable_domains,
            "domain_status": domain_status,
            "unknown_domain_requirement_count": unknown_req_count,
            "orphan_row_count": orphan_row_count,
            "stale_revision_row_count": stale_revision_row_count,
            "human_locked_row_count": human_locked_row_count,
            "pending_evidence_row_count": pending_evidence_row_count,
        }
        if file_structure is not None:
            c = file_structure.get("main_columns") or {}
            details["main_sheet"] = file_structure.get("main_sheet")
            details["main_header_row"] = file_structure.get("main_header_row")
            details.update(main_columns=c, tender_spec_col=c.get("tender_spec"), bid_spec_col=c.get("bid_spec"))
            details["main_sheets"] = file_structure.get("main_sheets") or []
            details["evidence_sheets"] = file_structure.get("evidence_sheets") or []
            details["main_data_row_count"] = file_structure.get("main_data_row_count")
            details["main_valid_row_count"] = file_structure.get("main_valid_row_count")
        return _result(anomalies, actions, details=details)

    def validate_deviation_export_bytes(
        self, scope: Scope, actor: ActorContext, data: bytes, *, domain: str = "technical"
    ) -> dict[str, Any]:
        """Reject header-only / evidence-only / verdict-only exported workbooks before CLI writes the file."""

        def template_loader() -> dict[str, Any] | None:
            with self.repo.open_readonly(scope, actor) as (_paths, conn, _repo):
                return _load_active_deviation_template(conn, scope, domain, None)

        return validate_deviation_workbook_bytes(data, template_loader=template_loader)

    def _verify_deviation_file_structure(
        self,
        target: Path,
        *,
        scope: Scope,
        actor: ActorContext,
        domain: str,
        applicable_domains: Any = None,
        markers: list[Any],
        anomalies: list[dict[str, Any]],
        actions: list[dict[str, Any]],
        ledger_rows: Sequence[Any] | None = None,
    ) -> dict[str, Any]:
        """Recognize the deviation main sheet (read-only) and bind all file checks to it."""
        from openpyxl import load_workbook

        from core.services.workbench.deviation.sheet_structure import recognize_main_sheet

        def template_loader() -> dict[str, Any] | None:
            with self.repo.open_readonly(scope, actor) as (_paths, conn, _repo):
                return _load_active_deviation_template(conn, scope, domain, applicable_domains)

        anomaly_start = len(anomalies)
        bound: dict[str, Any] = dict(
            main_sheet=None,
            main_header_row=None,
            main_columns={},
            main_sheets=[],
            evidence_sheets=[],
            main_data_row_count=None,
            main_valid_row_count=None,
        )
        try:
            workbook = load_workbook(target, data_only=False, read_only=False, rich_text=True)
        except Exception as exc:
            anomalies.append(
                anomaly(
                    "OFFICE_SCHEMA_ERROR",
                    target_id=str(target),
                    evidence=f"Excel 回读失败：{type(exc).__name__}",
                    user_message="偏离表文件读取失败或已损坏，本次无法核验表格内容；请重新导出标准的 Excel（.xlsx）文件后再上传核验。",
                )
            )
            return bound
        try:
            result = recognize_main_sheet(workbook, template_loader=template_loader)
            anomalies.extend(result.get("anomalies") or [])
            actions.extend(_executable_sheet_actions(result.get("actions") or []))
            if result.get("ok"):
                bound["main_sheet"] = result.get("main_sheet")
                bound["main_header_row"] = result.get("main_header_row")
                bound["main_columns"] = result.get("main_columns") or {}
                bound["main_sheets"] = list(result.get("main_sheets") or [])
                bound["evidence_sheets"] = result.get("evidence_sheets") or []
                if domain == "all":
                    recognized_mains = list(bound["main_sheets"])
                    titles = [str(item.get("sheet") or "") for item in recognized_mains]
                    expected = [d for d in (applicable_domains or []) if d in {"technical", "commercial"}]
                    # 按表种（确认 table_kind 与主表 domain）而非“技术偏离表/商务偏离表”完整子串判定双表缺页。
                    confirmed_kind = ""
                    try:
                        from core.services.workbench.deviation.confirmation import get_deviation_confirmation

                        confirmed_kind = str(
                            get_deviation_confirmation(self.repo, scope, actor).get("table_kind") or ""
                        )
                    except Exception:
                        confirmed_kind = ""
                    single_table_confirmed = confirmed_kind in {"unified", "technical", "commercial"}
                    explicit_dual = len(recognized_mains) >= 2 or (len(expected) >= 2 and not single_table_confirmed)
                    if explicit_dual and len(expected) >= 2:
                        have = {str(item.get("domain") or "") for item in recognized_mains if item.get("domain")}
                        missing_domains = [d for d in expected if d not in have]
                        if missing_domains:
                            labels = {"technical": "技术", "commercial": "商务"}
                            miss_label = "、".join(labels[d] for d in missing_domains)
                            anomalies.append(
                                anomaly(
                                    "DEVIATION_FILE_MAIN_SHEET_MISSING",
                                    severity="blocking",
                                    auto_fixable=False,
                                    target_id=str(target),
                                    evidence=(
                                        f"双域偏离表缺少{miss_label}偏离主表"
                                        f"（现有主表：{'、'.join(titles) or '无'}）；删除任一主表均拒绝通过"
                                    ),
                                    user_message=(
                                        f"当前确认了技术、商务两类偏离内容，但文件中缺少{miss_label}偏离主表，"
                                        "无法核对全部条款是否都已应答；请补齐对应工作表，或从系统重新导出完整偏离表后再核验。"
                                    ),
                                )
                            )
                            actions.append(
                                {
                                    "actor": "human",
                                    "command": "tw deviation export-xlsx --domain all --out <偏离表.xlsx>",
                                    "reason": "重新导出同时包含技术与商务偏离主表的完整工作簿后核验",
                                }
                            )
                self._run_bound_deviation_file_checks(
                    workbook, bound, markers, anomalies, actions, domain=domain, ledger_rows=ledger_rows
                )
            for item in anomalies[anomaly_start:]:
                if isinstance(item, dict):
                    item.setdefault(
                        "user_message",
                        "偏离表文件结构与当前表种要求不一致，本次核验未通过；请根据提示调整工作表或表头后重新上传核验。",
                    )
        finally:
            workbook.close()
        return bound

    def _run_bound_deviation_file_checks(
        self,
        workbook: Any,
        bound: dict[str, Any],
        markers: list[Any],
        anomalies: list[dict[str, Any]],
        actions: list[dict[str, Any]],
        *,
        domain: str = "all",
        ledger_rows: Sequence[Any] | None = None,
    ) -> None:
        from core.services.workbench.deviation import sheet_structure

        collect_main_row_validity = sheet_structure.collect_main_row_validity

        mains = list(bound.get("main_sheets") or [])
        if not mains and bound.get("main_sheet"):
            mains = [
                {
                    "sheet": str(bound.get("main_sheet") or ""),
                    "domain": None,
                    "header_row": int(bound.get("main_header_row") or 1),
                    "columns": dict(bound.get("main_columns") or {}),
                }
            ]
        answer_roles = ("bid_spec", "deviation_note", "deviation_verdict")
        try:
            total_data_rows = 0
            total_valid_rows = 0
            for main in mains:
                main_sheet = str(main.get("sheet") or "")
                header_row = int(main.get("header_row") or 1)
                cols = dict(main.get("columns") or {})
                answer_cols = {int(cols[role]) for role in answer_roles if cols.get(role)}
                ws = workbook[main_sheet]
                header_iter = ws.iter_rows(min_row=header_row, max_row=header_row, values_only=True)
                header_values = next(iter(header_iter), ())
                for col_no, header_value in enumerate(header_values, start=1):
                    header_role = sheet_structure._HEADER_ALIASES.get(
                        sheet_structure.normalize_header_text(header_value)
                    )
                    if header_role in answer_roles:
                        answer_cols.add(col_no)
                for merged in list(ws.merged_cells.ranges):
                    if merged.max_col - merged.min_col + 1 >= 3:
                        anomalies.append(
                            anomaly(
                                "DEVIATION_INEQUALITY_REMAINING",
                                target_id=f"{ws.title}!{merged.coord}",
                                evidence=f"主表存在跨 {merged.max_col - merged.min_col + 1} 列合并分组标题横幅行",
                            )
                        )
                for row in ws.iter_rows(min_row=header_row + 1):
                    for cell in row:
                        value = str(cell.value or "")
                        if not value:
                            continue
                        if int(getattr(cell, "column", 0) or 0) in answer_cols and re.search(
                            r"[≥≤]|>=|<=|我方将|待补充证据", value
                        ):
                            anomalies.append(
                                anomaly(
                                    "DEVIATION_INEQUALITY_REMAINING",
                                    target_id=f"{ws.title}!{cell.coordinate}",
                                    evidence=f"Excel 单元格含未清洗表述：{value[:60]}",
                                )
                            )
                        if "|" in value or re.search(r"REQ-|ROW-|GAP-", value):
                            anomalies.append(
                                anomaly(
                                    "INTERNAL_ID_LEAK",
                                    target_id=f"{ws.title}!{cell.coordinate}",
                                    evidence=f"Excel 单元格残留管道符或内部 ID：{value[:60]}",
                                )
                            )
                        if str(cell.value).startswith("=") and re.search(r"COUNTIF|SUMPRODUCT", value):
                            actions.append(
                                {
                                    "actor": "human",
                                    "command": "tw deviation verify --file <偏离表.xlsx>",
                                    "reason": "发现核对公式但缺少清单结构，请修复工作簿后重新核验",
                                }
                            )
                tender_col = int(cols.get("tender_spec") or 0)
                bid_col = int(cols.get("bid_spec") or 0)
                audit = collect_main_row_validity(
                    ws,
                    header_row=header_row,
                    tender_col=tender_col,
                    bid_col=bid_col,
                    is_response_ok=_is_substantive_deviation_response,
                )
                main["data_row_count"] = audit["data_row_count"]
                main["valid_row_count"] = audit["valid_row_count"]
                total_data_rows += int(audit["data_row_count"])
                total_valid_rows += int(audit["valid_row_count"])
                if audit["valid_row_count"] == 0:
                    anomalies.append(
                        anomaly(
                            "DEVIATION_FILE_NO_SUBSTANTIVE_ROWS",
                            severity="blocking",
                            auto_fixable=False,
                            target_id=f"{main_sheet}:{header_row}",
                            evidence=(
                                f"偏离主表「{main_sheet}」第 {header_row} 行表头下方候选数据行 {audit['data_row_count']} 行中，"
                                f"有效实质应答行数为 0（招标锚点缺失/无效 {audit['missing_anchor_count']} 行，投标应答非实质 "
                                f"{audit['weak_response_count']} 行；纯序号/数字、仅“无偏离/满足/符合/是/OK”判定词、占位词、"
                                f"公式及 Excel 错误值均不计入有效应答）。示例：{'；'.join(audit['invalid_samples']) or '无数据行'}"
                            ),
                        )
                    )
                    draft_kind = str(main.get("domain") or "")
                    if draft_kind not in {"technical", "commercial"}:
                        draft_kind = domain if domain in {"technical", "commercial"} else "technical"
                    actions.append(
                        {
                            "actor": "agent",
                            "command": f"tw deviation draft --kind {draft_kind} --resume",
                            "reason": (
                                f"在主表「{main_sheet}」投标应答列补齐对应招标要求列的实质参数与响应内容后重新导出，"
                                "再执行 deviation verify --file 核验"
                            ),
                        }
                    )
            if ledger_rows:
                _check_deviation_red_text(
                    workbook,
                    mains,
                    ledger_rows,
                    requested_domain=domain,
                    anomalies=anomalies,
                    actions=actions,
                )
            bound.update(
                main_sheets=mains,
                main_data_row_count=total_data_rows,
                main_valid_row_count=total_valid_rows,
            )
            check_name = next(iter(bound.get("evidence_sheets") or []), None)
            if markers and check_name is None:
                for marker in markers:
                    anomalies.append(
                        anomaly(
                            "STAR_CLAUSE_UNCOVERED",
                            target_id=str(marker["req_id"]),
                            evidence="导出 Excel 缺少 Sheet 2 ★▲佐证核对清单",
                        )
                    )
            elif markers and check_name is not None:
                check_ws = workbook[check_name]
                check_text = "\n".join(str(cell.value or "") for row in check_ws.iter_rows() for cell in row)
                for marker in markers:
                    req_id = str(marker["req_id"])
                    marker_char = str(marker["original_marker"] or "")
                    if marker_char == "#" and "#" not in check_text and req_id not in check_text:
                        anomalies.append(
                            anomaly(
                                "STAR_CLAUSE_UNCOVERED",
                                target_id=req_id,
                                evidence="Sheet 2 缺少 # 条款佐证核对项",
                            )
                        )
        except Exception as exc:
            failed_sheet = str(bound.get("main_sheet") or "") or None
            bound.update(
                main_sheet=None,
                main_header_row=None,
                main_columns={},
                main_sheets=[],
                evidence_sheets=[],
                main_data_row_count=None,
                main_valid_row_count=None,
            )
            anomalies.append(
                anomaly(
                    "OFFICE_SCHEMA_ERROR",
                    target_id=failed_sheet,
                    evidence=f"主表文件检查执行失败：{type(exc).__name__}",
                )
            )
            actions.append(
                {
                    "actor": "human",
                    "command": "tw deviation export-xlsx --out <偏离表.xlsx>",
                    "reason": "文件检查异常已阻断，严禁静默跳过；请重新导出后核验",
                }
            )

    # ----------------------------------------------------------------- vendors
    def verify_vendors(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        pack_file: Path | str | None = None,
        tracker_file: Path | str | None = None,
        vendor_id: str | None = None,
    ) -> dict[str, Any]:
        anomalies: list[dict[str, Any]] = []
        actions: list[dict[str, Any]] = []
        if pack_file:
            target = Path(pack_file)
            ok, errors, _engine = validate_ooxml_artifact(target)
            if not ok:
                anomalies.append(
                    anomaly(
                        "OFFICE_SCHEMA_ERROR",
                        target_id=str(target),
                        evidence=errors[0].get("message", "备料单校验失败")[:200],
                    )
                )
            else:
                try:
                    from docx import Document

                    document = Document(str(target))
                    paragraphs = [p.text for p in document.paragraphs]
                    full_text = "\n".join(
                        paragraphs
                        + [cell.text for table in document.tables for row in table.rows for cell in row.cells]
                    )
                    for index, text in enumerate(paragraphs):
                        if not text.strip():
                            continue
                        anomalies.extend(
                            _bad_anomalies_for_text(
                                text, target_id=f"para#{index}", code="vendors", evidence_prefix="备料单泄露："
                            )
                        )
                    if re.search(
                        r"REQ-[A-Za-z0-9_-]+|GAP-[A-Za-z0-9_-]+|MOD-[A-Za-z0-9_-]+|"
                        r"\[\s*normal\s*\]",
                        full_text,
                    ) and not any(item["code"] == "INTERNAL_ID_LEAK" for item in anomalies):
                        anomalies.append(
                            anomaly(
                                "INTERNAL_ID_LEAK",
                                target_id="para#0",
                                evidence="备料单正文泄露内部编号或 [normal] 标记",
                            )
                        )
                    first = next((text.strip() for text in paragraphs if text.strip()), "")
                    if not first.startswith("一、制造厂家授权书"):
                        anomalies.append(
                            anomaly(
                                "OFFICE_SCHEMA_ERROR",
                                target_id="para#0",
                                evidence=f"首段非『一、制造厂家授权书』：{first[:60]}",
                            )
                        )
                    if "TOC" in document.element.xml:
                        anomalies.append(
                            anomaly("OFFICE_SCHEMA_ERROR", target_id="document", evidence="备料单包含目录域（TOC）")
                        )
                    skeleton = ("一、制造厂家授权书", "二、", "三、", "四、", "五、")
                    missing = [item for item in skeleton if item not in full_text]
                    if missing:
                        anomalies.append(
                            anomaly(
                                "OFFICE_SCHEMA_ERROR",
                                target_id="structure",
                                evidence=f"传统五段骨架缺失：{','.join(missing)}",
                            )
                        )
                    if re.search(r"[:：]\s*\[?(?:AI|人工智能)\s*(?:提示|生成)", full_text) or (
                        'w:fill="D9E2F3"' in document.element.xml or 'w:fill="DCE6F1"' in document.element.xml
                    ):
                        anomalies.append(
                            anomaly(
                                "WORK_ORDER_TONE_LEAK", target_id="document", evidence="备料单包含浅蓝灰底 AI 提示框"
                            )
                        )
                except Exception as exc:
                    anomalies.append(
                        anomaly(
                            "OFFICE_SCHEMA_ERROR",
                            target_id=str(target),
                            evidence=f"备料单回读失败：{type(exc).__name__}",
                        )
                    )
        if tracker_file:
            target = Path(tracker_file)
            ok, errors, _engine = validate_ooxml_artifact(target)
            if not ok:
                anomalies.append(
                    anomaly(
                        "OFFICE_SCHEMA_ERROR",
                        target_id=str(target),
                        evidence=errors[0].get("message", "核对表校验失败")[:200],
                    )
                )
            else:
                try:
                    from openpyxl import load_workbook

                    workbook = load_workbook(target, data_only=False, rich_text=True)
                    ws = workbook.worksheets[0]
                    headers = [str(cell.value or "").strip() for cell in ws[1]]
                    if len(headers) != 6:
                        anomalies.append(
                            anomaly(
                                "OFFICE_SCHEMA_ERROR",
                                target_id=str(target),
                                evidence=f"核对表列数应为 6，实际 {len(headers)}",
                            )
                        )
                    formulas = [
                        str(cell.value)
                        for row in ws.iter_rows()
                        for cell in row
                        if str(cell.value or "").startswith("=")
                    ]
                    if not any("COUNTA" in item or "COUNTIF" in item for item in formulas):
                        anomalies.append(
                            anomaly(
                                "OFFICE_SCHEMA_ERROR",
                                target_id=str(target),
                                evidence="核对表底部缺少真实 COUNTA/COUNTIF 公式",
                            )
                        )
                    workbook.close()
                except Exception as exc:
                    anomalies.append(
                        anomaly(
                            "OFFICE_SCHEMA_ERROR",
                            target_id=str(target),
                            evidence=f"核对表回读失败：{type(exc).__name__}",
                        )
                    )
        try:
            from core.storage.assets_db import AssetPoolRepository

            pool = AssetPoolRepository(self.core.projects_root)
            assets = {str(item["asset_id"]): item for item in pool.list_assets()} if pool.db_path.exists() else {}
        except Exception:
            assets = {}
        with self.repo.open_readonly(scope, actor) as (_paths, conn, _repo):
            try:
                bindings = conn.execute(
                    "SELECT * FROM project_asset_bindings WHERE project_id=? AND lot_id=?"
                    + (" AND vendor_id=?" if vendor_id else ""),
                    (scope.project_id, scope.lot_id, *([vendor_id] if vendor_id else [])),
                ).fetchall()
            except Exception:
                bindings = []
            for binding in bindings:
                data = dict(binding)
                asset_id = str(data.get("asset_id") or "")
                asset = assets.get(asset_id)
                if asset and asset.get("third_party_trace_status") == "trace_found":
                    anomalies.append(
                        anomaly(
                            "THIRD_PARTY_TRACE_LEAK",
                            target_id=asset_id,
                            evidence=f"已绑定资产存在未清理第三方痕迹：{asset.get('title')}",
                        )
                    )
                    actions.append(
                        {
                            "actor": "agent",
                            "command": "tw assets audit-reuse",
                            "reason": "清理第三方痕迹或重新出具资产后再绑定",
                        }
                    )
        return _result(
            anomalies,
            actions,
            details={
                "pack_checked": bool(pack_file),
                "tracker_checked": bool(tracker_file),
                "binding_count": len(bindings),
            },
        )

    # ------------------------------------------------------------------- draft
    def verify_draft(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        module_id: str | None = None,
        file_path: Path | str | None = None,
        profile: str = "working",
    ) -> dict[str, Any]:
        if profile not in {"working", "formal"}:
            raise InvalidInputError("profile 仅支持 working / formal", field="profile")
        anomalies: list[dict[str, Any]] = []
        actions: list[dict[str, Any]] = []
        with self.repo.open_readonly(scope, actor) as (_paths, conn, _repo):
            if module_id:
                modules = conn.execute(
                    "SELECT m.module_id,m.current_revision,r.title FROM document_modules m "
                    "JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id "
                    "AND r.module_id=m.module_id AND r.revision=m.current_revision "
                    "WHERE m.project_id=? AND m.lot_id=? AND m.module_id=?",
                    (scope.project_id, scope.lot_id, module_id),
                ).fetchall()
            else:
                modules = conn.execute(
                    "SELECT m.module_id,m.current_revision,r.title FROM document_modules m "
                    "JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id "
                    "AND r.module_id=m.module_id AND r.revision=m.current_revision "
                    "WHERE m.project_id=? AND m.lot_id=? AND m.outline_removed_at IS NULL "
                    "ORDER BY m.ordinal",
                    (scope.project_id, scope.lot_id),
                ).fetchall()
            if not modules:
                anomalies.append(
                    anomaly(
                        "CHAPTER_COLLAPSED_SINGLE_BODY",
                        target_id=module_id or scope.lot_id,
                        evidence="未找到可校验的正文章节",
                    )
                )
            from core.services.workbench.slice3 import BRACKET_RE, _LEGAL_BRACKET_RE

            req_rows = conn.execute(
                "SELECT req_id,source_quote,material_kind FROM v11_requirements "
                "WHERE project_id=? AND lot_id=? AND is_current=1",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            all_numbers: set[str] = set()
            req_anchors: list[tuple[str, str]] = []
            for req in req_rows:
                quote = str(req["source_quote"] or "")
                for match in re.finditer(
                    r"\d+(?:\.\d+)?\s*(?:[A-Za-z%]+|个|台|套|年|月|天|小时|分钟|TB|GB|Gbps|Mbps|ms|MHz|核|口)", quote
                ):
                    req_anchors.append((str(req["req_id"]), match.group(0).replace(" ", "")))
            for module in modules:
                mid = str(module["module_id"])
                row = conn.execute(
                    "SELECT blocks_json,inline_placeholders_json FROM editor_documents "
                    "WHERE project_id=? AND lot_id=? AND target_kind='module' AND target_id=? "
                    "ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, mid),
                ).fetchone()
                blocks = json_load(row["blocks_json"], []) if row is not None else []
                placeholders = (
                    json_load(row["inline_placeholders_json"], [])
                    if row is not None and "inline_placeholders_json" in list(row.keys())
                    else []
                )
                seen_paragraphs: set[str] = set()
                for block in blocks if isinstance(blocks, list) else []:
                    if not isinstance(block, dict):
                        continue
                    text = str(block.get("text") or "")
                    block_id = str(block.get("block_id") or "")
                    if not text.strip():
                        continue
                    for match in re.finditer(
                        r"\d+(?:\.\d+)?\s*(?:[A-Za-z%]+|个|台|套|年|月|天|小时|分钟|TB|GB|Gbps|Mbps|ms|MHz|核|口)", text
                    ):
                        all_numbers.add(match.group(0).replace(" ", ""))
                    if re.search(
                        r"REQ-[A-Za-z0-9_-]+|GAP-[A-Za-z0-9_-]+|MOD-[A-Za-z0-9_-]+|"
                        r"BLK-[A-Za-z0-9_-]+|\{\{\s*GAP:",
                        text,
                    ):
                        anomalies.append(
                            anomaly("INTERNAL_ID_LEAK", target_id=block_id, evidence=f"正文残留内部编号：{text[:80]}")
                        )
                    if re.search(
                        r"结论为待确认|尚未取得规格书|待补充证据|暂缺佐证|建议向厂商核实|"
                        r"本条存在风险需核实|我方将|我们将|我司将|\bTBD\b|\bTODO\b|[xX]{3,}",
                        text,
                    ):
                        anomalies.append(
                            anomaly(
                                "WORK_ORDER_TONE_LEAK",
                                target_id=block_id,
                                evidence=f"正文残留工单腔或禁词：{text[:80]}",
                            )
                        )
                    for match in BRACKET_RE.finditer(text):
                        span = match.group(0)
                        if not _LEGAL_BRACKET_RE.fullmatch(span):
                            anomalies.append(
                                anomaly(
                                    "WORK_ORDER_TONE_LEAK",
                                    target_id=block_id,
                                    evidence=f"正文存在违规括号：{span[:40]}",
                                )
                            )
                    normalized = re.sub(r"\s+", "", text)
                    if len(normalized) >= 20:
                        if normalized in seen_paragraphs and str(block.get("kind") or "") == "paragraph":
                            anomalies.append(
                                anomaly("WORK_ORDER_TONE_LEAK", target_id=block_id, evidence="存在重复应答段落")
                            )
                        seen_paragraphs.add(normalized)
                # module-level targeted drift detection: locate block with same unit but different number
                if req_anchors:
                    for block in blocks if isinstance(blocks, list) else []:
                        if not isinstance(block, dict):
                            continue
                        btext = str(block.get("text") or "")
                        bnums = {
                            m.group(0).replace(" ", "")
                            for m in re.finditer(
                                r"\d+(?:\.\d+)?\s*(?:[A-Za-z%]+|个|台|套|年|月|天|小时|分钟|TB|GB|Gbps|Mbps|ms|MHz|核|口)",
                                btext,
                            )
                        }
                        if not bnums:
                            continue
                        for _req_id, anchor in req_anchors:
                            if anchor in bnums:
                                continue
                            unit_match = re.search(
                                r"[A-Za-z%]+|个|台|套|年|月|天|小时|分钟|TB|GB|Gbps|Mbps|ms|MHz|核|口", anchor
                            )
                            unit = unit_match.group(0) if unit_match else ""
                            if unit and any(value.endswith(unit) for value in bnums):
                                anomalies.append(
                                    anomaly(
                                        "DEVIATION_INEQUALITY_REMAINING",
                                        target_id=str(block.get("block_id") or modules[0]["module_id"]),
                                        evidence=f"正文数值 {','.join(sorted(bnums))} 与招标锚点 {anchor} 不一致（数值漂移）",
                                    )
                                )
                                break
                if profile == "formal":
                    covered_texts = (
                        {str(entry.get("placeholder_text") or "") for entry in placeholders if isinstance(entry, dict)}
                        if isinstance(placeholders, list)
                        else set()
                    )
                    for block in blocks if isinstance(blocks, list) else []:
                        if not isinstance(block, dict):
                            continue
                        for match in re.finditer(r"【待填[^】]*】", str(block.get("text") or "")):
                            if match.group(0) not in covered_texts:
                                anomalies.append(
                                    anomaly(
                                        "RED_PLACEHOLDERS_REMAINING",
                                        target_id=str(block.get("block_id") or modules[0]["module_id"]),
                                        severity="blocking",
                                        auto_fixable=False,
                                        evidence=f"正式版残留红字占位：{match.group(0)}",
                                    )
                                )
                    for entry in placeholders if isinstance(placeholders, list) else []:
                        if not isinstance(entry, dict):
                            continue
                        placeholder_id = str(entry.get("placeholder_id") or "")
                        placeholder_text = str(entry.get("placeholder_text") or "")
                        if placeholder_text and not re.fullmatch(r"【待填[^】]{1,12}】", placeholder_text):
                            anomalies.append(
                                anomaly(
                                    "WORK_ORDER_TONE_LEAK",
                                    target_id=placeholder_id,
                                    evidence=f"红字占位形态不合法：{placeholder_text[:40]}",
                                )
                            )
                        if profile == "formal" and str(entry.get("status") or "open") == "open":
                            anomalies.append(
                                anomaly(
                                    "RED_PLACEHOLDERS_REMAINING",
                                    target_id=placeholder_id,
                                    severity="blocking",
                                    auto_fixable=False,
                                    evidence=f"正式版残留红字占位：{placeholder_text}",
                                )
                            )
        if file_path:
            target = Path(file_path)
            ok, errors, _engine = validate_ooxml_artifact(target)
            if not ok:
                anomalies.append(
                    anomaly(
                        "OFFICE_SCHEMA_ERROR",
                        target_id=str(target),
                        evidence=errors[0].get("message", "DOCX 校验失败")[:200],
                    )
                )
        if anomalies:
            actions.append(
                {
                    "actor": "agent",
                    "command": (
                        f"tw draft rewrite --module {module_id} --block-id <BLOCK_ID> --apply --wait --reason <理由>"
                        if module_id
                        else "tw draft rewrite --module <MID> --block-id <BLOCK_ID> --apply --wait --reason <理由>"
                    ),
                    "reason": "清理内部编号/工单腔/违规括号并复核数值锚点",
                }
            )
        return _result(
            anomalies,
            actions,
            details={
                "module_count": len(modules),
                "module_id": module_id,
                "profile": profile,
            },
        )
