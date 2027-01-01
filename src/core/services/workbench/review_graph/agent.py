"""Zero-API host work handlers for Module E: review.blind and review.recheck."""
from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from core.errors import InvalidInputError
from core.services.workbench.agent_work import WorkDomain, _dump, register_work_domain
from core.services.workbench.deviation.agent import _base_pkt, _pkt_wrap, _read_pkt
from core.services.workbench.repository import StaleRevisionError, digest, json_dump
from core.services.workbench.review_graph.reconcile import SIX_STATES, _dispositions
from core.services.workbench.review_ops import (
    _compact,
    _heading_level,
    _local_findings,
    _parse_docx,
    _parse_docx_bytes,
    _scope_blocks,
    _split_list,
)

_SEV = {"critical": "critical", "fatal": "critical", "blocking": "critical", "严重": "critical", "致命": "critical", "high": "high", "major": "high", "重要": "high", "高": "high", "medium": "medium", "moderate": "medium", "warning": "medium", "warn": "medium", "中": "medium", "low": "low", "minor": "low", "低": "low", "info": "info", "提示": "info"}
_STATE = {"fixed": "fixed", "已修": "fixed", "已修复": "fixed", "resolved": "fixed", "pending": "pending", "待补": "pending", "待补充": "pending", "open": "pending", "handed_to_commercial": "handed_to_commercial", "转商务": "handed_to_commercial", "转交商务": "handed_to_commercial", "accepted_risk": "accepted_risk", "决定保留": "accepted_risk", "接受风险": "accepted_risk", "accept_risk": "accepted_risk", "accepted": "accepted_risk", "保留": "accepted_risk", "new": "new", "新增": "new", "unreviewed_scope": "unreviewed_scope", "未审范围": "unreviewed_scope"}
_SELF = {"self_review", "self", "same_session", "writer_self_review", "self-check", "自查"}
_INDEP = {"independent_subagent", "independent", "fresh_session", "fresh_subagent", "independent_human", "clean_session", "isolated_subagent"}
_BID_KEYS = ("bid_docx", "bid_file", "bid_path", "target_docx", "target_file", "final_docx", "new_docx", "new_bid_docx", "revised_docx", "bid")
_PREV_KEYS = ("prev_findings", "prev_findings_file", "previous_findings", "prev_report", "prior_findings")
_SESSION_PLACEHOLDERS = {"n/a", "na", "none", "null", "nil", "undefined", "tbd", "todo", "default", "anonymous", "anon", "self", "self_review", "self-review", "writer", "reviewer", "session", "session_id", "id", "?", "??", "-", "agent", "subagent", "independent", "independent_subagent", "fresh_session", "clean_session", "占位", "未知", "同人", "同一会话", "相同会话"}


def _session_id(raw: Any) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    low = text.casefold()
    compact = re.sub(r"\s+", " ", low)
    if compact.startswith(("<", "{", "[")) and compact.endswith((">", "}", "]")):
        return None
    if any(token in compact for token in ("placeholder", "unknown", "占位", "未知", "example", "sample")):
        return None
    if compact.startswith("same") or compact in _SESSION_PLACEHOLDERS:
        return None
    return text


def _substantive(value: Any) -> bool:
    text = str(value or "").strip()
    if not text or not re.search(r"[^\W_]", text, re.UNICODE):
        return False
    return text.casefold() not in {"placeholder", "unknown", "n/a", "na", "none", "null", "nil", "undefined", "tbd", "todo"}


