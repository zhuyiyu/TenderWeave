"""阶段 1 切片 2：招标目录接件纯只读识别（0-LLM、零数据库/目录写入）。"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

from core.errors import InvalidInputError

TEMP_SUFFIXES = (".tmp", ".crdownload", ".part", ".swp", ".download", ".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3")
MAX_DEPTH, MAX_FILES = 32, 5000
_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _num(text: str) -> int | None:
    if text.isdigit():
        return int(text)
    if text in _CN_DIGITS:
        return _CN_DIGITS[text]
    if len(text) == 2 and text.startswith("十") and text[1] in _CN_DIGITS:
        return 10 + _CN_DIGITS[text[1]]
    return None


def _role_for(filename: str) -> str:
    stem, text = Path(filename).stem.lower(), filename.lower()
    if ("bid-" in text or stem in {"技术标", "商务标"} or ("投标文件" in filename and "投标文件格式" not in filename) or any(k in filename for k in ("投标稿", "投标书", "标书草稿", "待审稿", "响应文件", "应答文件", "技术响应", "商务响应"))):
        return "draft_review"
    if any(k in filename for k in ("澄清", "补遗", "更正", "答疑")) or any(k in text for k in ("addendum", "clarification")):
        return "addendum"
    if Path(filename).suffix.lower() in {".xlsx", ".xls", ".csv", ".et"} or any(k in filename for k in ("报价表", "设备清单", "货物清单", "采购清单", "工程量清单", "参数清单", "清单表")):
        return "unknown"
    if any(k in filename for k in ("证明", "彩页", "白皮书", "函件")) or any(k in text for k in ("whitepaper", "brochure")):
        return "evidence"
    if any(k in filename for k in ("参考", "旧稿", "旧版")) or "reference" in text:
        return "reference"
    if "rfp" in text or any(k in filename for k in ("招标", "发售稿", "采购文件", "磋商文件", "谈判文件", "询价文件", "采购需求", "技术规范书")):
        return "tender"
    return "unknown"


def _lot_for(rel_path: str) -> tuple[str | None, str]:
    name = Path(rel_path).name
    for text in (name, rel_path):
        m = re.search(r"LOT[-_ ]?(\d+)", text, re.I)
        if m:
            return f"LOT-{int(m.group(1)):02d}", f"lot:{int(m.group(1))}"
    num = r"([0-9]+|[一二三四五六七八九十]{1,3})"
    pats = (rf"(?:标段|标包|包件|分包)\s*{num}", rf"第\s*{num}\s*(?:标段|标包|包件|分包|包)", rf"包\s*{num}")
    for pat in pats:
        for text in (name, rel_path):
            m = re.search(pat, text)
            if m and (num_val := _num(m.group(1))) is not None:
                return m.group(0), f"lot:{num_val}"
    return None, ""


def _version_for(filename: str) -> str | None:
    stem = Path(filename).stem
    if m := re.search(r"[Vv](\d+(?:\.\d+)?)", stem):
        return f"V{m.group(1)}"
    if m2 := re.search(r"第[0-9一二三四五六七八九十]+版", stem):
        return m2.group(0)
    return next((label for label in ("发售稿", "澄清稿", "定稿", "终稿", "修订版", "初稿") if label in stem), None)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_dir_arg(dir_path: str | os.PathLike[str]) -> Path:
    raw = os.fspath(dir_path)
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise InvalidInputError("接件目录路径为空或含非法字符", field="dir")
    if ".." in re.split(r"[\\/]+", raw.strip()):
        raise InvalidInputError("接件目录不允许包含 .. 路径穿越段", field="dir")
    candidate = Path(raw.strip()).expanduser()
    if candidate.is_symlink() or not candidate.exists() or not candidate.is_dir():
        raise InvalidInputError("接件目录不存在、不是目录或为符号链接", field="dir")
    return candidate.resolve(strict=True)


def _tag_group(items: list[dict[str, Any]], code: str, reason: str, groups: list[dict[str, Any]]) -> None:
    rels = sorted(s["rel_path"] for s in items)
    for s in items:
        if code not in s["ambiguity"]:
            s["ambiguity"].append(code)
            s["notice"] = f"{s['notice']}；{reason}" if s["notice"] else reason
    groups.append({"code": code, "files": rels, "reason": reason})


def scan_tender_directory(dir_path: str | os.PathLike[str]) -> dict[str, Any]:
    """只读扫描目录并返回角色/标段/版本候选与歧义，绝不写库或改动输入目录。"""
    root = _validate_dir_arg(dir_path)
    root_st = root.stat(follow_symlinks=False)
    seen_inodes: set[tuple[int, int]] = {(root_st.st_dev, root_st.st_ino)}
    depth_truncated: list[str] = []
    unreadable_dirs: list[str] = []

    def _on_walk_error(exc: OSError) -> None:
        unreadable_dirs.append(str(exc.filename or ""))

    sources: list[dict[str, Any]] = []
    skipped_symlinks: list[dict[str, str]] = []
    for current_s, dirs, files in os.walk(root, topdown=True, followlinks=False, onerror=_on_walk_error):
        current = Path(current_s)
        depth = len(current.relative_to(root).parts)
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            if d.startswith((".", "~$")) or (current / d).is_symlink():
                continue
            d_rel = (current / d).relative_to(root).as_posix()
            if depth + 1 > MAX_DEPTH:
                depth_truncated.append(d_rel)
                continue
            try:
                dst = (current / d).stat(follow_symlinks=False)
            except OSError:
                unreadable_dirs.append(d_rel)
                continue
            ino_key = (dst.st_dev, dst.st_ino)
            if ino_key not in seen_inodes:
                seen_inodes.add(ino_key)
                kept_dirs.append(d)
        dirs[:] = kept_dirs
        for name in sorted(files):
            if name.startswith((".", "~")) or name.lower().endswith(TEMP_SUFFIXES):
                continue
            fp = current / name
            rel = fp.relative_to(root).as_posix()
            if fp.is_symlink():
                try:
                    inside = fp.resolve(strict=True).is_relative_to(root)
                except OSError:
                    inside = False
                skipped_symlinks.append({"rel_path": rel, "reason": "symlink_skipped" if inside else "out_of_root"})
                continue
            resolved = fp.resolve()
            if not resolved.is_relative_to(root):
                skipped_symlinks.append({"rel_path": rel, "reason": "out_of_root"})
                continue
            if not fp.is_file():
                continue
            if len(sources) >= MAX_FILES:
                raise InvalidInputError(f"单次接件识别文件数超过上限 {MAX_FILES}", field="dir")
            role, (lot_hint, lot_key) = _role_for(name), _lot_for(rel)
            size_bytes = fp.stat().st_size
            notice = "待审投标稿/BID 文件仅可用于对照或体检，严禁作为招标依据" if role == "draft_review" else ""
            if size_bytes == 0:
                notice = (notice + "；" if notice else "") + "文件为 0 字节空文件，不可作为招标依据，请重新放入有效文件"
            sources.append({"filename": name, "rel_path": rel, "sha256": _sha256_file(fp), "size_bytes": size_bytes, "role_candidate": role,
                            "version_hint": _version_for(name), "lot_hint": lot_hint, "lot_key": lot_key, "ambiguity": [], "notice": notice,
                            "cannot_use_as_tender_basis": size_bytes == 0 or role in {"draft_review", "reference", "unknown"}})
    sources.sort(key=lambda s: s["rel_path"])
    groups: list[dict[str, Any]] = []
    by_name, by_lot = {}, {}
    for item in sources:
        by_name.setdefault(item["filename"], []).append(item)
        if item["role_candidate"] == "tender" and item["size_bytes"] > 0:
            by_lot.setdefault(item["lot_key"], []).append(item)
    for fname, items in sorted(by_name.items()):
        lots = {s["lot_key"] for s in items}
        if len(items) >= 2 and len({s["sha256"] for s in items}) > 1 and ("" in lots or len(lots) != len(items)):
            _tag_group(items, "same_name_diff_hash", f"同名文件 {fname} 内容哈希不同，请确认有效版本", groups)
    for items in by_lot.values():
        if len(items) >= 2 and len({s["sha256"] for s in items}) > 1:
            label = items[0]["lot_hint"] or "未指定标段"
            _tag_group(items, "multiple_tender_versions", f"{label} 存在多版招标文件，请确认唯一有效依据", groups)
    ambiguous_files = sorted(s["rel_path"] for s in sources if s["ambiguity"])
    lot_hints = sorted({s["lot_hint"] for s in sources if s["lot_hint"]})
    lot_groups = [{"lot_hint": lh, "files": sorted(s["rel_path"] for s in sources if s["lot_hint"] == lh), "tender_count": sum(1 for s in sources if s["lot_hint"] == lh and s["role_candidate"] == "tender" and s["size_bytes"] > 0)} for lh in lot_hints]
    anomalies = [{"code": g["code"], "severity": "warning", "target_id": g["files"][0], "evidence": g["reason"]} for g in groups]
    empty_files = sorted(s["rel_path"] for s in sources if s["size_bytes"] == 0)
    for ef in empty_files:
        anomalies.append({"code": "EMPTY_SOURCE_FILE", "severity": "warning", "target_id": ef, "evidence": f"0 字节空文件不可作为招标依据：{ef}"})
    tender_files = [s["rel_path"] for s in sources if s["role_candidate"] == "tender" and not s["ambiguity"] and s["size_bytes"] > 0]
    draft_files = [s["rel_path"] for s in sources if s["role_candidate"] == "draft_review"]
    next_actions: list[dict[str, Any]] = []
    if groups or empty_files:
        quality_gate = "warn"
        for g in groups:
            next_actions.append({"action": "confirm_intake_files", "code": g["code"], "files": g["files"], "command": "gaw --json tender intake --dir <确认后目录>",
                                 "reason": f"{g['reason']}；只需确认上述列出的歧义文件，其余无歧义文件无需重复确认"})
        if empty_files:
            next_actions.append({"action": "replace_empty_files", "files": empty_files, "command": "gaw --json tender intake --dir <替换空文件后目录>",
                                 "reason": "存在 0 字节空文件，不可作为招标依据，请重新提供非空有效文件后重扫"})
    elif not tender_files:
        quality_gate = "warn"
        anomalies.append({"code": "NO_TENDER_BASIS_CANDIDATE", "severity": "warning", "evidence": "未发现明确的招标文件角色候选"})
        next_actions.append({"action": "provide_tender_files", "command": "gaw --json tender intake --dir <招标目录>", "reason": "请放入招标文件或指定角色后再拆标；待审投标稿不可作招标依据"})
    else:
        quality_gate = "pass"
        next_actions.append({"action": "confirm_then_ingest", "files": tender_files, "command": "gaw --json tender ingest -p <PRJ> -l <LOT> --file <招标文件> --kind procurement --wait",
                             "reason": "文件角色与标段无歧义，经人工确认后可登记或拆标"})
    warnings = ([f"目录深度超过安全上限 {MAX_DEPTH} 层，已截断 {len(depth_truncated)} 个子目录（未读目录需分层处理）：{', '.join(depth_truncated[:5])}"] if depth_truncated else []) + ([f"有 {len(unreadable_dirs)} 个目录不可读或未扫描，请检查权限"] if unreadable_dirs else [])
    if warnings:
        quality_gate = "warn"
        anomalies.append({"code": "INTAKE_DEPTH_TRUNCATED" if depth_truncated else "INTAKE_DIR_UNREADABLE", "severity": "warning", "evidence": "；".join(warnings)})
    return {"dir": str(root), "read_only": True, "sources": sources, "lot_candidates": lot_hints,
            "lot_groups": lot_groups, "ambiguous_files": ambiguous_files, "ambiguity_groups": groups,
            "draft_review_files": draft_files, "unambiguous_tender_files": tender_files, "skipped_symlinks": skipped_symlinks,
            "warnings": warnings, "truncated_dirs": depth_truncated,
            "quality_gate": quality_gate, "anomalies": anomalies, "next_actions": next_actions}


intake_preview = scan_tender_directory