def _clean_tender(reqs: list[dict[str, Any]], docs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    out_reqs: list[dict[str, Any]] = []
    for r in reqs:
        q = next((str(r.get(k) or "").strip() for k in ("quote", "source_quote") if _substantive(r.get(k))), "")
        if not q:
            continue
        out_reqs.append({**r, "quote": q, "source_quote": q, "title": str(r.get("title") or "").strip()})
    out_docs: list[dict[str, Any]] = []
    for d in docs:
        txt = str(d.get("text") or "").strip()
        if not _substantive(txt):
            continue
        out_docs.append({**d, "text": txt})
    return out_reqs, out_docs


_REASON_USER_MESSAGES = {
    "quote_not_in_bid_ref": "这条审查发现引用的句子不在它所指向的那段标书原文里（可能引用了别的章节），为避免错挂位置这条没有采纳；请核对这句话实际所在的段落或块编号后重新提交。",
    "bid_ref_chapter_mismatch": "这条审查发现标注的章节和它指向的正文块实际所属章节不一致，系统已拦截跨章错引；请核对原文所在的真实章节并统一位置后重新提交。",
    "bid_ref_location_mismatch": "这条审查发现同时给了块编号和段落位置，但两者对不上（指向了不同的段落），为避免标错位置未采纳；请只保留正确的段落位置或让两者保持一致后重试。",
    "target_id_conflict": "这条审查发现里填写的几个块编号互相矛盾，系统无法确定该看哪一块；请只保留一个正确的块编号后重新提交。",
    "target_id_unknown": "这条审查发现指定的块编号在本次待审文件里不存在，未采纳；请对照本次任务包给出的目标编号重新填写。",
    "bid_ref_ambiguous": "这条审查发现给出的位置同时对应了好几个正文块，无法确定具体是哪一段，本次未采纳；请补充具体的块编号（如 B0001）或完整章节加段落号后重试。",
    "bid_ref_needs_block": "这条审查发现只写了章节名，没有指明具体段落、表格行或页码，无法准确定位原文；请补上具体段落位置或块编号后重新提交。",
    "bid_ref_unresolved": "这条审查发现写明的原文位置在本次待审文件里找不到，该条未采纳；请对照任务包里的块编号和段落位置重新核对后填写。",
    "tender_quote_not_found": "这条审查发现标注的招标依据原句在你提供的招标原文里没有找到，可能是记错原句或引错了资料，该条未采纳；请从招标原文复制准确的句子后再提交。",
}


def _error_user_message(msg: str, *, code: str | None = None, field: str | None = None, details: dict[str, Any] | None = None) -> str:
    det = details or {}
    reason = str(det.get("reason") or "")
    if reason in _REASON_USER_MESSAGES:
        return _REASON_USER_MESSAGES[reason]
    if reason == "stale_review_input":
        return "审查期间输入文件被修改或已不可读，为避免把过期的审查结论写进新稿，本次发布已取消；请基于最新文件重新准备审查任务并重新执行。"
    if code == "REVIEW_BID_QUOTE_REQUIRED":
        return "这条审查发现只引用了招标要求，没有给出投标文件里对应的原文句子，无法定位问题出在哪里，未采纳；请补上投标文件中的原句后重试。"
    if code == "REVIEW_QUOTE_REQUIRED" or "缺少 quotes" in msg:
        return "这条审查发现没有附上标书里的原文句子，无法核实问题依据，未采纳；请从所指位置复制原文片段填入后重试。"
    if code == "REVIEW_CHECKED_ID_UNKNOWN" or field == "checked_ids":
        return "已检查范围里包含了本次任务包之外或写错的块编号，本次提交未接收；请只填写本次任务包中实际检查过的目标编号。"
    if code == "EMPTY_REVIEW_SCOPE":
        return "你选择的审查范围内没有可审的正文内容，本次没有生成审查任务；请检查章节筛选条件是否过窄，或确认标书正文不为空后再试。"
    if field == "visual_coverage":
        return "图片核验填写的格式不对（应为对象，且图片数量为整数），本次未接收；请按实际查看的图片张数和核验状态重新填写。"
    if field == "max_rounds":
        return "复审轮次最多只能设为 1 或 2 轮，本次设置未生效；请把复审轮次改成 1 或 2 后重试。"
    if field in {"prev_findings", "dispositions"}:
        if "引用了不存在的上轮缺陷" in msg:
            return "人工处置里引用了上轮清单中不存在的缺陷编号，本次未处理；请核对上轮缺陷编号后再提交。"
        if "状态非法" in msg:
            return "人工处置决定的状态写法不对，本次未处理；请改用已修复、待补、转商务、接受风险等规定状态后重试。"
        return "上轮缺陷清单或人工处置记录缺失或格式不对，本次未处理；请核对上轮缺陷清单内容和处置状态格式后重试。"
    if "字节数超过" in msg or "超过大小限制" in msg:
        return "提供的文件或提交的结果超过了允许的大小上限，本次未处理；请精简超长内容或按分片大小拆分后重新提交。"
    if "input_digest" in msg:
        return "提交的结果与本次领取的任务包对不上（可能拿错了其他任务的结果），为避免张冠李戴未接收；请重新领取当前任务包并基于它填写后再提交。"
    if "skipped/unread" in msg:
        return "盲审要求如实覆盖任务范围内的内容，不能把未看的部分写成跳过或未读，本次未接收；请完成检查，或把确实未审的部分如实写入未审范围说明后重试。"
    if field == "bid_docx" or "文件" in msg and ("不存在" in msg or "路径" in msg or "PDF 无法解析" in msg):
        return "找不到可读取的标书文件，或文件格式/内容不符合要求，本次审查未能开始；请检查文件路径是否正确、是否为可正常打开的 Word/PDF 后重试。"
    if field == "file" or "不是合法 UTF-8 JSON" in msg or "JSON 根节点" in msg:
        return "任务说明文件或参数文件无法读取、不是有效的 JSON 格式，本次未执行；请检查文件路径与内容格式后重新提供。"
    if "路径非法" in msg or "路径" in msg and "非法" in msg:
        return "文件路径写法不合法（例如含有上级目录跳转符号），本次未处理；请改用正常、明确的文件路径后重试。"
    if field == "findings" or msg.startswith("findings["):
        if "缺少 bid_ref" in msg:
            return "有审查发现没写明问题出在投标文件哪个位置，无法核实，该条未采纳；请补上块编号、章节或段落位置后重试。"
        if "缺少 rule" in msg:
            return "有审查发现缺少规则或问题类别名称，无法归类，该条未采纳；请补上规则名称后重试。"
        if "severity" in msg:
            return "有审查发现的严重程度写法不对，该条未采纳；请使用严重、高、中、低之一后重试。"
        if "缺少 issue" in msg:
            return "有审查发现没写具体是什么问题，该条未采纳；请用一句话说明问题所在后重试。"
        if "confidence" in msg:
            return "有审查发现的把握度不是 0 到 1 之间的数字，该条未采纳；请改成 0 到 1 之间的小数后重试。"
        if "finding_id" in msg and "重复" in msg:
            return "本次提交里有两条审查发现用了同一个编号，无法区分，本次未接收；请为每条发现使用不同编号后重试。"
        return "某条审查发现的内容格式不符合要求，本次未采纳；请对照任务包给出的结果模板补全字段后重新提交。"
    clean = re.sub(r"findings\[\d+\]", "该条审查发现", msg)
    clean = re.sub(r"[A-Za-z_][A-Za-z0-9_]{2,}", "", clean)
    clean = re.sub(r"\s{2,}", " ", clean).strip(" ：:（）()")
    if len(clean) < 4 or not re.search(r"[\u4e00-\u9fff]", clean):
        return "本次审查提交的参数或内容未通过校验，对应步骤尚未完成；请对照任务包里的填写说明核对输入后重新提交。"
    return f"本次审查请求未通过校验：{clean}。对应内容尚未生效，请按上述说明修正后重试；如无法确认，请对照任务包填写说明核对。"


def _input_error(msg: str, *, code: str | None = None, field: str | None = None, details: dict[str, Any] | None = None) -> InvalidInputError:
    det = dict(details or {})
    det.setdefault("user_message", _error_user_message(msg, code=code, field=field, details=det))
    return InvalidInputError(msg, code=code, field=field, details=det)


def _need(bad: Any, msg: str, *, code: str | None = None, field: str | None = None, details: dict[str, Any] | None = None) -> None:
    if bad:
        raise _input_error(msg, code=code, field=field, details=details)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _path(raw: Any, field: str, suffix: str | tuple[str, ...], *, limit: int = 50 * 1024 * 1024) -> Path:
    text = str(raw or "").strip()
    suffixes = (suffix,) if isinstance(suffix, str) else tuple(suffix)
    _need(not text or "\x00" in text or ".." in re.split(r"[\\/]+", text), f"{field} 路径非法", field=field)
    p = Path(text).expanduser()
    _need(p.is_symlink() or not p.is_file() or p.suffix.lower() not in suffixes, f"{field} 不存在、为符号链接或格式非 {'/'.join(suffixes)}: {p}", field=field)
    _need(p.stat().st_size > limit, f"{field} 文件超过大小限制", field=field)
    return p.resolve(strict=True)


_REVIEW_MAX_BLOCKS = 16
_REVIEW_MAX_CHARS = 4500
_REVIEW_VISUAL_DIR = "review_visuals"


def _docx_bytes(data: bytes) -> dict[str, Any]:
    return _parse_docx_bytes(data, "<inline>", "bid_docx")


def _image_dims(blob: bytes) -> tuple[int, int]:
    try:
        from PIL import Image

        with Image.open(io.BytesIO(blob)) as im:
            return int(im.width), int(im.height)
    except Exception:
        return 0, 0


def _image_ext(blob: bytes, media_path: str = "") -> str:
    suffix = Path(media_path).suffix.lower()
    if suffix in {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff"}:
        return suffix
    try:
        from PIL import Image

        with Image.open(io.BytesIO(blob)) as im:
            fmt = str(im.format or "").lower()
        return {"png": ".png", "jpeg": ".jpg", "gif": ".gif", "bmp": ".bmp", "webp": ".webp", "tiff": ".tiff"}.get(fmt, ".bin")
    except Exception:
        return ".bin"


def _render_pdf_page(data: bytes, page_no: int) -> bytes | None:
    tool = shutil.which("pdftoppm")
    if not tool or not data:
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="tw-review-visual-") as td:
            pdf = Path(td) / "bid.pdf"
            pdf.write_bytes(data)
            prefix = Path(td) / "page"
            proc = subprocess.run(
                [tool, "-png", "-r", "110", "-f", str(page_no), "-l", str(page_no), "-singlefile", str(pdf), str(prefix)],
                capture_output=True, timeout=90, check=False,
            )
            out = Path(f"{prefix}.png")
            if proc.returncode == 0 and out.is_file():
                return out.read_bytes()
    except Exception:
        return None
    return None


def _pdf_parse(data: bytes, label: str) -> dict[str, Any]:
    from core.services.parsing.pdf_utils import PdfReader

    blocks, chapters, cur, pages = [], [], "未分章", 0
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if getattr(reader, "is_encrypted", False):
            try:
                reader.decrypt("")
            except Exception:
                pass
        for pno, page in enumerate(reader.pages, 1):
            pages += 1
            try:
                text = page.extract_text() or ""
            except Exception:
                text = ""
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            for ln in lines:
                if _heading_level(ln, "", "") == 1:
                    cur = ln
                    if ln not in chapters:
                        chapters.append(ln)
            body = "\n".join(lines).strip() or f"（第{pno}页为扫描图像，无文字层）"
            blocks.append({"chapter": cur, "headings": cur, "location": f"第{pno}页", "text": body, "comment_ids": [], "comment_count": 0, "rev_count": 0, "hrefs": [], "page": pno})
    except Exception as exc:
        raise _input_error(f"PDF 无法解析：{label} ({type(exc).__name__})", field="bid_docx", details={"user_message": "这份 PDF 文件已损坏、加密受限或格式异常，系统无法读取正文，本次审查未能开始；请更换可正常打开的 PDF，或转成 Word 后重试。"}) from exc
    return {"path": label, "blocks": blocks, "tables": [], "all_chapters": chapters, "comment_count": 0, "comment_refs": 0, "unreferenced_comment_ids": [], "revision_count": 0, "external_links": [], "image_count": pages, "submission_forensics": {}, "pages": pages, "is_pdf": True}


def _paths_from_conn(conn: Any, scope: Any) -> Any:
    try:
        from core.storage.db import ProjectPaths

        rows = conn.execute("PRAGMA database_list").fetchall()
        db_file = next((str(r[2]) for r in rows if r[1] == "main"), "")
        if not db_file:
            return None
        return ProjectPaths.for_project(Path(db_file).resolve().parent.parent, scope.project_id)
    except Exception:
        return None


def _export_visual_assets(parsed: dict[str, Any], data: bytes | None, *, run_id: str | None, dry_run: bool, conn: Any, scope: Any, label: str) -> tuple[list[dict[str, Any]], str, str, str | None]:
    total_images = int(parsed.get("image_count") or 0)
    if total_images <= 0:
        return [], "none", "", None
    paths = None if dry_run or not run_id else _paths_from_conn(conn, scope)
    assets: list[dict[str, Any]] = []
    status, note = "exported", ""

    def store(filename: str, blob: bytes) -> tuple[str | None, str]:
        sha = _sha(blob)
        if paths is not None and run_id:
            path = _dump(paths, scope.lot_id, ["agent_work", run_id, _REVIEW_VISUAL_DIR, filename], blob)
        else:
            path = None
        return path, sha

    def add_asset(blob: bytes, filename: str, *, chapter: str, page: Any, location: str, source_kind: str, extra: dict[str, Any] | None = None) -> None:
        path, sha = store(filename, blob)
        w, h = _image_dims(blob)
        item: dict[str, Any] = {
            "image_id": f"VIS-{len(assets) + 1:04d}",
            "path": path,
            "relative_path": f"agent_work/{run_id or '<run>'}/{_REVIEW_VISUAL_DIR}/{filename}",
            "sha256": sha,
            "chapter": chapter or "未分章",
            "page": page,
            "location": location,
            "width": w,
            "height": h,
            "width_px": w,
            "height_px": h,
            "bytes": len(blob),
            "source_kind": source_kind,
            "read_only": True,
        }
        if extra:
            item.update(extra)
        assets.append(item)

    if parsed.get("is_pdf"):
        if dry_run:
            return [], "planned", "", None
        if not shutil.which("pdftoppm"):
            return [], "renderer_unavailable", "PDF 页渲染器（pdftoppm）不可用，未导出只读页图，视觉核验未完成", None
        pages = int(parsed.get("pages") or total_images)
        for pno in range(1, pages + 1):
            blob = _render_pdf_page(data or b"", pno)
            if blob is None:
                status, note = "partial", f"PDF 第 {pno} 页渲染失败，未导出只读页图，视觉核验未完成"
                continue
            chapter = next((str(b.get("chapter") or "未分章") for b in parsed.get("blocks") or [] if int(b.get("page") or 0) == pno), "未分章")
            ext = _image_ext(blob, ".png")
            add_asset(blob, f"pdf_page_{pno:04d}_{_sha(blob)[:12]}{ext}", chapter=chapter, page=pno, location=f"第{pno}页", source_kind="pdf_page_render")
        if not assets and status == "exported":
            status = "renderer_unavailable"
    else:
        records: list[dict[str, Any]] = []
        if data:
            try:
                from core.services.workbench.review_graph.vision_select import _docx_embedded_image_records

                records = _docx_embedded_image_records(data, source_doc_id="bid", role="technical")
            except Exception:
                records = []
        blobs: dict[str, bytes] = {}
        if data:
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as zf:
                    for rec in records:
                        mp = str(rec.get("media_path") or "")
                        if mp and mp not in blobs:
                            try:
                                blobs[mp] = zf.read(mp)
                            except KeyError:
                                pass
            except Exception:
                pass
        for rec in records:
            mp = str(rec.get("media_path") or "")
            blob = blobs.get(mp)
            if not blob:
                continue
            sha = _sha(blob)
            ext = _image_ext(blob, mp)
            section = str(rec.get("section_path") or "")
            chapter = section.split("/")[0].strip() if section else "未分章"
            idx = int(rec.get("image_index") or len(assets) + 1)
            add_asset(blob, f"docx_img_{idx:04d}_{sha[:12]}{ext}", chapter=chapter or "未分章", page=rec.get("page_no"), location=f"块{rec.get('block_index')}" if rec.get("block_index") else f"段落{len(assets) + 1}", source_kind="docx_embedded_image", extra={"section_path": section, "media_path": mp})
        if not assets:
            status, note = "export_failed", "内嵌图片无法解码导出只读图片清单，视觉核验未完成"
        elif len(assets) < total_images:
            status, note = "partial", f"仅导出 {len(assets)}/{total_images} 张只读图片，剩余图片未导出，视觉核验未完成"
    visual_dir = str(Path(assets[0]["path"]).parent) if assets and assets[0].get("path") else None
    if paths is not None and run_id and assets:
        try:
            manifest_path = _dump(paths, scope.lot_id, ["agent_work", run_id, _REVIEW_VISUAL_DIR, "manifest.json"], {"run": run_id, "source": label, "count": len(assets), "status": status, "note": note, "assets": assets})
            for item in assets:
                if item.get("path"):
                    try:
                        Path(str(item["path"])).chmod(0o400)
                    except OSError:
                        pass
            try:
                Path(manifest_path).chmod(0o400)
            except OSError:
                pass
        except Exception:
            pass
    return assets, status, note, visual_dir


def _split_review_blocks(kept: list[dict[str, Any]], *, parts_count: Any, units_per_part: Any, spec: dict[str, Any]) -> list[list[dict[str, Any]]]:
    if not kept:
        return []
    if parts_count:
        k = min(max(1, int(parts_count)), len(kept))
        return [kept[i * len(kept) // k:(i + 1) * len(kept) // k] for i in range(k)]
    max_blocks = int(units_per_part or spec.get("units_per_part") or spec.get("max_blocks_per_part") or _REVIEW_MAX_BLOCKS)
    max_chars = int(spec.get("max_chars_per_part") or _REVIEW_MAX_CHARS)
    max_blocks, max_chars = max(1, max_blocks), max(1, max_chars)
    parts: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_chars, cur_ch = 0, ""
    for b in kept:
        n = len(str(b.get("text") or ""))
        ch = str(b.get("chapter") or "")
        chapter_break = ch != cur_ch and (len(cur) >= max(1, max_blocks // 2) or cur_chars >= max(1, max_chars // 2))
        if cur and (len(cur) >= max_blocks or cur_chars + n > max_chars or chapter_break):
            parts.append(cur)
            cur, cur_chars, cur_ch = [], 0, ""
        cur.append(b)
        cur_chars += n
        cur_ch = ch
    if cur:
        parts.append(cur)
    return parts


def _assign_visual_assets(assets: list[dict[str, Any]], parts_blocks: list[list[dict[str, Any]]]) -> list[list[dict[str, Any]]]:
    if len(parts_blocks) <= 1:
        return [list(assets)]
    out: list[list[dict[str, Any]]] = [[] for _ in parts_blocks]
    part_chapters = [{str(b.get("chapter") or "未分章") for b in blks} for blks in parts_blocks]
    part_pages = [{b.get("page") for b in blks if b.get("page") is not None} for blks in parts_blocks]
    for a in assets:
        idx = None
        pg = a.get("page")
        if pg is not None:
            for i, pages in enumerate(part_pages):
                if pg in pages:
                    idx = i
                    break
        if idx is None:
            ch = str(a.get("chapter") or "未分章")
            for i, chs in enumerate(part_chapters):
                if ch in chs:
                    idx = i
                    break
            if idx is None:
                for i, chs in enumerate(part_chapters):
                    if any(ch and (ch in c or c in ch) for c in chs):
                        idx = i
                        break
        out[0 if idx is None else idx].append(a)
    return out


_DOC_PATH_SUFFIXES = {".docx", ".pdf", ".doc", ".xlsx", ".txt", ".md"}
_STD_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*(?:/[A-Za-z0-9][A-Za-z0-9.-]*)+$")


def _looks_like_doc_path(value: str) -> bool:
    text = value.strip()
    if not text or "\n" in text or "\r" in text or "\x00" in text or len(text) > 512:
        return False
    # Sentence punctuation marks natural-language prose, never a bare file path.
    if re.search(r"[，。；;：!?！？]", text):
        return False
    has_prefix = bool(re.match(r"^(?:/|~/|\./|\.\./|\\\\|[A-Za-z]:[\\/])", text))
    if has_prefix:
        # Path prefix followed by a Chinese clause is prose (e.g. "/etc/nginx/conf.d 配置应自动备份").
        return not re.search(r"\s+[\u4e00-\u9fff]", text)
    suffix = Path(text).suffix.lower()
    try:
        if suffix in _DOC_PATH_SUFFIXES and not re.search(r"\s", text):
            p = Path(text).expanduser()
            if p.is_file() and not p.is_symlink():
                return True
    except OSError:
        pass
    if re.search(r"\s", text):
        # Bare phrases with spaces such as "Deliver reports in .pdf" or "提供 .docx/.pdf 双格式报告".
        return False
    if suffix in _DOC_PATH_SUFFIXES:
        stem = text[: len(text) - len(Path(text).suffix)]
        # Sentences ending in a bare extension like "交付文件格式必须为.docx" are prose, not filenames.
        return not (
            stem.endswith(("为", "于", "成", "式", "在", "用", "按", "以", "出"))
            or re.search(r"(必须|应当|应该|不得|不能|限于|仅限|导出|保存|转换)$", stem) is not None
        )
    if "/" in text or "\\" in text:
        # Standards and protocol names such as GB/T22239-2019 or HL7/FHIR, not paths.
        return not (_STD_CODE_RE.fullmatch(text) or re.search(r"[\u4e00-\u9fff]", text))
    return False


def _tender_path_docs(raw: str, field: str) -> tuple[list[dict[str, Any]], str | None, str | None]:
    text = raw.strip()
    suffix = Path(text).suffix.lower()
    p = Path(text).expanduser()
    if suffix == ".docx":
        try:
            rp = _path(text, field, ".docx")
        except InvalidInputError:
            return [], None, None
        docs = _parse_docx(rp, "tender_docx")["blocks"]
        return docs, str(rp), _sha(rp.read_bytes())
    if suffix == ".pdf":
        if p.is_symlink() or not p.is_file():
            return [], None, None
        rp = p.resolve(strict=True)
        data = rp.read_bytes()
        try:
            parsed = _pdf_parse(data, rp.name)
        except InvalidInputError:
            return [], None, None
        docs = [
            {"id": f"T{i}", "chapter": str(b.get("chapter") or "招标依据"), "location": str(b.get("location") or f"第{i}页"), "text": str(b.get("text") or "")}
            for i, b in enumerate(parsed.get("blocks") or [], 1)
            if _substantive(b.get("text")) and not str(b.get("text") or "").startswith("（第")
        ]
        return docs, str(rp), _sha(data)
    if suffix in {".txt", ".md"}:
        if p.is_symlink() or not p.is_file():
            return [], None, None
        rp = p.resolve(strict=True)
        try:
            body = rp.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return [], None, None
        if not _substantive(body):
            return [], None, None
        return [{"id": "T1", "chapter": "招标依据", "location": "tender_basis", "text": body.strip()}], str(rp), _sha(rp.read_bytes())
    return [], None, None

def _inline_bid(spec: dict[str, Any]) -> dict[str, Any] | None:
    raw = spec.get("bid_blocks") if isinstance(spec.get("bid_blocks"), list) else None
    if raw is not None:
        blocks = [{"chapter": str(x.get("chapter") or "未分章"), "headings": str(x.get("chapter") or ""), "location": str(x.get("location") or f"段落{i + 1}"), "text": str(x.get("text") or ""), "comment_ids": [], "rev_count": 0, "hrefs": []} for i, x in enumerate(raw) if isinstance(x, dict) and str(x.get("text") or "").strip()]
        chapters = list(dict.fromkeys(b["chapter"] for b in blocks))
        return {"path": "<inline>", "blocks": blocks, "tables": [], "all_chapters": chapters, "image_count": int(spec.get("image_count") or 0), "comment_count": 0, "comment_refs": 0, "unreferenced_comment_ids": [], "revision_count": 0, "external_links": [], "submission_forensics": {}}
    if isinstance(spec.get("bid_text"), str) and spec["bid_text"].strip():
        lines = [x.strip() for x in spec["bid_text"].splitlines() if x.strip()]
        blocks = [{"chapter": "未分章", "headings": "", "location": f"段落{i + 1}", "text": x, "comment_ids": [], "rev_count": 0, "hrefs": []} for i, x in enumerate(lines)]
        return {"path": "<inline>", "blocks": blocks, "tables": [], "all_chapters": [], "image_count": int(spec.get("image_count") or 0), "comment_count": 0, "comment_refs": 0, "unreferenced_comment_ids": [], "revision_count": 0, "external_links": [], "submission_forensics": {}}
    return None


def _spec(fn: str, data: bytes) -> dict[str, Any]:
    if Path(fn).suffix.lower() != ".json":
        return {}
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _input_error("任务规格 --file 不是合法 UTF-8 JSON", field="file") from exc
    _need(not isinstance(obj, dict), "任务规格 JSON 根节点须为对象", field="file")
    return obj


def _strings(value: Any) -> list[str]:
    out: list[str] = []
    def walk(v: Any) -> None:
        if isinstance(v, str):
            s = v.strip()
            if s:
                out.append(s)
        elif isinstance(v, dict):
            known = [k for k in ("bid", "tender", "quote", "evidence", "text", "source_quote", "bid_quote", "tender_quote") if k in v]
            for k in (known or list(v)):
                walk(v[k])
        elif isinstance(v, (list, tuple)):
            for item in v:
                walk(item)
    walk(value)
    return list(dict.fromkeys(out))


def _ref_parts(ref: Any) -> tuple[str, str, str]:
    if isinstance(ref, dict):
        ch = str(ref.get("chapter") or "").strip()
        loc = str(ref.get("location") or ref.get("target_id") or ref.get("block_id") or ref.get("paragraph") or ref.get("ref") or ref.get("label") or "").strip()
        q = str(ref.get("quote") or ref.get("evidence") or ref.get("text") or "").strip()
        return ch, loc, q
    text = str(ref or "").strip()
    return "", text, ""


def _ref_text(ref: Any) -> str:
    ch, loc, _q = _ref_parts(ref)
    if ch and loc:
        return f"{ch} {loc}"
    return loc or ch


def _finding_quotes(raw: dict[str, Any]) -> list[str]:
    """Bid quotes only: never merge tender_ref/tender_quote text into bid evidence quotes."""
    vals: list[str] = []
    for key in ("quotes", "quote", "evidence", "source_quote", "bid_quote"):
        if key in raw:
            vals.extend(_strings(raw[key]))
    ref = raw.get("bid_ref")
    if isinstance(ref, dict) and ref.get("quote"):
        vals.extend(_strings(ref.get("quote")))
    return list(dict.fromkeys(vals))


def _tender_finding_quotes(raw: dict[str, Any]) -> list[str]:
    """Quotes that originate from the tender basis (tender_ref.quote / tender_quote)."""
    vals: list[str] = []
    if "tender_quote" in raw:
        vals.extend(_strings(raw.get("tender_quote")))
    tref = raw.get("tender_ref") if raw.get("tender_ref") is not None else raw.get("tender_location")
    if isinstance(tref, dict):
        q = tref.get("quote") or tref.get("evidence")
        if q:
            vals.extend(_strings(q))
    return list(dict.fromkeys(vals))


def _norm_prev_item(item: dict[str, Any]) -> dict[str, Any]:
    d = dict(item)
    q = str(d.get("quote") or d.get("evidence") or d.get("source_quote") or "").strip() or (_finding_quotes(d)[0] if _finding_quotes(d) else "")
    if q:
        d.setdefault("quote", q)
        d.setdefault("evidence", q)
    ch, loc, rq = _ref_parts(d.get("bid_ref"))
    ch = ch or str(d.get("chapter") or "").strip()
    loc = loc or str(d.get("location") or "").strip()
    if ch:
        d.setdefault("chapter", ch)
    if loc:
        d.setdefault("location", loc)
        d.setdefault("source", str(d.get("source") or loc))
    if not d.get("finding_id") and not d.get("id"):
        d["finding_id"] = "F-" + digest([str(d.get("rule") or ""), ch, loc, q])[:12].upper()
    d.setdefault("id", d.get("finding_id"))
    d.setdefault("finding_id", d.get("id"))
    if rq and not d.get("quote"):
        d["quote"] = rq
    return d


def _load_prev(raw: Any, field: str = "prev_findings") -> tuple[list[dict[str, Any]], str | None, str | None]:
    if raw is None:
        return [], None, None
    path = None
    sha = None
    if isinstance(raw, (str, Path)):
        p = _path(raw, field, ".json", limit=20 * 1024 * 1024)
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise _input_error(f"{field} 不是合法 UTF-8 JSON", field=field) from exc
        path, sha = str(p), _sha(p.read_bytes())
    else:
        obj = raw
    from core.services.workbench.review_graph.reconcile import _prev_list
    items = [_norm_prev_item(x) for x in _prev_list(obj)]
    return items, path, sha


def _scope_spec(spec: dict[str, Any]) -> tuple[list[str], list[str], bool, int, str]:
    scope = spec.get("scope") if isinstance(spec.get("scope"), dict) else {}
    def pick(*keys: Any) -> Any:
        for k in keys:
            if k in spec and spec[k] is not None:
                return spec[k]
            if k in scope and scope[k] is not None:
                return scope[k]
        return None
    def sl(raw: Any) -> list[str]:
        if raw is None:
            return []
        return _split_list([raw] if isinstance(raw, str) else list(raw))
    includes = sl(pick("include_chapters", "included_chapters", "chapters"))
    vendors = sl(pick("exclude_vendors", "excluded_vendors"))
    only_disq = bool(pick("only_disqualifiers", "only_disqualifier") or False)
    mr = pick("max_rounds")
    max_rounds = 2 if mr is None else int(mr)
    _need(max_rounds not in {1, 2}, "max_rounds 仅允许 1 或 2", field="max_rounds")
    declared = pick("declared_scope") or pick("scope_label") or ""
    return includes, vendors, only_disq, max_rounds, str(declared)


def _tender_basis(spec: dict[str, Any], conn: Any, scope: Any, _warnings: list[dict[str, Any]] | None = None) -> tuple[bool, list[dict[str, Any]], list[dict[str, Any]], str | None, str | None]:
    flag = spec.get("has_tender_basis", spec.get("tender_basis_available"))
    if flag is False:
        return False, [], [], None, None
    reqs: list[dict[str, Any]] = []
    docs: list[dict[str, Any]] = []
    tpath, tsha = None, None
    seen_paths: set[str] = set()
    resolved_keys: set[str] = set()
    warn_sink = _warnings if _warnings is not None else []

    def add_path_docs(value: str) -> bool:
        nonlocal tpath, tsha
        key = value.strip()
        if not key:
            return False
        if key in seen_paths:
            return key in resolved_keys
        seen_paths.add(key)
        parsed_docs, path, sha = _tender_path_docs(key, "tender_basis")
        docs.extend(parsed_docs)
        if path:
            tpath, tsha = path, sha
            resolved_keys.add(key)
            return True
        return False

    def add_path_checked(value: str) -> bool:
        ok_path = add_path_docs(value)
        if not ok_path:
            shown = value.strip()[:60]
            warn_sink.append({
                "code": "TENDER_BASIS_PATH_UNREADABLE",
                "severity": "warning",
                "target_id": "tender_basis",
                "evidence": value.strip()[:120],
                "auto_fixable": False,
                "user_message": f"指定的招标依据文件不存在或无法读取，请检查路径（{shown}）。系统没有把这串路径文字当作招标正文使用，本次会继续审查标书内部一致性；请确认文件已上传、路径正确且为可读取的 Word/PDF/文本后重新提供。",
            })
        return ok_path

    def add_basis_string(value: str, idx: int, meta: dict[str, Any] | None = None) -> bool:
        if not isinstance(value, str) or not value.strip():
            return False
        if _looks_like_doc_path(value):
            add_path_checked(value)
            return True
        if not _substantive(value):
            return False
        row: dict[str, Any] = {"id": f"T{idx}", "chapter": "招标依据", "location": f"依据{idx}", "text": value.strip()}
        if meta:
            row.update({k: v for k, v in meta.items() if v})
        docs.append(row)
        return True

    def add_req(x: Any, idx: int) -> None:
        if isinstance(x, str):
            if _looks_like_doc_path(x):
                add_path_checked(x)
                return
            reqs.append({"req_id": f"TREQ-{idx:03d}", "title": "", "quote": x, "source_quote": x})
        elif isinstance(x, dict):
            q_raw = str(x.get("quote") or x.get("source_quote") or x.get("title") or "")
            if q_raw.strip() and _looks_like_doc_path(q_raw):
                add_path_checked(q_raw)
                return
            q = q_raw
            reqs.append({**x, "req_id": str(x.get("req_id") or f"TREQ-{idx:03d}"), "title": str(x.get("title") or ""), "quote": q, "source_quote": str(x.get("source_quote") or q), "requirement_level": str(x.get("requirement_level") or x.get("level") or "normal"), "requirement_domain": str(x.get("requirement_domain") or x.get("domain") or "technical"), "clause_label": str(x.get("clause_label") or "")})

    def add_basis_dict(x: dict[str, Any], idx: int) -> None:
        meta = {"chapter": str(x.get("chapter") or ""), "location": str(x.get("location") or "")}
        path_seen = False
        text_seen = False
        # Dictionary `path` field strictly reads from filesystem and is never treated as prose.
        if "path" in x:
            path_field = x.get("path")
            if isinstance(path_field, str) and path_field.strip():
                add_path_checked(path_field)
                path_seen = True
        quote_fields = [k for k in ("quote", "source_quote") if isinstance(x.get(k), str) and x[k].strip()]
        nonpath_quotes: list[str] = []
        for key in quote_fields:
            val = str(x[key])
            if _looks_like_doc_path(val):
                add_path_checked(val)
                path_seen = True
            else:
                nonpath_quotes.append(val)
        for key in ("text", "content"):
            val = x.get(key)
            if isinstance(val, str) and val.strip():
                if _looks_like_doc_path(val):
                    add_path_checked(val)
                    path_seen = True
                elif _substantive(val):
                    add_basis_string(val, idx, meta)
                    text_seen = True
        if nonpath_quotes:
            req_obj = dict(x)
            req_obj.pop("path", None)
            for key in ("quote", "source_quote"):
                if isinstance(req_obj.get(key), str) and _looks_like_doc_path(str(req_obj[key])):
                    req_obj.pop(key, None)
            if not req_obj.get("quote") and not req_obj.get("source_quote"):
                req_obj["quote"] = nonpath_quotes[0]
            add_req(req_obj, len(reqs) + 1)
        elif not quote_fields and not path_seen and not text_seen:
            title = x.get("title")
            if isinstance(title, str) and title.strip():
                if _looks_like_doc_path(title):
                    add_path_checked(title)
                elif _substantive(title):
                    add_req(x, len(reqs) + 1)

    raw_req = spec.get("tender_requirements")
    if isinstance(raw_req, list):
        for i, x in enumerate(raw_req, 1):
            add_req(x, i)
    tb = spec.get("tender_basis")
    if isinstance(tb, str) and tb.strip():
        add_basis_string(tb, 1)
    elif isinstance(tb, list):
        for i, x in enumerate(tb, 1):
            if isinstance(x, str):
                add_basis_string(x, i)
            elif isinstance(x, dict):
                add_basis_dict(x, i)
    elif isinstance(tb, dict):
        if isinstance(tb.get("requirements"), list):
            for i, x in enumerate(tb["requirements"], 1):
                add_req(x, i)
        add_basis_dict(tb, 1)
    for key in ("tender_docx", "tender_file", "tender_path"):
        raw = spec.get(key)
        if isinstance(raw, str) and raw.strip():
            parsed_docs, path, sha = _tender_path_docs(raw, key)
            docs.extend(parsed_docs)
            if path:
                tpath, tsha = path, sha
            break
    explicit_basis = "tender_basis" in spec or "tender_requirements" in spec
    if not reqs and not docs and flag is not False and not explicit_basis:
        rows = conn.execute("SELECT req_id,title,source_quote,requirement_level,requirement_domain,clause_label FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 ORDER BY COALESCE(source_order,999999999),req_id", (scope.project_id, scope.lot_id)).fetchall()
        reqs = [{"req_id": str(r["req_id"]), "title": str(r["title"] or ""), "quote": str(r["source_quote"] or ""), "source_quote": str(r["source_quote"] or ""), "requirement_level": str(r["requirement_level"] or "normal"), "requirement_domain": str(r["requirement_domain"] or "technical"), "clause_label": str(r["clause_label"] or "")} for r in rows]
    reqs, docs = _clean_tender(reqs, docs)
    return bool(reqs or docs), reqs, docs, tpath, tsha

def _visual(raw: Any, image_count: int, declared: dict[str, Any] | None = None) -> dict[str, Any]:
    base = declared if isinstance(declared, dict) else {}
    explicit_unverified = False

    def parse_verified(v: Any) -> bool | None:
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            low = v.strip().casefold()
            if low in {"1", "true", "yes", "y", "verified", "ok", "pass", "complete", "done"}:
                return True
            if low in {"0", "false", "no", "n", "unverified", "unchecked", "pending", "incomplete", "not_checked", "not_verified", "未验", "未核验", "未看图", "未完成"}:
                return False
        return None

    def is_unverified_status(v: Any) -> bool:
        s = str(v or "").strip().casefold()
        if not s or s in {"no_images", "none", "not_applicable", "n/a", "na"}:
            return False
        return any(tok in s for tok in ("unverified", "unchecked", "pending", "incomplete", "partial", "not_checked", "not_verified", "missing", "未验", "未核", "未看", "未完成", "待核验"))

    def positive_unchecked(v: Any) -> bool:
        if isinstance(v, bool):
            return v
        if isinstance(v, (list, tuple, set, dict)):
            return len(v) > 0
        try:
            return float(v) > 0
        except (TypeError, ValueError):
            return str(v or "").strip().casefold() in {"true", "yes", "y", "unverified", "unchecked"}

    unchecked_keys = ("unchecked_images", "images_unchecked", "unviewed_images", "unverified_images", "pending_images", "missing_images", "unchecked_count", "unverified_count", "unchecked", "unviewed")
    if isinstance(raw, dict):
        total = raw.get("images_total", raw.get("total", base.get("images_total", image_count)))
        checked = raw.get("images_checked", raw.get("checked", base.get("images_checked", 0)))
        if "visual_verified" in raw:
            verified = raw.get("visual_verified")
        elif "verified" in raw:
            verified = raw.get("verified")
        elif "visual_verified" in base:
            verified = base.get("visual_verified")
        else:
            verified = base.get("verified")
        if isinstance(checked, bool):
            checked = 0
            if verified is None:
                verified = False
        if isinstance(total, bool):
            total = 0
        parsed_verified = parse_verified(verified)
        if parsed_verified is not None:
            verified = parsed_verified
            if parsed_verified is False:
                explicit_unverified = True
        if is_unverified_status(raw.get("status", raw.get("visual_status", raw.get("image_status", base.get("status"))))):
            explicit_unverified = True
        if any(positive_unchecked(raw.get(key, base.get(key))) for key in unchecked_keys):
            explicit_unverified = True
    elif isinstance(raw, list):
        total, checked, verified = image_count, len(raw), len(raw) >= image_count
    elif isinstance(raw, bool):
        total, checked, verified = image_count, 0, raw
        if not raw:
            explicit_unverified = True
    elif raw is None:
        total, checked = base.get("images_total", image_count), base.get("images_checked", 0)
        if "visual_verified" in base:
            verified = base.get("visual_verified")
        elif "verified" in base:
            verified = base.get("verified")
        else:
            verified = image_count == 0
        if isinstance(checked, bool):
            checked = 0
            if verified is None:
                verified = False
        if "visual_verified" in base or "verified" in base:
            parsed_verified = parse_verified(verified)
            if parsed_verified is not None:
                verified = parsed_verified
                if parsed_verified is False:
                    explicit_unverified = True
        if is_unverified_status(base.get("status", base.get("visual_status", base.get("image_status")))):
            explicit_unverified = True
        if any(positive_unchecked(base.get(key)) for key in unchecked_keys):
            explicit_unverified = True
    else:
        raise _input_error("visual_coverage 格式非法", field="visual_coverage")
    try:
        total_i, checked_i = max(0, int(total)), max(0, int(checked))
    except (TypeError, ValueError) as exc:
        raise _input_error("visual_coverage 计数必须为整数", field="visual_coverage") from exc
    effective_total = max(image_count, total_i)
    total_ok = total_i >= image_count
    counts_ok = effective_total == 0 or (total_ok and checked_i >= effective_total)
    verified_b = bool(verified) if verified is not None else counts_ok
    if effective_total == 0:
        ok = not explicit_unverified
        status = "no_images" if ok else "unverified"
        visual_verified = ok
    else:
        ok = bool(verified_b and counts_ok and not explicit_unverified)
        status = "verified" if ok else "unverified"
        visual_verified = ok
    return {"images_total": effective_total, "effective_images_total": effective_total, "images_checked": checked_i, "visual_verified": visual_verified, "declared_images_total": total_i, "actual_image_count": image_count, "visual_ok": ok, "status": status, "explicit_unverified": explicit_unverified}


def _independence(result: dict[str, Any], writer: str | None) -> dict[str, Any]:
    origin = result.get("origin") if isinstance(result.get("origin"), dict) else {}
    ind = result.get("independence") if isinstance(result.get("independence"), dict) else {}
    rev = result.get("reviewer") if isinstance(result.get("reviewer"), dict) else {}
    reviewer_raw = result.get("reviewer_session") or result.get("reviewer_session_ref") or result.get("session_ref") or rev.get("session_id") or rev.get("session_ref") or ind.get("reviewer_session") or origin.get("session_ref") or ""
    reviewer = _session_id(reviewer_raw)
    result_writer_raw = result.get("writer_session") or result.get("writer_session_ref") or ind.get("writer_session") or origin.get("writer_session_ref") or origin.get("writer_session") or ""
    result_writer = _session_id(result_writer_raw)
    snapshot_writer = _session_id(writer)
    writer_out = snapshot_writer or result_writer
    writer_evidence_ok = bool(snapshot_writer) and not (str(result_writer_raw or "").strip() and not result_writer) and (not result_writer or result_writer.casefold() == snapshot_writer.casefold())
    mode = str(result.get("review_mode") or result.get("mode") or ind.get("mode") or origin.get("mode") or origin.get("executor") or "").strip().lower()
    claimed: bool | None = None
    for key in ("independent_review", "independent"):
        if isinstance(result.get(key), bool):
            claimed = result[key]
    if claimed is None and isinstance(ind.get("verified"), bool):
        claimed = ind["verified"]
    if claimed is None and isinstance(ind.get("independent"), bool):
        claimed = ind["independent"]
    if claimed is None and isinstance(rev.get("independent"), bool):
        claimed = rev["independent"]
    if claimed is None and isinstance(result.get("subagent"), bool):
        claimed = result["subagent"]
    if claimed is None and mode in _INDEP:
        claimed = True
    if claimed is None and mode in _SELF:
        claimed = False
    self_decl = bool(result.get("self_review") is True or mode in _SELF or claimed is False)
    pending_explicit = result.get("pending_independent_review") is True
    mode_ok = mode in _INDEP
    distinct = bool(writer_out and reviewer and writer_out.casefold() != reviewer.casefold())
    verified = bool(claimed is True and mode_ok and reviewer and writer_evidence_ok and distinct and not self_decl and not pending_explicit)
    if verified:
        status, note = "independent_review", "已记录独立子代理或干净会话标识，且与撰写会话不同"
    elif self_decl or (writer_out and reviewer and writer_out.casefold() == reviewer.casefold()):
        status, note = "self_review", "检测到自审或同一会话，不得冒充独立盲审，已降级为待独立复核"
    elif not reviewer:
        status, note = "pending_independent_review", "未提供有效独立审查者会话标识（空值或占位符无效），无法验证独立性，已标待独立复核"
    elif not snapshot_writer:
        status, note = "pending_independent_review", "缺少有效撰写者/源会话记录（空值或占位符无效），无法验证独立性，已标待独立复核"
    elif not writer_evidence_ok:
        status, note = "pending_independent_review", "提交的撰写者会话与任务快照不一致或无效，无法验证独立性，已标待独立复核"
    elif not mode_ok:
        status, note = "pending_independent_review", "缺少有效独立子代理或干净会话模式证明，已标待独立复核"
    else:
        status, note = "pending_independent_review", "独立性证据不足或无法与撰写会话比对，已标待独立复核"
    return {"independent_review": verified, "independence_verified": verified, "pending_independent_review": not verified, "review_mode": status, "reviewer_session": reviewer or None, "writer_session": writer_out or None, "sessions_distinct": distinct, "self_review_only": status == "self_review", "independence_note": note}


def _row_compact_match(a: str, b: str) -> bool:
    ca, cb = _compact(a), _compact(b)
    return bool(ca and cb and (ca == cb or ca in cb or cb in ca))


def _parse_bid_ref(raw: Any, row_ids: set[str]) -> tuple[str, str, str]:
    if isinstance(raw, dict):
        rid = str(raw.get("target_id") or raw.get("id") or "").strip()
        block_id = str(raw.get("block_id") or "").strip()
        if rid not in row_ids:
            rid = block_id if block_id in row_ids else ""
        loc = str(raw.get("location") or raw.get("paragraph") or raw.get("ref") or raw.get("label") or "").strip()
        if not loc and block_id and block_id not in row_ids:
            loc = block_id
        ch = str(raw.get("chapter") or "").strip()
        return rid, ch, loc
    text = str(raw or "").strip()
    if not text:
        return "", "", ""
    parts = re.split(r"\s*(?:/|｜|\|)\s*", text, maxsplit=1)
    if len(parts) == 2 and parts[0] in row_ids:
        return parts[0], "", parts[1].strip()
    first = text.split()[0] if text.split() else ""
    if first in row_ids:
        return first, "", text[len(first):].strip(" /｜|")
    if text in row_ids:
        return text, "", ""
    loc_match = re.search(r"(段落\d+|表格行\d+|第\d+页|块\d+)", text)
    if loc_match:
        ch_part = text[:loc_match.start()].strip(" /｜|,，;；-")
        return "", ch_part, loc_match.group(1)
    if re.match(r"^第[一二三四五六七八九十百\d]+[章节]", text):
        return "", text, ""
    return "", "", text


def _chapter_matches(chapter: str, hint: str) -> bool:
    """Boundary-safe chapter match: numeric prefix 3.2 matches 3.2 HIS, never 3.20 PACS."""
    c_ch, c_hint = _compact(chapter), _compact(hint)
    if not c_ch or not c_hint:
        return False
    if c_ch == c_hint:
        return True
    m_ch = re.match(r"^(\d+(?:\.\d+)*)", c_ch)
    m_hint = re.match(r"^(\d+(?:\.\d+)*)", c_hint)
    if m_ch or m_hint:
        if not (m_ch and m_hint):
            return False
        na, nb = m_ch.group(1), m_hint.group(1)
        return na == nb or na.startswith(nb + ".") or nb.startswith(na + ".")
    return c_hint in c_ch or c_ch in c_hint


def _loc_match(hint: str, target_loc: str) -> bool:
    """Exact or non-alphanumeric boundary match: 段落1 matches 段落1, never 段落10."""
    ca, cb = _compact(hint), _compact(target_loc)
    if not ca or not cb:
        return False
    if ca == cb:
        return True
    if cb.startswith(ca):
        nxt = cb[len(ca):len(ca) + 1]
        return bool(nxt) and not nxt.isalnum() and not ("\u4e00" <= nxt <= "\u9fff")
    return False


def _loc_matches_target(target: dict[str, Any], loc_hint: str) -> bool:
    hint = str(loc_hint or "").strip()
    if not hint:
        return True
    if hint == str(target.get("id") or ""):
        return True
    if _loc_match(hint, str(target.get("location") or "")):
        return True
    mp = re.fullmatch(r"第\s*(\d+)\s*页", hint)
    if mp and target.get("page") is not None:
        try:
            return int(target.get("page")) == int(mp.group(1))
        except (TypeError, ValueError):
            return False
    return False


def _resolve_bid_target(raw: dict[str, Any], rows: list[dict[str, Any]], idx: int) -> dict[str, Any]:
    row_ids = {r["id"] for r in rows}
    bid_ref_raw = raw.get("bid_ref")
    rid, ref_ch, ref_loc = _parse_bid_ref(bid_ref_raw, row_ids)
    raw_ch = str(raw.get("chapter") or "").strip()
    raw_loc = str(raw.get("location") or "").strip()

    explicit_ids: list[str] = []
    id_sources = [bid_ref_raw, raw] if isinstance(bid_ref_raw, dict) else [raw]
    for src in id_sources:
        for k in ("target_id", "block_id"):
            v = str(src.get(k) or "").strip()
            if v and v not in explicit_ids:
                explicit_ids.append(v)
    if isinstance(bid_ref_raw, str):
        for tok in re.split(r"[\s/｜|,，;；]+", bid_ref_raw.strip()):
            if tok and (tok in row_ids or re.fullmatch(r"B\d{3,}", tok)) and tok not in explicit_ids:
                explicit_ids.append(tok)

    unknown_ids = [
        t for t in explicit_ids
        if t not in row_ids and (re.fullmatch(r"B\d{3,}", t) or raw.get("target_id") == t or raw.get("block_id") == t or isinstance(bid_ref_raw, dict) and (bid_ref_raw.get("target_id") == t or bid_ref_raw.get("block_id") == t))
    ]
    if unknown_ids:
        raise _input_error(f"findings[{idx}] 指定的块编号不存在：{', '.join(unknown_ids[:5])}", code="REVIEW_QUOTE_UNVERIFIED", field="findings", details={"reason": "target_id_unknown", "unknown_ids": unknown_ids[:5]})

    target = next((r for r in rows if rid and r["id"] == rid), None)
    known_explicit = [t for t in explicit_ids if t in row_ids]
    if target is None and known_explicit:
        id_cands = [r for r in rows if r["id"] in known_explicit]
        if len({r["id"] for r in id_cands}) == 1:
            target = id_cands[0]
    location_hint = raw_loc or ref_loc
    chapter_hint = raw_ch or ref_ch
    if target is None and location_hint:
        cands = [r for r in rows if _loc_matches_target(r, location_hint)]
        if chapter_hint:
            ch_cands = [r for r in cands if _chapter_matches(r["chapter"], chapter_hint)]
            if ch_cands:
                cands = ch_cands
        if len(cands) == 1:
            target = cands[0]
        elif len(cands) > 1:
            raise _input_error(f"findings[{idx}] bid_ref 指向多个声明块，须用具体 target id 精确定位", code="REVIEW_QUOTE_UNVERIFIED", field="findings", details={"reason": "bid_ref_ambiguous", "bid_ref": location_hint})
    if target is None and chapter_hint and not location_hint:
        cands = [r for r in rows if _chapter_matches(r["chapter"], chapter_hint)]
        if len(cands) == 1:
            target = cands[0]
        elif len(cands) > 1:
            raise _input_error(f"findings[{idx}] bid_ref 仅给章节无法绑定具体声明块/单元格/页", code="REVIEW_QUOTE_UNVERIFIED", field="findings", details={"reason": "bid_ref_needs_block", "chapter": chapter_hint})
    if target is None:
        raise _input_error(f"findings[{idx}] bid_ref 无法绑定到本包具体声明块/单元格/页", code="REVIEW_QUOTE_UNVERIFIED", field="findings", details={"reason": "bid_ref_unresolved", "bid_ref": str(bid_ref_raw or "")[:120]})
    conflict_ids = [e for e in known_explicit if e != target["id"]]
    if conflict_ids:
        raise _input_error(f"findings[{idx}] bid_ref 给出的块编号与所解析声明块不一致", code="REVIEW_QUOTE_UNVERIFIED", field="findings", details={"reason": "target_id_conflict", "target_id": target["id"], "explicit_ids": known_explicit[:5]})
    for ch_hint in (raw_ch, ref_ch):
        if ch_hint and not _chapter_matches(target["chapter"], ch_hint):
            raise _input_error(f"findings[{idx}] bid_ref 章节与所引声明块不一致（禁止跨章错引）", code="REVIEW_QUOTE_UNVERIFIED", field="findings", details={"reason": "bid_ref_chapter_mismatch", "expected_chapter": target["chapter"], "cited_chapter": ch_hint})
    for loc_hint in (raw_loc, ref_loc):
        if loc_hint and not _loc_matches_target(target, loc_hint):
            raise _input_error(f"findings[{idx}] 显式段落/位置与所引声明块不一致", code="REVIEW_QUOTE_UNVERIFIED", field="findings", details={"reason": "bid_ref_location_mismatch", "expected_location": target["location"], "cited_location": loc_hint, "target_id": target["id"]})
    return target


def _normalize_finding(raw: Any, rows: list[dict[str, Any]], tender_text: str, has_tender: bool, idx: int) -> dict[str, Any]:
    _need(not isinstance(raw, dict), f"findings[{idx}] 须为对象", field="findings")
    rule = str(raw.get("rule") or raw.get("code") or "").strip()
    _need(not rule, f"findings[{idx}] 缺少 rule", field="findings")
    sev_raw = str(raw.get("severity") or raw.get("level") or "").strip()
    severity = _SEV.get(sev_raw.casefold()) or _SEV.get(sev_raw)
    _need(severity is None, f"findings[{idx}] severity 非法: {sev_raw}", field="findings")
    bid_ref_raw = raw.get("bid_ref") if raw.get("bid_ref") is not None else (raw.get("location") if raw.get("location") is not None else raw.get("bid_location"))
    if bid_ref_raw is None and (raw.get("target_id") or raw.get("block_id")):
        bid_ref_raw = {"target_id": raw.get("target_id") or raw.get("block_id")}
    _need(bid_ref_raw is None or (isinstance(bid_ref_raw, str) and not bid_ref_raw.strip()) or (isinstance(bid_ref_raw, dict) and not _ref_text(bid_ref_raw)), f"findings[{idx}] 缺少 bid_ref 原文定位", field="findings")
    quotes = _finding_quotes(raw)
    tender_quotes = _tender_finding_quotes(raw)
    _need(not quotes, f"findings[{idx}] 缺少 quotes 原文引文", code="REVIEW_QUOTE_REQUIRED", field="findings")
    target = _resolve_bid_target({**raw, "bid_ref": bid_ref_raw}, rows, idx)
    norm_target = _compact(target["text"])
    norm_bid_all = _compact("\n".join(r["text"] for r in rows))
    norm_tender = _compact(tender_text)
    if tender_quotes and norm_tender:
        bad_tq = [tq[:60] for tq in tender_quotes if len(_compact(tq)) < 2 or _compact(tq) not in norm_tender]
        _need(bool(bad_tq), f"findings[{idx}] 招标依据引文未在所给招标原文中找到", code="REVIEW_QUOTE_UNVERIFIED", field="findings", details={"reason": "tender_quote_not_found", "missing_tender_quotes": bad_tq[:5]})
    matched_bid = False
    missing: list[str] = []
    mismatched: list[str] = []
    for q in quotes:
        nq = _compact(q)
        if len(nq) < 2:
            missing.append(q[:30])
            continue
        if nq in norm_target:
            matched_bid = True
        elif nq in norm_bid_all:
            mismatched.append(q[:60])
        elif not (norm_tender and nq in norm_tender):
            missing.append(q[:60])
    _need(bool(mismatched), f"findings[{idx}] 引文不在所引声明块/单元格/页中（跨章/跨块错引已拦截）", code="REVIEW_QUOTE_UNVERIFIED", field="findings", details={"reason": "quote_not_in_bid_ref", "mismatched_quotes": mismatched[:5], "target_id": target["id"]})
    _need(bool(missing), f"findings[{idx}] 引文无法在待审终稿或招标依据中定位（禁止伪造定位）", code="REVIEW_QUOTE_UNVERIFIED", field="findings", details={"missing_quotes": missing[:5]})
    _need(not matched_bid, f"findings[{idx}] 未提供待审终稿所引声明块中的原文引文定位", code="REVIEW_BID_QUOTE_REQUIRED", field="findings")
    chapter = str(target["chapter"] or "全文").strip() or "全文"
    location = str(target["location"] or f"发现{idx + 1}").strip()
    bid_ref = _ref_text(bid_ref_raw) or f"{target['id']} / {location}"
    issue = str(raw.get("issue") or raw.get("title") or raw.get("description") or "").strip()
    _need(not issue, f"findings[{idx}] 缺少 issue 问题说明", field="findings")
    fix = str(raw.get("fix") or raw.get("fix_instruction") or raw.get("suggestion") or raw.get("remediation") or "").strip() or "请人工核对原文并修订后复核"
    tender_ref_raw = raw.get("tender_ref") if raw.get("tender_ref") is not None else raw.get("tender_location")
    tender_ref = _ref_text(tender_ref_raw) if isinstance(tender_ref_raw, dict) else str(tender_ref_raw or "").strip()
    conf_raw = raw.get("confidence")
    if conf_raw is None:
        conf = 0.5
    else:
        try:
            conf = float(conf_raw)
        except (TypeError, ValueError) as exc:
            raise _input_error(f"findings[{idx}] confidence 必须为数字", field="findings") from exc
        if 1.0 < conf <= 100.0:
            conf = conf / 100.0
    _need(conf < 0.0 or conf > 1.0, f"findings[{idx}] confidence 须在 0..1", field="findings")
    fid = str(raw.get("finding_id") or raw.get("id") or "").strip() or ("F-" + digest([rule, chapter, location, quotes[0]])[:12].upper())
    quote = next((q for q in quotes if _compact(q) in norm_target), quotes[0])
    is_disq = bool(raw.get("is_disqualifier")) or severity == "critical" or "DISQUAL" in rule.upper() or "否决" in issue or "废标" in issue
    return {"finding_id": fid, "id": fid, "rule": rule, "severity": severity, "tender_ref": tender_ref, "tender_quote": tender_quotes[0] if tender_quotes else "", "bid_ref": bid_ref, "target_id": target["id"], "quotes": quotes, "issue": issue, "fix": fix, "confidence": round(conf, 4), "chapter": chapter, "location": location, "source": location, "quote": quote, "evidence": quote, "is_disqualifier": is_disq, "evidence_fact_unchanged": True}

def _prep(kind: str, fn: str, data: bytes, parts_count: Any, units_per_part: Any, conn: Any, scope: Any, extra_kw: dict[str, Any]):
    spec = _spec(fn, data)
    bid_path = bid_sha = None
    bid_data: bytes | None = None
    source_label = fn
    parsed = None
    if spec:
        raw_bid = next((spec[k] for k in _BID_KEYS if isinstance(spec.get(k), str) and spec[k].strip()), None)
        if raw_bid:
            p = _path(raw_bid, "bid_docx", (".docx", ".pdf"))
            raw_bytes = p.read_bytes()
            bid_path, bid_sha, source_label, bid_data = str(p), _sha(raw_bytes), p.name, raw_bytes
            parsed = _pdf_parse(raw_bytes, p.name) if p.suffix.lower() == ".pdf" else _parse_docx(p, "bid_docx")
        else:
            parsed = _inline_bid(spec)
            _need(parsed is None, f"{kind} 规格需指定待审终稿 bid_docx 路径（或 bid_text/bid_blocks）", field="bid_docx")
            bid_sha = _sha(json_dump({"blocks": parsed["blocks"], "image_count": parsed["image_count"]}).encode("utf-8"))
    else:
        _need(not data, f"{kind} 需要 --file spec.json 或待审终稿 .docx", field="file")
        bid_sha, bid_data = _sha(data), data
        source_label = Path(fn).name or "<inline>"
        parsed = _pdf_parse(data, source_label) if (Path(fn).suffix.lower() == ".pdf" or data.startswith(b"%PDF-")) else _docx_bytes(data)
    raw_prev = next((spec[k] for k in _PREV_KEYS if spec.get(k) is not None), None)
    if kind == "review.recheck":
        _need(raw_prev is None, "review.recheck 需要上轮缺陷清单 prev_findings", field="prev_findings")
    prev_items, prev_path, prev_sha = _load_prev(raw_prev) if raw_prev is not None else ([], None, None)
    if kind == "review.recheck":
        _need(not prev_items, "上轮缺陷清单为空，无法复审", field="prev_findings")
    includes, vendors, only_disq, max_rounds, declared = _scope_spec(spec)
    basis_warnings: list[dict[str, Any]] = []
    has_tender, reqs, docs, tender_path, tender_sha = _tender_basis(spec, conn, scope, _warnings=basis_warnings)
    kept, _skipped = _scope_blocks(parsed, includes, vendors)
    _need(not kept, "声明范围内没有可审正文块", code="EMPTY_REVIEW_SCOPE", field="scope")
    max_chars_budget = max(1, int(spec.get("max_chars_per_part") or _REVIEW_MAX_CHARS))
    budget_warnings: list[dict[str, Any]] = []
    for bi, blk in enumerate(kept, 1):
        n_chars = len(str(blk.get("text") or ""))
        if n_chars > max_chars_budget:
            loc_lbl = str(blk.get("location") or f"第{bi}块")
            budget_warnings.append({
                "code": "REVIEW_BLOCK_OVER_BUDGET",
                "severity": "warning",
                "target_id": f"block-{bi}",
                "evidence": f"{loc_lbl}: {n_chars} chars > {max_chars_budget}",
                "auto_fixable": False,
                "user_message": f"标书中的「{loc_lbl}」这一段有 {n_chars} 字，超过单片建议的 {max_chars_budget} 字预算；为保留原文完整，系统没有截断或硬拆这一段，已原样保留并继续分片生成审查任务，不会中断本次审查。建议审查后重点人工核对该长段，或后续把原文拆成小节再复审。",
            })
    soft_warnings = [*basis_warnings, *budget_warnings]
    image_count_total = int(parsed.get("image_count") or 0)
    visual_decl = dict(spec.get("visual_coverage") or {}) if isinstance(spec.get("visual_coverage"), dict) else {}
    for key in ("visual_verified", "images_checked", "images_total", "visual_status", "image_status", "unchecked_images", "images_unchecked", "unviewed_images", "unverified_images", "pending_images", "missing_images"):
        if key in spec and key not in visual_decl:
            visual_decl[key] = spec[key]
    run_id = extra_kw.get("run_id")
    assets, asset_status, asset_note, visual_dir = _export_visual_assets(
        parsed, bid_data, run_id=str(run_id) if run_id else None,
        dry_run=bool(extra_kw.get("dry_run")), conn=conn, scope=scope, label=source_label,
    )
    parts_blocks = _split_review_blocks(kept, parts_count=parts_count, units_per_part=units_per_part, spec=spec) if kind == "review.blind" else [kept]
    assets_by_part = _assign_visual_assets(assets, parts_blocks)
    full_included_ch = list(dict.fromkeys(str(b["chapter"]) for b in kept))
    all_ch = list(parsed.get("all_chapters") or [])
    excluded_ch = [ch for ch in all_ch if ch not in full_included_ch] if (includes or vendors) else []
    forensic_raw = parsed.get("submission_forensics") if isinstance(parsed.get("submission_forensics"), dict) else {}
    forensic = {
        "comment_count": int(parsed.get("comment_count") or 0),
        "comment_refs": int(parsed.get("comment_refs") or 0),
        "unreferenced_comment_ids": list(parsed.get("unreferenced_comment_ids") or []),
        "revision_count": int(parsed.get("revision_count") or 0),
        "external_links": list(parsed.get("external_links") or []),
        "image_count": image_count_total,
        "forensic_verdict": str(forensic_raw.get("verdict") or "unverified"),
        "signals": list(forensic_raw.get("signals") or [])[:100],
    }
    writer = str(spec.get("writer_session") or spec.get("writer_session_ref") or spec.get("writer_session_id") or spec.get("writing_session") or spec.get("source_session") or spec.get("source_session_ref") or "").strip() or None
    entries: list[dict[str, Any]] = []
    offset = 0
    for pi, part_blocks in enumerate(parts_blocks, 1):
        sources, targets = [], []
        for j, b in enumerate(part_blocks):
            bid = f"B{offset + j + 1:04d}"
            chapter = str(b.get("chapter") or "未分章")
            location = str(b.get("location") or f"段落{j + 1}")
            row = {
                "id": bid, "chapter": chapter, "location": location, "text": str(b.get("text") or ""),
                "headings": str(b.get("headings") or ""),
                "comment_ids": list(b.get("comment_ids") or []),
                "comment_count": int(b.get("comment_count") or 0),
                "rev_count": int(b.get("rev_count") or 0),
                "hrefs": list(b.get("hrefs") or []),
            }
            if b.get("page") is not None:
                row["page"] = b.get("page")
            sources.append(row)
            tgt: dict[str, Any] = {"id": bid, "kind": "block", "chapter": chapter, "location": location}
            if b.get("page") is not None:
                tgt["page"] = b.get("page")
            targets.append(tgt)
        offset += len(part_blocks)
        part_assets = assets_by_part[pi - 1]
        if len(parts_blocks) == 1:
            part_image_count = max(len(part_assets), image_count_total)
        else:
            part_image_count = len(part_assets) + (max(0, image_count_total - len(assets)) if pi == 1 else 0)
        part_visual = _visual(visual_decl or None, part_image_count, {})
        part_visual["assets_status"] = asset_status
        part_visual["assets_count"] = len(part_assets)
        part_ch = list(dict.fromkeys(str(b.get("chapter") or "未分章") for b in part_blocks))
        unrev: list[str] = []
        if vendors:
            unrev.extend(vendors)
        unrev.extend(excluded_ch)
        if only_disq:
            unrev.append("仅查废标红线项（未查评分/一致性等范围）")
        if not has_tender:
            unrev.append("缺少招标依据（无招标依据）：仅审稿件内部一致性，不得宣称符合招标要求")
        if not part_visual["visual_ok"]:
            unrev.append(f"内嵌图片未完成视觉核验（未看图，已核 {part_visual['images_checked']}/{part_visual['images_total']}）")
            if asset_note:
                unrev.append(asset_note)
        unrev = list(dict.fromkeys(unrev))
        part_meta = {"part_index": pi, "part_total": len(parts_blocks), "chapters": part_ch, "target_ids": [t["id"] for t in targets]}
        scope_boundary: dict[str, Any] = {
            "included_chapters": full_included_ch, "requested_chapters": includes, "excluded_chapters": excluded_ch,
            "excluded_vendors": vendors, "only_disqualifiers": only_disq, "declared_scope": declared,
            "max_rounds": max_rounds, "has_tender_basis": has_tender, "tender_basis_available": has_tender,
            "unreviewed_scope": unrev, "whole_book_pass_allowed": False, "compliance_claim_allowed": False,
            "statement": "本次为声明范围内的只读独立盲审；部分审查、未看图、缺依据或未独立复核时不得宣称整本合格或符合招标要求。",
        }
        if len(parts_blocks) > 1:
            scope_boundary["review_part"] = part_meta
        bid_meta = {
            "source_label": source_label, "sha256": bid_sha, "block_count": len(part_blocks),
            "chapter_count": len(part_ch), "image_count": part_image_count, "total_image_count": image_count_total,
            "all_chapters": all_ch, "bid_path": bid_path, "is_pdf": bool(parsed.get("is_pdf")),
            "visual_assets_dir": visual_dir, "visual_assets_status": asset_status, "visual_assets_note": asset_note,
            "visual_assets_count": len(part_assets),
            "comment_count": forensic["comment_count"], "comment_refs": forensic["comment_refs"],
            "unreferenced_comment_ids": forensic["unreferenced_comment_ids"], "revision_count": forensic["revision_count"],
            "external_links": forensic["external_links"], "forensic_verdict": forensic["forensic_verdict"],
            "visual_assets": part_assets, "image_manifest": part_assets,
        }
        entries.append({
            "sources": sources, "targets": targets, "scope_boundary": scope_boundary, "tender_basis": reqs,
            "tender_sources": docs, "has_tender_basis": has_tender, "prev_findings": prev_items,
            "visual_coverage": part_visual, "bid_meta": bid_meta, "visual_assets": part_assets,
            "visual_assets_dir": visual_dir, "visual_assets_status": asset_status, "visual_assets_note": asset_note,
            "forensic": forensic, "review_part": part_meta, "writer_session": writer,
            "max_rounds": max_rounds, "declared_scope": declared, "review_kind": kind, "warnings": soft_warnings,
        })
    all_target_ids = [t["id"] for e in entries for t in e["targets"]]
    snapshot = {
        "review_kind": kind, "bid_path": bid_path, "bid_sha256": bid_sha, "prev_path": prev_path,
        "prev_sha256": prev_sha, "tender_path": tender_path, "tender_sha256": tender_sha,
        "writer_session_ref": writer, "has_tender_basis": has_tender, "image_count": image_count_total,
        "target_ids": all_target_ids, "part_count": len(entries), "visual_assets_count": len(assets),
        "visual_assets_status": asset_status, "scope_boundary": entries[0]["scope_boundary"], "max_rounds": max_rounds,
    }
    info = {
        "source_kind": "reference",
        "run_extra": {"review_kind": kind, "review_snapshot": snapshot},
        "plan_extra": {
            "review_kind": kind, "target_count": len(all_target_ids), "block_count": len(all_target_ids),
            "chapter_count": len(full_included_ch), "part_count": len(entries), "finding_count": len(prev_items),
            "has_tender_basis": has_tender, "image_count": image_count_total,
            "visual_asset_count": len(assets), "visual_assets_status": asset_status,
        },
        "prepare_extra": {
            "review_kind": kind, "has_tender_basis": has_tender,
            "unreviewed_scope": list(dict.fromkeys(x for e in entries for x in e["scope_boundary"]["unreviewed_scope"])),
            "whole_book_pass_allowed": False, "compliance_claim_allowed": False,
            "part_count": len(entries), "visual_asset_count": len(assets),
            "visual_assets_status": asset_status, "visual_assets_dir": visual_dir,
            **({"warnings": soft_warnings, "user_message": soft_warnings[0]["user_message"]} if soft_warnings else {}),
        },
    }
    if soft_warnings:
        info["plan_extra"]["warnings"] = soft_warnings
    return [[e] for e in entries], info

def _pkt(domain: WorkDomain, run_id: str, scope: Any, part_id: str, base_rev: int, ref: dict[str, Any], chunk: list[dict[str, Any]], info: dict[str, Any]) -> dict[str, Any]:
    e, kind = chunk[0], domain.kind
    core = _base_pkt(domain, run_id, scope, part_id, base_rev, ref, info)
    core.update({
        "read_only": True, "review_kind": kind, "targets": e["targets"], "sources": e["sources"],
        "scope_boundary": e["scope_boundary"], "tender_basis": e["tender_basis"],
        "has_tender_basis": e["has_tender_basis"], "tender_basis_available": e["has_tender_basis"],
        "tender_sources": e["tender_sources"], "visual_coverage": e["visual_coverage"],
        "max_rounds": e["max_rounds"], "declared_scope": e["declared_scope"], "bid_meta": e["bid_meta"],
        "visual_assets": e.get("visual_assets") or [], "image_manifest": e.get("visual_assets") or [],
        "visual_assets_dir": e.get("visual_assets_dir"), "visual_assets_status": e.get("visual_assets_status"),
        "visual_assets_note": e.get("visual_assets_note") or "", "forensic": e.get("forensic") or {},
        "warnings": e.get("warnings") or [],
        "review_part": e.get("review_part") or {"part_index": 1, "part_total": 1, "chapters": [], "target_ids": [t["id"] for t in e["targets"]]},
        "image_audit": {
            "embedded_image_count": int(e["bid_meta"]["image_count"]),
            "images_total": int(e["visual_coverage"]["images_total"]),
            "effective_images_total": int(e["visual_coverage"]["images_total"]),
            "declared_images_total": int(e["visual_coverage"].get("declared_images_total", 0)),
            "images_checked": int(e["visual_coverage"]["images_checked"]),
            "status": e["visual_coverage"]["status"],
            "assets_status": e.get("visual_assets_status"),
            "assets_count": len(e.get("visual_assets") or []),
        },
        "isolation": {
            "read_only": True, "no_writer_history": True,
            "allowed_inputs": ["declared_scope", "tender_basis", "target_bid", "prev_findings_optional", "visual_assets_read_only"],
            "forbidden": ["writer_history", "draft_history", "project_db", "global_memory", "prior_conclusions", "writer_notes"],
        },
        "session_policy": {"require_independent_reviewer": True, "record_reviewer_and_writer_sessions": True, "self_review_must_be_labeled": True},
    })
    if kind == "review.recheck" or e["prev_findings"]:
        core["prev_findings"] = e["prev_findings"]
    first = e["targets"][0] if e["targets"] else {"id": "B0001", "chapter": "全文", "location": "段落1"}
    tpl = {
        "findings": [{"rule": "<规则编号>", "severity": "high", "tender_ref": "<招标依据定位或留空>", "bid_ref": f"{first['id']} / {first['location']}", "quotes": ["<待审终稿原文片段>"], "issue": "<问题说明>", "fix": "<修订建议>", "confidence": 0.9}],
        "checked_ids": [t["id"] for t in e["targets"][:2]], "unverified_scope": [],
        "visual_coverage": {"images_total": e["visual_coverage"]["images_total"], "images_checked": e["visual_coverage"]["images_checked"], "visual_verified": e["visual_coverage"]["visual_verified"]},
        "reviewer_session": "<独立子代理或干净会话标识>", "writer_session": "<撰写会话标识，如已知>",
        "review_mode": "independent_subagent", "independent_review": True, "skipped": [], "unread": [],
    }
    if kind == "review.recheck":
        prev_id = str((e["prev_findings"][0] if e["prev_findings"] else {}).get("finding_id") or "<上轮 finding_id>")
        tpl["dispositions"] = [{"finding_id": prev_id, "disposition": "accepted_risk", "reason": "<人工决定理由>"}]
    ins = "独立盲审零 API 契约：仅阅读本只读包（声明范围、招标依据、待审终稿、只读视觉素材清单与可选上轮清单），严禁引入撰写历史、项目库、全局记忆或旧结论；不得改写原文或自动改稿。逐条返回 findings[{rule,severity,tender_ref,bid_ref,quotes,issue,fix,confidence}]，quotes 必须逐字来自所引 bid_ref 对应的待审终稿声明块/单元格/页或招标依据，bid_ref 必须精确绑定到本包 targets 的 id（如 B0001 / 段落1），禁止跨章/跨块错引；checked_ids 只能列出实际检查过的本包 targets id，禁止使用章节名或 all 代替，未查部分写入 unverified_scope。必须如实记录 reviewer_session/writer_session/review_mode/independent_review：只有独立子代理或全新干净会话且会话标识可区分才算独立盲审；无独立子代理或自审时标 self_review/pending_independent_review 并诚实降级为待独立复核，不得冒充独立盲审。visual_assets 为本次运行导出的受控只读图片/渲染页清单（含 path、sha256、所属章节或页、尺寸），有视觉能力时逐张放大核查签章、裁剪与表头并在 visual_coverage 如实填写 images_checked/visual_verified；无视觉或渲染器不可用时必须标未验且不得放行。本包可能为按章节/内容预算切分的分片包（review_part），须完成全部片方可宣称整本合格。无招标依据时不得宣称符合招标要求；有内嵌图片或 PDF 页但未看图必须 visual_coverage 如实标未验且不得放行；局部审查、缺依据、未看图或关键缺陷未闭环均不得宣称整本合格。复审 review.recheck 须对照 prev_findings 输出六态处置 fixed/pending/handed_to_commercial/accepted_risk/new/unreviewed_scope；人工接受风险或转商务只记录决定与理由，不改写证据事实；禁止 skipped/unread。"
    return _pkt_wrap(core, {"schema": "tw.result/1", "kind": kind, "run": run_id, "part": part_id, "epoch": 1, **tpl}, ins)

def _parse_decisions(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    def add(fid: str, state_raw: Any, reason: Any) -> None:
        st_raw = str(state_raw or "").strip()
        st = _STATE.get(st_raw.casefold()) or _STATE.get(st_raw)
        _need(st is None, f"人工处置状态非法: {st_raw}", field="dispositions")
        out.append({"finding_id": str(fid or "").strip(), "disposition": st, "reason": str(reason or "")[:500]})
    if raw is None:
        return out
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                fid = str(item.get("finding_id") or item.get("prev_id") or item.get("id") or item.get("decision_id") or "")
                add(fid, item.get("disposition") or item.get("state") or item.get("status") or item.get("decision") or item.get("human_disposition"), item.get("reason") or item.get("note") or item.get("decision_reason"))
    elif isinstance(raw, dict):
        if any(k in raw for k in ("counts", "fixed", "pending", "items", "decision_ledger")) and "disposition" not in raw:
            return out
        for k, v in raw.items():
            if isinstance(v, str):
                add(k, v, "")
            elif isinstance(v, dict):
                add(k, v.get("disposition") or v.get("state") or v.get("status") or v.get("decision"), v.get("reason") or v.get("note"))
    else:
        raise _input_error("dispositions/human_decisions 必须为数组或对象", field="dispositions")
    return out


def _augment_unreviewed(disp: dict[str, Any], items: list[str]) -> None:
    existing = {str(x.get("reason") or "") for x in disp.get("unreviewed_scope") or [] if isinstance(x, dict)}
    for i, text in enumerate(dict.fromkeys(x for x in items if str(x).strip())):
        if text in existing:
            continue
        entry = {"finding_id": f"UNREVIEWED-{i + 1:03d}", "prev_id": None, "decision_id": "", "disposition": "unreviewed_scope", "state": "unreviewed_scope", "reason": text, "rule": "", "chapter": "", "quote": "", "source": "", "evidence": "", "source_verified": False, "current": None, "prev": None, "evidence_fact_unchanged": True}
        disp.setdefault("unreviewed_scope", []).append(entry)
        disp.setdefault("items", []).append(entry)
        disp.setdefault("details", []).append(entry)
    disp["counts"] = {s: len(disp.get(s) or []) for s in SIX_STATES}
    disp["summary"] = disp["counts"]
    disp["total"] = len(disp.get("items") or [])


_ANOM_USER_MESSAGES = {
    "PENDING_INDEPENDENT_REVIEW": "当前结果还不能确认是由独立的新会话或子代理完成的，可能受撰写思路影响，因此只作参考、不能当作独立盲审结论放行；建议新开一个干净对话或独立子代理重新审一遍。",
    "MISSING_VISUAL_CHECK": "标书中的图片还没有全部查看完，图片里的签章、截图参数或盖章位置可能漏检，本次不能判为整本合格；请对照只读导出的页图逐张核对后再更新核验结果。",
    "NO_TENDER_BASIS": "本次没有读到可用的招标原文依据，只能检查标书自身的前后矛盾，不能判断是否符合招标要求；如需核对招标符合性，请补充可读取的招标文件或粘贴招标条款后重新审查。",
    "PARTIAL_REVIEW_SCOPE": "这次只审查了部分章节或指定范围，没有覆盖整本标书，不能据此宣称整本合格；如需整本结论，请按全部范围把剩余部分也审完。",
    "REVIEW_FINDINGS_OPEN": "本次审查检出了尚待处理的问题，整本暂时不能判为合格；请按每条问题给出的修改建议修订标书或补充证明，再发起复审确认是否已解决。",
    "RECHECK_OPEN_ITEMS": "复审后仍有问题处于待补、新增、未审或已接受风险等未闭环状态，本次不能判为整本通过；请逐条处理这些问题或确认人工处置决定后再复审。",
}


def _review_anom(code: str, msg: str) -> dict[str, Any]:
    um = _ANOM_USER_MESSAGES.get(code)
    if um is None:
        um = f"{msg}。该提示不影响查看已有结果，但会影响整本合格结论；请核对未审范围或问题清单后按提示处理。"
    elif code in {"MISSING_VISUAL_CHECK", "RECHECK_OPEN_ITEMS", "REVIEW_FINDINGS_OPEN"} and re.search(r"\d", msg):
        um = f"{um}（本次相关数量：{'、'.join(re.findall(r'\d+', msg)[:3])}）"
    return {"code": code, "severity": "warning", "target_id": "review", "evidence": msg, "auto_fixable": False, "user_message": um}


def _is_visual_warning(text: str) -> bool:
    s = str(text or "")
    return any(tok in s for tok in ("未看图", "视觉核验", "只读页图", "页图渲染", "内嵌图片"))


def _chk(conn: Any, scope: Any, paths: Any, m: dict[str, Any], meta: dict[str, Any], result: dict[str, Any], raw_bytes: int):
    kind = str(m.get("kind") or "")
    _need(raw_bytes > int(meta["max_result_bytes"]), "结果字节数超过该分片上限", details={"max_result_bytes": meta["max_result_bytes"]})
    pkt = _read_pkt(paths, scope.lot_id, m["run"], meta["part"])
    _need(pkt.get("input_digest") != meta["input_digest"], "任务包 input_digest 与运行清单不一致")
    _need(bool(result.get("skipped") or result.get("unread")), f"{kind} 不允许 skipped/unread（未审范围请写入 unverified_scope）")
    raw_findings = result.get("findings")
    _need(not isinstance(raw_findings, list), "result.findings 必须为数组", field="findings")
    sources = [s for s in pkt.get("sources") or [] if isinstance(s, dict)]
    src_by_id = {str(s.get("id") or ""): s for s in sources if str(s.get("id") or "")}
    targets = pkt.get("targets") or []
    rows: list[dict[str, Any]] = []
    for t in targets:
        if not isinstance(t, dict):
            continue
        tid = str(t.get("id") or "")
        src = src_by_id.get(tid, {})
        row = {"id": tid, "chapter": str(t.get("chapter") or src.get("chapter") or "全文"), "location": str(t.get("location") or src.get("location") or ""), "text": str(src.get("text") or "")}
        if t.get("page") is not None or src.get("page") is not None:
            row["page"] = t.get("page") if t.get("page") is not None else src.get("page")
        rows.append(row)
    pkt_reqs = [r for r in pkt.get("tender_basis") or [] if isinstance(r, dict) and any(_substantive(r.get(k)) for k in ("quote", "source_quote"))]
    pkt_docs = [d for d in pkt.get("tender_sources") or [] if isinstance(d, dict) and _substantive(d.get("text"))]
    has_tender = bool(pkt.get("has_tender_basis")) and bool(pkt_reqs or pkt_docs)
    tender_text = "\n".join([*[str(r.get("quote") or r.get("source_quote") or "") for r in pkt_reqs], *[str(d.get("text") or "") for d in pkt_docs]])
    findings, seen = [], set()
    for i, raw in enumerate(raw_findings):
        f = _normalize_finding(raw, rows, tender_text, has_tender, i)
        _need(f["finding_id"] in seen, f"findings[{i}] finding_id 重复", field="findings")
        seen.add(f["finding_id"])
        findings.append(f)
    checked_raw = result.get("checked_ids")
    _need(not isinstance(checked_raw, list), "result.checked_ids 必须为字符串数组", field="checked_ids")
    checked_ids = [str(x).strip() for x in checked_raw if isinstance(x, str) and str(x).strip()]
    _need(len(checked_ids) != len(checked_raw), "checked_ids 必须为字符串数组", field="checked_ids")
    target_ids = {str(t.get("id") or "") for t in targets if isinstance(t, dict) and str(t.get("id") or "")}
    unknown = [c for c in checked_ids if c not in target_ids]
    _need(bool(unknown), "checked_ids 含越界或未知目标（仅允许本包 targets 的 id）", code="REVIEW_CHECKED_ID_UNKNOWN", field="checked_ids", details={"unknown_ids": unknown[:20]})
    checked_set = set(checked_ids)
    unchecked = [t for t in targets if isinstance(t, dict) and str(t.get("id") or "") not in checked_set]
    raw_unv = result.get("unverified_scope")
    if raw_unv is None:
        unv_host: list[str] = []
    elif isinstance(raw_unv, str):
        unv_host = [raw_unv]
    elif isinstance(raw_unv, list):
        unv_host = [str(x.get("label") or x.get("reason") or x.get("title") or json_dump(x)) if isinstance(x, dict) else str(x) for x in raw_unv if str(x).strip()]
    else:
        raise _input_error("unverified_scope 必须为数组", field="unverified_scope")
    image_count = int((pkt.get("bid_meta") or {}).get("image_count") or 0)
    visual_keys = ("visual_verified", "verified", "images_checked", "checked", "images_total", "total", "status", "visual_status", "image_status", "unchecked_images", "images_unchecked", "unviewed_images", "unverified_images", "pending_images", "missing_images", "unchecked_count", "unverified_count", "unchecked", "unviewed")
    raw_visual = result.get("visual_coverage")
    if isinstance(raw_visual, dict):
        vraw: Any = dict(raw_visual)
        for key in visual_keys:
            if key in result and key not in vraw:
                vraw[key] = result[key]
    elif raw_visual is None:
        top_visual = {k: result[k] for k in visual_keys if k in result}
        vraw = top_visual or None
    else:
        vraw = raw_visual
    pkt_visual = pkt.get("visual_coverage") if isinstance(pkt.get("visual_coverage"), dict) else {}
    try:
        pkt_total = max(0, int(pkt_visual.get("images_total") or pkt_visual.get("declared_images_total") or 0))
    except (TypeError, ValueError):
        pkt_total = 0
    try:
        pkt_checked = max(0, int(pkt_visual.get("images_checked") or 0))
    except (TypeError, ValueError):
        pkt_checked = 0
    pkt_declared_unviewed = image_count == 0 and pkt_total > 0 and pkt_checked < pkt_total
    pkt_unverified = bool(pkt_visual.get("explicit_unverified") is True or pkt_declared_unviewed)
    if isinstance(vraw, dict):
        try:
            cur_total = max(0, int(vraw.get("images_total", vraw.get("total", 0)) or 0))
        except (TypeError, ValueError):
            cur_total = 0
        if pkt_total > cur_total:
            vraw["images_total"] = pkt_total
        if pkt_unverified:
            vraw["status"] = "unverified"
            vraw["visual_verified"] = False
    elif vraw is None and (pkt_total > 0 or pkt_unverified):
        vraw = {"images_total": pkt_total, "images_checked": 0}
        if pkt_unverified:
            vraw["status"] = "unverified"
            vraw["visual_verified"] = False
    elif isinstance(vraw, bool) and (pkt_total > 0 or pkt_unverified):
        vraw = {"images_total": pkt_total, "images_checked": 0, "visual_verified": vraw}
        if pkt_unverified:
            vraw["status"] = "unverified"
            vraw["visual_verified"] = False
    visual = _visual(vraw, image_count, {})
    visual_ok = bool(visual["visual_ok"])
    effective_total = int(visual["images_total"])
    image_audit = {"embedded_image_count": image_count, "images_total": effective_total, "effective_images_total": effective_total, "declared_images_total": int(visual.get("declared_images_total", 0)), "images_checked": visual["images_checked"], "status": visual["status"], "note": ("本地文档解析实际检测内嵌图片计数；存在声明图片未看齐或显式未验视觉，强制标未验" if not visual_ok else ("本地文档解析实际检测内嵌图片已看齐" if image_count > 0 else "本地文档解析未检测到内嵌图片"))}
    extra_meta = m.get("extra") if isinstance(m.get("extra"), dict) else {}
    snapshot = extra_meta.get("review_snapshot") if isinstance(extra_meta.get("review_snapshot"), dict) else {}
    snapshot_writer = snapshot.get("writer_session_ref") or snapshot.get("writer_session") or snapshot.get("writer_session_id") or snapshot.get("source_session_ref") or snapshot.get("source_session") or extra_meta.get("writer_session_ref")
    indep = _independence(result, snapshot_writer)
    sb = dict(pkt.get("scope_boundary") or {})
    sb["has_tender_basis"] = sb["tender_basis_available"] = has_tender
    sb_unv = [str(x).strip() for x in sb.get("unreviewed_scope") or [] if str(x).strip()]
    if not has_tender and not any("缺少招标依据" in x for x in sb_unv):
        sb_unv.append("缺少招标依据（无招标依据）：仅审稿件内部一致性，不得宣称符合招标要求")
    visual_note = str(pkt.get("visual_assets_note") or "")
    sb_unv = [x for x in sb_unv if not _is_visual_warning(x)]
    unv_host = [x for x in unv_host if not _is_visual_warning(x)]
    unv: list[str] = []
    for x in [*sb_unv, *unv_host]:
        s = str(x).strip()
        if s and s not in unv:
            unv.append(s)
    if unchecked:
        ids = [str(t.get("id") or "") for t in unchecked]
        msg = f"未审范围：{len(ids)} 个声明范围内正文块未检查（{', '.join(ids[:20])}{'…' if len(ids) > 20 else ''}）"
        if msg not in unv:
            unv.append(msg)
    for ch in sb.get("excluded_chapters") or []:
        msg = f"未审范围：未包含章节 {ch}"
        if msg not in unv:
            unv.append(msg)
    for v in sb.get("excluded_vendors") or []:
        msg = f"未审范围：排除厂商 {v}"
        if msg not in unv:
            unv.append(msg)
    if not visual_ok:
        unv.append(f"内嵌图片未完成视觉核验（未看图，已核 {visual['images_checked']}/{effective_total}）")
        if visual_note and visual_note not in unv:
            unv.append(visual_note)
    if not has_tender and not any("缺少招标依据" in x for x in unv):
        unv.append("缺少招标依据（无招标依据）：仅审稿件内部一致性，不得宣称符合招标要求")
    if not indep["independence_verified"] and not any("待独立复核" in x for x in unv):
        unv.append("待独立复核：未验证独立子代理或干净会话，不得冒充独立盲审")
    sb["unreviewed_scope"] = list(unv)
    sb["visual_verified"] = visual_ok
    scope_complete = not unchecked and not sb.get("excluded_vendors") and not sb.get("excluded_chapters") and not sb.get("only_disqualifiers")
    reasons: list[str] = []
    if not has_tender:
        reasons.append("缺少招标依据（无招标依据），不得宣称符合招标要求")
    if not indep["independence_verified"]:
        reasons.append("待独立复核，不得冒充独立盲审或宣称整本合格")
    if not visual_ok:
        reasons.append("未完成内嵌图片视觉核验，未看图不放行")
    if not scope_complete:
        reasons.append("仅完成部分范围审查，不得宣称整本合格")
    if unv:
        reasons.append("存在未审或待核范围，不得宣称整本合格")
    anomalies: list[dict[str, Any]] = []
    def add_anom(code: str, msg: str) -> None:
        anomalies.append(_review_anom(code, msg))
    if not indep["independence_verified"]:
        add_anom("PENDING_INDEPENDENT_REVIEW", str(indep["independence_note"]))
    if not visual_ok:
        add_anom("MISSING_VISUAL_CHECK", f"图片未核验 {visual['images_checked']}/{effective_total}")
    if not has_tender:
        add_anom("NO_TENDER_BASIS", "无招标依据，仅审内部一致性")
    if not scope_complete:
        add_anom("PARTIAL_REVIEW_SCOPE", "仅局部审查，不得宣称整本合格")
    extra: dict[str, Any] = {"findings": findings, "finding_count": len(findings), "checked_ids": checked_ids, "unchecked_ids": [str(t.get("id") or "") for t in unchecked], "unverified_scope": list(unv), "unreviewed_scope": list(unv), "visual_coverage": visual, "visual_verified": visual_ok, "image_audit": image_audit, "independence": indep, "reviewer_session": indep["reviewer_session"], "writer_session": indep["writer_session"], "sessions_distinct": indep["sessions_distinct"], "review_mode": indep["review_mode"], "independent_review": indep["independent_review"], "independence_verified": indep["independence_verified"], "pending_independent_review": indep["pending_independent_review"], "has_tender_basis": has_tender, "tender_basis_available": has_tender, "scope_boundary": sb, "scope_complete": scope_complete, "partial_review": not scope_complete, "visual_assets_count": len(pkt.get("visual_assets") or []), "review_part": pkt.get("review_part") or {}, "evidence_fact_unchanged": True}
    if kind == "review.recheck":
        prev = [dict(x) for x in pkt.get("prev_findings") or []]
        decisions = _parse_decisions(result.get("human_decisions") if result.get("human_decisions") is not None else (result.get("dispositions") if result.get("dispositions") is not None else result.get("decisions")))
        human_decisions = []
        for dec in decisions:
            fid = dec["finding_id"]
            idx = next((i for i, p in enumerate(prev) if fid and fid in {str(p.get("finding_id") or ""), str(p.get("id") or ""), str(p.get("decision_id") or ""), str(p.get("prev_id") or "")}), None)
            _need(idx is None, "人工处置引用了不存在的上轮缺陷", field="dispositions", details={"finding_id": fid})
            assert idx is not None
            item = prev[idx]
            item["disposition"] = item["state"] = item["human_disposition"] = dec["disposition"]
            item["decision_reason"] = dec["reason"]
            item["decision_id"] = str(item.get("decision_id") or item.get("finding_id") or item.get("id") or fid)
            human_decisions.append({"finding_id": str(item.get("finding_id") or item.get("id") or fid), "disposition": dec["disposition"], "reason": dec["reason"], "quote": str(item.get("quote") or item.get("evidence") or ""), "evidence": str(item.get("evidence") or item.get("quote") or ""), "source": str(item.get("source") or item.get("location") or ""), "evidence_fact_unchanged": True})
        currents = list(findings)
        local_blocks = [
            {
                "chapter": str(s.get("chapter") or "全文"), "headings": str(s.get("headings") or ""),
                "location": str(s.get("location") or ""), "text": str(s.get("text") or ""),
                "comment_ids": list(s.get("comment_ids") or []), "rev_count": int(s.get("rev_count") or 0),
                "hrefs": list(s.get("hrefs") or []),
            }
            for s in sources
        ]
        for lf in _local_findings(local_blocks):
            lf_loc, lf_ch = str(lf.get("location") or ""), str(lf.get("chapter") or "")
            sid = next((r["id"] for r in rows if r["location"] == lf_loc and (not lf_ch or _row_compact_match(r["chapter"], lf_ch))), "")
            ref = f"{sid} / {lf_loc}" if sid else lf_loc
            try:
                nf = _normalize_finding({"rule": lf.get("rule"), "severity": lf.get("severity"), "bid_ref": ref, "quotes": [lf.get("quote") or lf.get("evidence")], "issue": lf.get("title"), "fix": lf.get("fix"), "confidence": 1.0, "chapter": lf_ch, "finding_id": lf.get("finding_id"), "is_disqualifier": lf.get("is_disqualifier")}, rows, tender_text, has_tender, len(currents))
            except InvalidInputError:
                continue
            if not any(c["rule"] == nf["rule"] and _compact(c.get("quote")) == _compact(nf.get("quote")) for c in currents):
                if any(c["finding_id"] == nf["finding_id"] for c in currents):
                    nf["finding_id"] = nf["id"] = "F-" + digest([nf["finding_id"], str(len(currents))])[:12].upper()
                currents.append(nf)
        disp = _dispositions(currents, prev, sb.get("excluded_vendors") or [], sb.get("requested_chapters") or [], bool(sb.get("only_disqualifiers")), ["technical"])
        unrev_extra = [f"未审范围：排除厂商 {v}" for v in (sb.get("excluded_vendors") or [])] + [f"未审范围：未包含章节 {ch}" for ch in (sb.get("excluded_chapters") or [])] + [f"未审范围：{t.get('id')} {t.get('chapter')} {t.get('location')}" for t in unchecked[:50]]
        _augment_unreviewed(disp, unrev_extra)
        counts = {s: int(disp.get("counts", {}).get(s, 0)) for s in SIX_STATES}
        unresolved_total = sum(counts[s] for s in ("pending", "new", "unreviewed_scope", "accepted_risk", "handed_to_commercial"))
        if unresolved_total:
            reasons.append(f"复审仍有 {unresolved_total} 项未闭环（pending/new/unreviewed_scope/accepted_risk/handed_to_commercial），不得宣称整本合格")
            add_anom("RECHECK_OPEN_ITEMS", f"仍有 {unresolved_total} 项未闭环")
        extra.update({"dispositions": disp, "disposition_counts": counts, "disposition_summary": counts, "human_decisions": human_decisions, "human_decision_count": len(human_decisions), "current_finding_count": len(currents), "prev_finding_count": len(prev), "round": int(result.get("round") or 2), "max_rounds": int(pkt.get("max_rounds") or 2), "evidence_fact_unchanged": True})
    elif findings:
        reasons.append("存在未闭环缺陷发现，不得宣称整本合格")
        add_anom("REVIEW_FINDINGS_OPEN", f"检出 {len(findings)} 条缺陷待闭环")
    whole_ok = not reasons
    extra.update({"whole_book_pass_allowed": whole_ok, "compliance_claim_allowed": whole_ok, "claim_reasons": reasons, "quality_gate": "pass" if whole_ok else "warn", "anomalies": anomalies})
    if anomalies:
        extra["user_message"] = anomalies[0]["user_message"]
    return [{"unit_id": "review", "checked_count": len(checked_ids), "finding_count": len(findings)}], [], [], extra


def _aggregate_review_drs(kind: str, drs: list[dict[str, Any]]) -> dict[str, Any]:
    if len(drs) == 1:
        return drs[0]
    out = dict(drs[0])
    findings: list[dict[str, Any]] = []
    seen_f: set[str] = set()
    for dr in drs:
        for f in dr.get("findings") or []:
            if isinstance(f, dict):
                key = str(f.get("finding_id") or f.get("id") or json_dump(f))
                if key not in seen_f:
                    seen_f.add(key)
                    findings.append(f)
    out["findings"] = findings
    out["finding_count"] = len(findings)
    for key in ("checked_ids", "unchecked_ids", "unverified_scope"):
        vals: list[str] = []
        for dr in drs:
            for x in dr.get(key) or []:
                sx = str(x)
                if sx and sx not in vals:
                    vals.append(sx)
        out[key] = vals
    totals = sum(int((dr.get("visual_coverage") or {}).get("images_total") or 0) for dr in drs)
    checked = sum(int((dr.get("visual_coverage") or {}).get("images_checked") or 0) for dr in drs)
    declared = sum(int((dr.get("visual_coverage") or {}).get("declared_images_total") or 0) for dr in drs)
    actual = sum(int((dr.get("visual_coverage") or {}).get("actual_image_count") or 0) for dr in drs)
    explicit = any(bool((dr.get("visual_coverage") or {}).get("explicit_unverified")) for dr in drs)
    visual_ok = all(bool(dr.get("visual_verified")) for dr in drs) and not explicit and (totals == 0 or checked >= totals)
    status = "no_images" if totals == 0 and visual_ok else ("verified" if visual_ok else "unverified")
    visual_cov = {"images_total": totals, "effective_images_total": totals, "images_checked": checked, "visual_verified": visual_ok, "declared_images_total": declared, "actual_image_count": actual, "visual_ok": visual_ok, "status": status, "explicit_unverified": explicit}
    out["visual_coverage"] = visual_cov
    out["visual_verified"] = visual_ok
    embedded = sum(int((dr.get("image_audit") or {}).get("embedded_image_count") or 0) for dr in drs)
    out["image_audit"] = {"embedded_image_count": embedded, "images_total": totals, "effective_images_total": totals, "declared_images_total": declared, "images_checked": checked, "status": status, "note": f"多分片聚合：{len(drs)} 片，实际内嵌图片 {embedded} 张，已核 {checked}/{totals}"}
    unv = [str(x).strip() for x in out.get("unverified_scope") or [] if str(x).strip()]
    unv = [x for x in unv if not _is_visual_warning(x)]
    if not visual_ok:
        unv.append(f"内嵌图片未完成视觉核验（未看图，已核 {checked}/{totals}）")
    ded: list[str] = []
    for x in unv:
        if x not in ded:
            ded.append(x)
    out["unverified_scope"] = list(ded)
    out["unreviewed_scope"] = list(ded)
    indep_ok = all(bool(dr.get("independence_verified")) for dr in drs)
    independent = all(bool(dr.get("independent_review")) for dr in drs)
    pending = any(bool(dr.get("pending_independent_review")) for dr in drs) or not indep_ok
    modes = {str(dr.get("review_mode") or "") for dr in drs}
    mode = next(iter(modes)) if len(modes) == 1 else ("self_review" if "self_review" in modes else "pending_independent_review")
    first = drs[0]
    out.update({"independent_review": independent, "independence_verified": indep_ok, "pending_independent_review": pending, "review_mode": mode, "reviewer_session": first.get("reviewer_session"), "writer_session": first.get("writer_session"), "sessions_distinct": all(bool(dr.get("sessions_distinct")) for dr in drs)})
    indep = dict(first.get("independence") or {})
    indep.update({"independent_review": independent, "independence_verified": indep_ok, "pending_independent_review": pending, "review_mode": mode})
    out["independence"] = indep
    has_tender = all(bool(dr.get("has_tender_basis")) for dr in drs)
    out["has_tender_basis"] = out["tender_basis_available"] = has_tender
    sb = dict(first.get("scope_boundary") or {})
    sb.pop("review_part", None)
    included: list[str] = []
    excluded: list[str] = []
    for dr in drs:
        sbd = dr.get("scope_boundary") or {}
        for ch in sbd.get("included_chapters") or []:
            if ch not in included:
                included.append(ch)
        for ch in sbd.get("excluded_chapters") or []:
            if ch not in excluded:
                excluded.append(ch)
    sb.update({"included_chapters": included, "excluded_chapters": excluded, "has_tender_basis": has_tender, "tender_basis_available": has_tender, "unreviewed_scope": ded, "visual_verified": visual_ok, "part_count": len(drs)})
    out["scope_boundary"] = sb
    scope_complete = all(bool(dr.get("scope_complete")) for dr in drs) and not out["unchecked_ids"] and not sb.get("excluded_vendors") and not sb.get("excluded_chapters") and not sb.get("only_disqualifiers")
    out["scope_complete"] = scope_complete
    out["partial_review"] = not scope_complete
    reasons: list[str] = []
    if not has_tender:
        reasons.append("缺少招标依据（无招标依据），不得宣称符合招标要求")
    if not indep_ok:
        reasons.append("待独立复核，不得冒充独立盲审或宣称整本合格")
    if not visual_ok:
        reasons.append("未完成内嵌图片视觉核验，未看图不放行")
    if not scope_complete:
        reasons.append("仅完成部分范围审查，不得宣称整本合格")
    if ded:
        reasons.append("存在未审或待核范围，不得宣称整本合格")
    if kind != "review.recheck" and findings:
        reasons.append("存在未闭环缺陷发现，不得宣称整本合格")
    whole_ok = not reasons
    out["claim_reasons"] = reasons
    out["whole_book_pass_allowed"] = whole_ok
    out["compliance_claim_allowed"] = whole_ok
    out["quality_gate"] = "pass" if whole_ok else "warn"
    anomalies: list[dict[str, Any]] = []
    seen_a: set[tuple[str, str]] = set()
    for dr in drs:
        for a in dr.get("anomalies") or []:
            if isinstance(a, dict):
                key = (str(a.get("code") or ""), str(a.get("evidence") or ""))
                if key not in seen_a:
                    seen_a.add(key)
                    anomalies.append(a)
    codes = {str(a.get("code") or "") for a in anomalies if isinstance(a, dict)}

    def add_anom(code: str, msg: str) -> None:
        if code not in codes:
            codes.add(code)
            anomalies.append(_review_anom(code, msg))

    if not indep_ok:
        add_anom("PENDING_INDEPENDENT_REVIEW", str(indep.get("independence_note") or "待独立复核"))
    if not visual_ok:
        add_anom("MISSING_VISUAL_CHECK", f"图片未核验 {checked}/{totals}")
    if not has_tender:
        add_anom("NO_TENDER_BASIS", "无招标依据，仅审内部一致性")
    if not scope_complete:
        add_anom("PARTIAL_REVIEW_SCOPE", "仅局部审查，不得宣称整本合格")
    if kind != "review.recheck" and findings:
        add_anom("REVIEW_FINDINGS_OPEN", f"检出 {len(findings)} 条缺陷待闭环")
    for a in anomalies:
        if isinstance(a, dict) and not a.get("user_message"):
            a["user_message"] = _review_anom(str(a.get("code") or ""), str(a.get("evidence") or ""))["user_message"]
    out["anomalies"] = anomalies
    if anomalies:
        out["user_message"] = str(anomalies[0].get("user_message") or "")
    out["review_part_count"] = len(drs)
    out["review_parts"] = [{"part_index": i + 1, "finding_count": dr.get("finding_count"), "checked_count": len(dr.get("checked_ids") or []), "visual_verified": dr.get("visual_verified"), "quality_gate": dr.get("quality_gate")} for i, dr in enumerate(drs)]
    return out


def _publish(kind: str, paths: Any, conn: Any, scope: Any, actor: Any, m: dict[str, Any], recs: dict[str, dict[str, Any]], *, dry_run: bool, engine: str, operation_key: str, projects_root: Path) -> dict[str, Any]:
    drs = [dict(recs[p["part"]]["domain_result"]) for p in m["parts"] if p["part"] in recs]
    dr = _aggregate_review_drs(kind, drs) if drs else {}
    snap = (m.get("extra") or {}).get("review_snapshot") or {}
    for path_key, sha_key, msg in (("bid_path", "bid_sha256", "待审终稿已变化，请重新准备盲审任务包"), ("prev_path", "prev_sha256", "上轮缺陷清单已变化，请重新准备复审包"), ("tender_path", "tender_sha256", "招标依据已变化，请重新准备盲审任务包")):
        raw_path = snap.get(path_key)
        if raw_path:
            try:
                cur = _sha(Path(str(raw_path)).read_bytes())
            except OSError as exc:
                raise StaleRevisionError(f"{msg}（文件不可读）", details={"reason": "stale_review_input", "path_key": path_key, "user_message": _error_user_message(msg, details={"reason": "stale_review_input"})}) from exc
            if cur != snap.get(sha_key):
                raise StaleRevisionError(msg, details={"reason": "stale_review_input", "path_key": path_key, "user_message": _error_user_message(msg, details={"reason": "stale_review_input"})})
    row = conn.execute("SELECT baseline_revision FROM lot_workbench_state WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)).fetchone()
    base = int(row[0]) if row is not None else 0
    if dry_run:
        return {"would_publish": True, "baseline_revision": base, "chapters": [], "review_kind": kind, "finding_count": dr.get("finding_count"), "whole_book_pass_allowed": dr.get("whole_book_pass_allowed"), "compliance_claim_allowed": dr.get("compliance_claim_allowed"), "disposition_counts": dr.get("disposition_counts"), "review_part_count": dr.get("review_part_count", 1)}
    report = {"review_kind": kind, "engine": engine, "generation_mode": "agent", "baseline_revision": base, "chapters": [], "llm_invocations_added": 0, **dr, "next_actions": [{"type": "read_back", "reason": "回读复审收据、未审范围与六态处置", "command": f"tw --root {projects_root} --json --engine agent work status -p {scope.project_id} -l {scope.lot_id} --run {m['run']}"}]}
    report["report_path"] = _dump(paths, scope.lot_id, ["agent_work", m["run"], "review_report.json"], report)
    return report

def _extra(conn: Any, scope: Any, m: dict[str, Any]) -> dict[str, Any]:
    saved = m.get("last_finish_receipt") or {}
    keys = ("review_kind", "findings", "finding_count", "checked_ids", "unchecked_ids", "unverified_scope", "unreviewed_scope", "visual_coverage", "visual_verified", "image_audit", "independence", "reviewer_session", "writer_session", "review_mode", "independent_review", "independence_verified", "pending_independent_review", "has_tender_basis", "tender_basis_available", "scope_boundary", "whole_book_pass_allowed", "compliance_claim_allowed", "claim_reasons", "dispositions", "disposition_counts", "disposition_summary", "human_decisions", "human_decision_count", "evidence_fact_unchanged", "report_path", "review_part_count", "review_parts", "visual_assets_count", "review_part")
    return {k: saved[k] for k in keys if k in saved}


register_work_domain(WorkDomain("review.blind", "review.blind/1", dict, source_optional=True, prepare_hook=lambda *a: _prep("review.blind", *a), packet_hook=_pkt, check_part=_chk, publish_domain=lambda *a, **kw: _publish("review.blind", *a, **kw), read_extra=_extra))
register_work_domain(WorkDomain("review.recheck", "review.recheck/1", dict, source_optional=True, prepare_hook=lambda *a: _prep("review.recheck", *a), packet_hook=_pkt, check_part=_chk, publish_domain=lambda *a, **kw: _publish("review.recheck", *a, **kw), read_extra=_extra))
