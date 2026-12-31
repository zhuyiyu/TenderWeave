"""REQ-03 vendor product asset reuse, three-trace audit and project bindings."""
from __future__ import annotations

import hashlib
import os
import re
import zipfile
from pathlib import Path
from typing import Any
from uuid import uuid4

from core.errors import InvalidInputError, NotFoundError, ScopeDeniedError
from core.models import ActorContext, Scope
from core.services.workbench.repository import WorkbenchRepository, iso, json_dump, json_load
from core.storage.assets_db import (
    PROJECT_BOUND_ASSET_TYPES,
    AssetPoolRepository,
    normalize_name,
)
from core.storage.platform import windows_settings, windows_sqlite

MATERIAL_TO_ASSET_TYPE = {
    "brochure": {"brochure", "datasheet"},
    "test_report": {"test_report"},
    "qualification_cert": {"qualification_cert"},
    "solution_doc": {"generic_solution"},
    "other": {"other_public"},
}
VERDICTS = ("reusable", "clean_trace_then_reuse", "must_reissue", "missing_in_pool")
_FILE_STATUS_LABELS = {"missing": "原件缺失", "read_failed": "原件回读失败"}


def _model_norm(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).casefold()


def _date10(value: Any) -> str:
    text = str(value or "").strip()
    match = re.search(r"\d{4}-\d{2}-\d{2}", text)
    return match.group(0) if match else text[:10]


def _xml_text(xml: str) -> str:
    from html import unescape
    value = re.sub(r"</w:p>", "\n", xml)
    value = re.sub(r"<w:tab[^>]*/>", "\t", value)
    value = re.sub(
        r"<w:(?:br|lastRenderedPageBreak)[^>]*/>",
        lambda match: "\f" if ('w:type="page"' in match.group(0)
                                or "lastRenderedPageBreak" in match.group(0)) else "\n",
        value,
    )
    value = re.sub(r"<[^>]+>", "", value)
    return unescape(value)


def _extract_pages(data: bytes, filename: str = "") -> list[tuple[int, str]]:
    suffix = Path(filename).suffix.lower()
    pages: list[tuple[int, str]] = []
    if data.startswith(b"PK"):
        try:
            with zipfile.ZipFile(__import__("io").BytesIO(data)) as archive:
                names = archive.namelist()
                if "word/document.xml" in names:
                    raw = archive.read("word/document.xml").decode("utf-8", errors="ignore")
                    segments = _xml_text(raw).split("\f")
                    for index, segment in enumerate(segments or [" "]):
                        pages.append((index + 1, segment))
                    for name in names:
                        if name.startswith("word/header") and name.endswith(".xml"):
                            text = _xml_text(archive.read(name).decode("utf-8", errors="ignore")).strip()
                            if text and pages:
                                pages[0] = (pages[0][0], text + "\n" + pages[0][1])
                        elif name.startswith("word/footer") and name.endswith(".xml"):
                            text = _xml_text(archive.read(name).decode("utf-8", errors="ignore")).strip()
                            if text and pages:
                                pages[-1] = (pages[-1][0], pages[-1][1] + "\n" + text)
                else:
                    chunks: list[str] = []
                    for name in names:
                        if not name.endswith((".xml", ".rels")):
                            continue
                        if not (name.startswith("word/") or name.startswith("xl/") or name.startswith("ppt/")):
                            continue
                        raw = archive.read(name).decode("utf-8", errors="ignore")
                        chunks.append(re.sub(r"<[^>]+>", " ", raw))
                    pages.append((1, "\n".join(chunks)))
        except Exception:
            pages = []
    if not pages and (suffix == ".pdf" or data.startswith(b"%PDF")):
        try:
            from core.services.parsing.pdf_utils import PdfReader
            reader = PdfReader(__import__("io").BytesIO(data))
            pages = [(index + 1, page.extract_text() or "")
                     for index, page in enumerate(reader.pages)]
        except Exception:
            pages = []
    if not pages:
        pages = [(1, data.decode("utf-8", errors="ignore"))]
    return pages


def _extract_text(data: bytes, filename: str = "") -> str:
    return "\n".join(text for _page, text in _extract_pages(data, filename))


class AssetTraceScanner:
    """Scan public assets for project / bidder / third-party traces across pages."""

    _company_re = re.compile(
        r"[\u4e00-\u9fffA-Za-z0-9（）()·]{2,30}"
        r"(?:股份有限公司|有限责任公司|有限公司|集团|研究院|科技有限公司)")
    _confidential_re = re.compile(
        r"仅供.{1,30}(?:投标|使用)|版权归.{1,30}所有|机密|保密|投标人\s*[:：]")

    @staticmethod
    def _spot_for(page_no: int, line_index: int, line_total: int, line: str,
                  ratio: float = 0.0) -> str:
        if any(token in line for token in ("版权", "仅供", "保密", "机密", "页脚", "投标人")):
            return "footer"
        if any(token in line for token in ("页眉", "抬头")):
            return "header"
        if page_no == 1 and ratio < 0.15:
            return "cover"
        if line_index < 2:
            return "header"
        if line_index >= max(0, line_total - 2):
            return "footer"
        return "body"

    def scan_text(self, text: str, *, project_name: str = "", project_code: str = "",
                  bidder_name: str = "", current_bidder_name: str = "",
                  vendor_name: str = "", purchaser_name: str = "",
                  extra_terms: list[str] | None = None,
                  filename: str = "",
                  pages: list[tuple[int, str]] | None = None) -> dict[str, Any]:
        raw = str(text or "")
        page_entries = [(int(no), str(body or "")) for no, body in pages] if pages else [(1, raw)]
        if raw.strip():
            raw_for_length = raw
        else:
            raw_for_length = "\n".join(body for _no, body in page_entries)
        terms: list[tuple[str, str]] = []
        bidder = bidder_name or current_bidder_name
        for kind, value in (("project_name", project_name), ("project_code", project_code),
                            ("bidder_name", bidder)):
            value = str(value or "").strip()
            if len(value) >= 2:
                terms.append((kind, value))
        for extra in extra_terms or []:
            value = str(extra or "").strip()
            if len(value) >= 2:
                terms.append(("other", value))
        allowed = {re.sub(r"\s+", "", name).casefold()
                   for name in (vendor_name, bidder, purchaser_name, project_name)
                   if str(name or "").strip()}
        traces: list[dict[str, Any]] = []
        seen: set[tuple[str, str, int]] = set()
        for page_no, page_text in page_entries:
            page_compact = re.sub(r"\s+", "", page_text).casefold()
            lines = [line.strip() for line in page_text.splitlines() if line.strip()]
            for kind, term in terms:
                term_compact = re.sub(r"\s+", "", term).casefold()
                count = page_compact.count(term_compact) if term_compact else 0
                if count <= 0:
                    continue
                key = (kind, term.casefold(), page_no)
                if key in seen:
                    continue
                seen.add(key)
                idx = page_compact.find(term_compact)
                snippet = page_compact[max(0, idx - 24):idx + len(term_compact) + 24]
                raw_idx = page_text.casefold().find(term.casefold())
                ratio = raw_idx / max(1, len(page_text)) if raw_idx >= 0 else 0.0
                line_index = page_text[:raw_idx].count("\n") if raw_idx >= 0 else 0
                spot = self._spot_for(page_no, line_index, len(lines), term, ratio)
                traces.append({"type": kind, "term": term, "matched_text": term,
                               "count": count, "snippet": snippet, "spot": spot,
                               "page_no": page_no, "excerpt": snippet})
            for line_index, line in enumerate(lines):
                for match in self._company_re.finditer(line):
                    entity = match.group(0).strip()
                    entity_norm = re.sub(r"\s+", "", entity).casefold()
                    if not entity_norm:
                        continue
                    if any(entity_norm == item or entity_norm in item or item in entity_norm
                           for item in allowed if item):
                        continue
                    key = ("third_party_company", entity_norm, page_no)
                    if key in seen:
                        continue
                    seen.add(key)
                    ratio = line_index / max(1, len(lines))
                    spot = self._spot_for(page_no, line_index, len(lines), line, ratio)
                    traces.append({"type": "third_party_company", "term": entity,
                                   "matched_text": entity,
                                   "count": page_compact.count(entity_norm),
                                   "snippet": line[:160], "spot": spot,
                                   "page_no": page_no, "excerpt": line[:160]})
                for match in self._confidential_re.finditer(line):
                    phrase = match.group(0).strip()
                    key = ("confidentiality_statement", phrase.casefold(), page_no)
                    if key in seen:
                        continue
                    seen.add(key)
                    ratio = line_index / max(1, len(lines))
                    spot = self._spot_for(page_no, line_index, len(lines), line, ratio)
                    traces.append({"type": "confidentiality_statement", "term": phrase,
                                   "matched_text": phrase, "count": 1,
                                   "snippet": line[:160], "spot": spot,
                                   "page_no": page_no, "excerpt": line[:160]})
        return {"clean": not traces, "found": bool(traces),
                "trace_count": sum(int(t["count"]) for t in traces),
                "types_found": sorted({t["type"] for t in traces}), "traces": traces,
                "trace_findings": traces, "scanned_chars": len(raw_for_length),
                "pages_scanned": len(page_entries), "filename": filename}

    def scan_bytes(self, data: bytes, filename: str = "", **kwargs: Any) -> dict[str, Any]:
        pages = _extract_pages(data, filename)
        return self.scan_text("\n".join(text for _no, text in pages),
                              filename=filename, pages=pages, **kwargs)

    def scan_path(self, path: Path, **kwargs: Any) -> dict[str, Any]:
        return self.scan_bytes(path.read_bytes(), filename=path.name, **kwargs)

    def scan(self, target: Any, current_bidder_name: str = "", current_project_name: str = "",
             **kwargs: Any) -> dict[str, Any]:
        if isinstance(target, (bytes, bytearray)):
            return self.scan_bytes(bytes(target), bidder_name=current_bidder_name,
                                   project_name=current_project_name, **kwargs)
        path = Path(target)
        return self.scan_bytes(path.read_bytes(), filename=path.name,
                               bidder_name=current_bidder_name,
                               project_name=current_project_name, **kwargs)


def evaluate_reuse_verdict(asset: dict[str, Any] | None, requested_model: str = "",
                           bid_deadline_iso: str | None = None,
                           trace_status: str | None = None) -> dict[str, Any]:
    if asset is None:
        return {"reuse_verdict": "missing_in_pool", "validity_ok": False,
                "model_match_ok": False, "trace_status": "unscanned"}
    asset_type = str(asset.get("asset_type") or "")
    if asset_type in PROJECT_BOUND_ASSET_TYPES:
        return {"reuse_verdict": "must_reissue", "validity_ok": False,
                "model_match_ok": False, "trace_status": str(trace_status or asset.get("third_party_trace_status") or "unscanned")}
    model = str(asset.get("product_model") or "")
    covered = [str(item) for item in (asset.get("covered_models") or []) if str(item).strip()]
    requested = str(requested_model or "").strip()
    if requested:
        req_norm = _model_norm(requested)
        model_match = req_norm in {_model_norm(model), *{_model_norm(item) for item in covered}}
    else:
        model_match = bool(model.strip())
    valid_until = _date10(asset.get("valid_until"))
    deadline = _date10(bid_deadline_iso)
    validity_ok = True if not valid_until or not deadline else valid_until >= deadline
    trace = str(trace_status or asset.get("third_party_trace_status") or "unscanned")
    if not model_match or not validity_ok:
        verdict = "must_reissue"
    elif trace == "trace_found":
        verdict = "clean_trace_then_reuse"
    elif trace == "clean":
        verdict = "reusable"
    else:
        verdict = "clean_trace_then_reuse"
    return {"reuse_verdict": verdict, "validity_ok": validity_ok,
            "model_match_ok": model_match, "trace_status": trace}


def _apply_file_inspection(evaluation: dict[str, Any], inspection: dict[str, Any]) -> dict[str, Any]:
    file_status = str(inspection.get("file_status") or "ok")
    evaluation["file_status"] = file_status
    evaluation["trace_status"] = str(inspection.get("trace_status") or "unscanned")
    if file_status != "ok":
        evaluation["reuse_verdict"] = "missing_in_pool" if file_status == "missing" else "must_reissue"
        evaluation["validity_ok"] = False
        evaluation["model_match_ok"] = False
        evaluation["reuse_blocked"] = True
        evaluation["error"] = str(inspection.get("error") or "公共资产原件不可用")
    return evaluation


def _trace_findings(trace_scan: dict[str, Any]) -> list[Any]:
    findings = trace_scan.get("traces") or trace_scan.get("trace_findings") or []
    return findings if isinstance(findings, list) else []


def _action_required(verdict: str, asset: dict[str, Any] | None, evaluation: dict[str, Any],
                     findings: list[Any], *, requested_model: str = "",
                     bid_deadline: str | None = None) -> str:
    asset = asset or {}
    file_status = str(evaluation.get("file_status") or "")
    if file_status == "missing":
        return "公共资产原件缺失，禁止复用，须向原厂重新索取原件"
    if file_status == "read_failed":
        return "公共资产原件回读失败，禁止复用，须修复或重新出具原件"
    spot_zh = {"cover": "封面", "header": "页眉", "footer": "页脚", "body": "正文"}
    if verdict == "reusable":
        return "可复用，无需处理"
    if verdict == "clean_trace_then_reuse":
        first = next((item for item in findings if isinstance(item, dict)), None)
        if first:
            page = int(first.get("page_no") or 1)
            spot = spot_zh.get(str(first.get("spot") or ""), str(first.get("spot") or "正文"))
            if str(first.get("type") or "") == "third_party_company":
                return f"清理第{page}页{spot}第三方公司名称后可复用"
            return f"清理第{page}页{spot}敏感痕迹后可复用"
        return "清理第三方痕迹后可复用"
    if verdict == "must_reissue":
        asset_type = str(asset.get("asset_type") or "")
        if asset_type in PROJECT_BOUND_ASSET_TYPES:
            return "项目专属材料须以当前投标主体重新出具"
        if not evaluation.get("validity_ok", True):
            valid_until = _date10(asset.get("valid_until"))
            deadline = _date10(bid_deadline)
            if valid_until and deadline:
                return f"材料有效期至{valid_until}，早于投标截止日{deadline}，须重新出具"
            return "材料有效期不满足要求，须重新出具"
        if not evaluation.get("model_match_ok", True):
            if requested_model:
                return f"材料型号与投标型号 {requested_model} 不匹配，须重新出具"
            return "材料型号不匹配，须重新出具"
        return "须重新出具"
    return "公共池缺失，须向原厂补充提供该材料"


class AssetService:
    def __init__(self, core: Any) -> None:
        self.core = core
        self.repo = WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))
        self.pool = AssetPoolRepository(core.projects_root)
        self.scanner = AssetTraceScanner()

    # ---------------------------------------------------------------- file store
    def _files_dir(self, *, create: bool = False) -> Path:
        base = self.pool.directory
        files = base / "files"
        if create:
            files.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(files, 0o700)
        return files

    def _store_file(self, data: bytes, filename: str) -> str:
        safe_name = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", Path(filename).name)[:120] or "asset.bin"
        if windows_sqlite.is_windows():
            safe_name = safe_name.rstrip(" .") or "asset.bin"
            target = f"{uuid4().hex[:12]}-{safe_name}"
            with windows_settings.private_dir(
                self.pool.directory, create=True, directory_name="files", label="资产文件"
            ) as directory:
                guard = directory.create_new_file(target)
                try:
                    guard.write(data)
                    guard.flush()
                finally:
                    guard.close()
            return f"files/{target}"
        files = self._files_dir(create=True)
        target = f"{uuid4().hex[:12]}-{safe_name}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(files / target, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            try:
                os.chmod(files / target, 0o600)
            except OSError:
                pass
        return f"files/{target}"

    def _resolve_file(self, asset: dict[str, Any]) -> Path:
        raw = str(asset.get("file_path") or "")
        path = Path(raw)
        if path.is_absolute():
            return path
        return self.pool.directory / path

    def _read_asset_file(self, asset: dict[str, Any]) -> tuple[bytes, str]:
        raw = str(asset.get("file_path") or "")
        path = self._resolve_file(asset)
        if not windows_sqlite.is_windows():
            return path.read_bytes(), path.name
        raw_path = Path(raw)
        if raw and not raw_path.is_absolute():
            parts = raw_path.parts
            if len(parts) != 2 or parts[0] != "files":
                raise ScopeDeniedError("资产文件路径不在受控目录内", field="file_path")
            with windows_settings.private_dir(
                self.pool.directory, create=False, directory_name="files", label="资产文件"
            ) as directory:
                return directory.read_file(parts[1]), parts[1]
        return windows_settings.read_private_file(path, label="资产文件"), path.name

    # ---------------------------------------------------------------- operations
    def add(self, *, vendor_name: str, product_model: str, asset_type: str, title: str,
            file_path: Path | str | None = None, file_bytes: bytes | None = None,
            filename: str | None = None, valid_from: str | None = None,
            valid_until: str | None = None, covered_models: list[str] | None = None,
            verified_specs: dict[str, Any] | None = None, source_project_id: str | None = None,
            created_by: str = "system", scan_terms: dict[str, Any] | None = None,
            scan_traces: bool = True, org_id: str = "default") -> dict[str, Any]:
        if str(asset_type) in PROJECT_BOUND_ASSET_TYPES:
            raise InvalidInputError(
                "项目绑定类材料（授权函/承诺函/项目专属声明）不得写入公共资产池",
                code="ASSET_TYPE_PROJECT_BOUND_FORBIDDEN", field="asset_type")
        if file_bytes is None:
            if file_path is None:
                raise InvalidInputError("必须提供资产文件", field="file")
            path = Path(file_path)
            if not path.is_file() or path.is_symlink():
                raise InvalidInputError("资产文件不存在或为符号链接", field="file")
            file_bytes = path.read_bytes()
            filename = filename or path.name
        filename = filename or "asset.bin"
        self.pool.initialize()
        sha = hashlib.sha256(file_bytes).hexdigest()
        stored = self._store_file(file_bytes, filename)
        terms = dict(scan_terms or {})
        terms.setdefault("vendor_name", vendor_name)
        if scan_traces:
            trace_scan = self.scanner.scan_bytes(file_bytes, filename=filename, **terms)
            trace_status = "clean" if trace_scan.get("clean") else "trace_found"
        else:
            trace_scan = {}
            trace_status = "unscanned"
        record = {
            "vendor_name": vendor_name, "product_model": product_model, "asset_type": asset_type,
            "title": title, "file_path": stored, "file_sha256": sha, "file_size": len(file_bytes),
            "valid_from": valid_from, "valid_until": valid_until,
            "covered_models": covered_models or [product_model], "verified_specs": verified_specs or {},
            "trace_scan": trace_scan, "third_party_trace_status": trace_status,
            "source_project_id": source_project_id, "created_by": created_by,
            "org_id": str(org_id or "default"),
        }
        try:
            return self.pool.add_asset(record)
        except Exception as exc:
            if "UNIQUE" in str(exc).upper():
                for item in self.pool.list_assets(vendor=vendor_name, model=product_model, asset_type=asset_type):
                    if str(item.get("file_sha256")) == sha:
                        return item
            raise

    def add_asset(self, **kwargs: Any) -> dict[str, Any]:
        return self.add(**kwargs)

    def _pool_db_present(self) -> bool:
        return self.pool.db_path.is_file() and not self.pool.db_path.is_symlink()

    def list(self, **filters: Any) -> list[dict[str, Any]]:
        if not self._pool_db_present():
            return []
        self.pool.initialize()
        return self.pool.list_assets(**filters)

    def list_assets(self, **filters: Any) -> list[dict[str, Any]]:
        return self.list(**filters)

    def get(self, asset_id: str, *, org_id: str | None = None) -> dict[str, Any] | None:
        if not self._pool_db_present():
            return None
        try:
            self.pool.initialize()
            return self.pool.get_asset(asset_id, org_id=org_id)
        except Exception:
            return None

    def _project_terms(self, conn: Any, scope: Scope, *, bidder_override: str = "") -> dict[str, str]:
        project_name = ""
        project_code = scope.project_id
        bidder = bidder_override
        try:
            row = conn.execute("SELECT name FROM projects WHERE project_id=?", (scope.project_id,)).fetchone()
            if row is not None:
                project_name = str(row["name"] or "")
        except Exception:
            project_name = ""
        try:
            row = conn.execute(
                "SELECT bidder_name FROM project_bidder_profiles WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id)).fetchone()
            if row is not None and row["bidder_name"]:
                bidder = str(row["bidder_name"])
        except Exception:
            pass
        return {"project_name": project_name, "project_code": str(project_code or ""),
                "bidder_name": bidder}

    def _deadline(self, conn: Any, scope: Scope) -> str | None:
        try:
            row = conn.execute(
                "SELECT bid_deadline_iso FROM project_bidder_profiles WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id)).fetchone()
            if row is not None and row["bid_deadline_iso"]:
                return str(row["bid_deadline_iso"])
        except Exception:
            pass
        return None

    def bind(self, scope: Scope, actor: ActorContext, *, asset_id: str,
             product_group: str = "", vendor_id: str | None = None,
             vendor_name: str = "", product_model: str = "", bid_deadline: str | None = None,
             notes: str = "", target_asset_id: str | None = None) -> dict[str, Any]:
        aid = str(target_asset_id or asset_id or "").strip()
        if not aid:
            raise InvalidInputError("缺少 asset_id", field="asset_id")
        self.pool.initialize()
        asset = self.pool.get_asset(aid)
        with self.repo.transaction(scope, actor) as (_p, conn, _r):
            terms = self._project_terms(conn, scope)
            deadline = bid_deadline or self._deadline(conn, scope)
            model = product_model or (str(asset.get("product_model") or "") if asset else "")
            inspection = self._inspect_asset_file(asset, terms)
            evaluation = _apply_file_inspection(
                evaluate_reuse_verdict(asset, model, deadline, inspection["trace_status"]), inspection
            )
            binding_id = f"BND-{uuid4().hex[:12]}"
            existing = conn.execute(
                "SELECT binding_id FROM project_asset_bindings WHERE project_id=? AND lot_id=? "
                "AND asset_id=? AND product_group=?",
                (scope.project_id, scope.lot_id, aid, product_group or ""),
            ).fetchone()
            if existing is not None:
                binding_id = str(existing["binding_id"])
            now = iso()
            conn.execute(
                """INSERT INTO project_asset_bindings(
                       project_id,lot_id,binding_id,asset_id,vendor_id,vendor_name,product_model,
                       asset_type,product_group,reuse_verdict,validity_ok,model_match_ok,
                       trace_audit_json,bound_by,bound_at,notes)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(project_id,lot_id,binding_id) DO UPDATE SET
                       vendor_id=excluded.vendor_id,vendor_name=excluded.vendor_name,
                       product_model=excluded.product_model,asset_type=excluded.asset_type,
                       product_group=excluded.product_group,reuse_verdict=excluded.reuse_verdict,
                       validity_ok=excluded.validity_ok,model_match_ok=excluded.model_match_ok,
                       trace_audit_json=excluded.trace_audit_json,bound_by=excluded.bound_by,
                       bound_at=excluded.bound_at,notes=excluded.notes""",
                (scope.project_id, scope.lot_id, binding_id, aid, vendor_id,
                 vendor_name or (str(asset.get("vendor_name") or "") if asset else ""),
                 model, str(asset.get("asset_type") or "") if asset else "", product_group or "",
                 evaluation["reuse_verdict"], 1 if evaluation["validity_ok"] else 0,
                 1 if evaluation["model_match_ok"] else 0,
                 json_dump({"trace_status": evaluation["trace_status"],
                            "file_status": inspection["file_status"],
                            "trace_scan": inspection["trace_scan"],
                            "evaluation": evaluation}), actor.operator, now, notes or ""),
            )
            row = conn.execute(
                "SELECT * FROM project_asset_bindings WHERE project_id=? AND lot_id=? AND binding_id=?",
                (scope.project_id, scope.lot_id, binding_id)).fetchone()
            result = dict(row)
            result["validity_ok"] = bool(result["validity_ok"])
            result["model_match_ok"] = bool(result["model_match_ok"])
            result["trace_audit"] = json_load(result.pop("trace_audit_json", "{}"), {})
            result["asset_title"] = asset.get("title") if asset else None
            result["trace_status"] = evaluation["trace_status"]
            result["file_status"] = evaluation["file_status"]
            result["action_required"] = _action_required(
                str(evaluation["reuse_verdict"]), asset, evaluation,
                _trace_findings(inspection["trace_scan"]),
                requested_model=model, bid_deadline=deadline)
            if evaluation["file_status"] != "ok":
                result["reuse_blocked"] = True
            return result

    def _inspect_asset_file(self, asset: dict[str, Any] | None, terms: dict[str, str]) -> dict[str, Any]:
        if asset is None:
            error = "公共资产记录或原件不存在"
            return {"file_status": "missing", "trace_status": "unscanned",
                    "trace_scan": {"file_status": "missing", "error": error}, "error": error}
        try:
            raw, name = self._read_asset_file(asset)
            trace_scan = self.scanner.scan_bytes(
                raw, filename=name, vendor_name=str(asset.get("vendor_name") or ""), **terms)
        except (FileNotFoundError, NotADirectoryError):
            file_status, error = "missing", "公共资产原件缺失"
        except Exception as exc:
            file_status, error = "read_failed", f"公共资产原件回读失败（{type(exc).__name__}）"
        else:
            trace_status = "clean" if trace_scan.get("clean") else "trace_found"
            self.pool.update_trace(str(asset["asset_id"]), trace_status, trace_scan)
            asset["third_party_trace_status"] = trace_status
            asset["trace_scan"] = trace_scan
            return {"file_status": "ok", "trace_status": trace_status, "trace_scan": trace_scan}
        trace_status = "unscanned"
        failure_scan = {"file_status": file_status, "error": error}
        self.pool.update_trace(str(asset["asset_id"]), trace_status, failure_scan)
        asset["third_party_trace_status"] = trace_status
        asset["trace_scan"] = failure_scan
        return {"file_status": file_status, "trace_status": trace_status,
                "trace_scan": failure_scan, "error": error}

    def bind_asset(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.bind(scope, actor, **kwargs)

    def audit_reuse(self, scope: Scope, actor: ActorContext, *,
                    from_bid_file: Path | str | None = None,
                    bid_deadline: str | None = None,
                    vendor_id: str | None = None,
                    bidder_name: str | None = None,
                    org_id: str | None = None) -> dict[str, Any]:
        self.pool.initialize()
        bid_file_terms: dict[str, str] = {}
        bid_file_text = ""
        if from_bid_file:
            path = Path(from_bid_file)
            if not path.is_file():
                raise NotFoundError("指定标书文件不存在", field="from_bid_file")
            bid_file_text = _extract_text(path.read_bytes(), path.name)
            def _grab(patterns: list[str]) -> str:
                for pattern in patterns:
                    match = re.search(pattern, bid_file_text)
                    if match:
                        return str(match.group(1)).strip()[:120]
                return ""
            bid_file_terms = {
                "project_name": _grab([r"项目名称\s*[:：]\s*([^\n\r，,；;]{2,80})"]),
                "project_code": _grab([r"(?:项目编号|招标编号|采购编号)\s*[:：]\s*([A-Za-z0-9\-_/]{2,60})"]),
                "bidder_name": _grab([r"(?:投标人|供应商|投标单位|公司名称)\s*[:：]\s*([^\n\r，,；;]{2,80})"]),
            }
        verdict_labels = {
            "reusable": "可复用",
            "clean_trace_then_reuse": "清痕迹后复用（部分可复用）",
            "must_reissue": "必须重开",
            "missing_in_pool": "公共池缺失须补",
        }
        with self.repo.transaction(scope, actor) as (_p, conn, _r):
            terms = self._project_terms(conn, scope,
                                        bidder_override=bidder_name or bid_file_terms.get("bidder_name", ""))
            if bidder_name:
                terms["bidder_name"] = bidder_name
            for key in ("project_name", "project_code", "bidder_name"):
                if bid_file_terms.get(key) and not (key == "bidder_name" and bidder_name):
                    terms[key] = bid_file_terms[key]
            deadline = bid_deadline or self._deadline(conn, scope)
            req_text = ""
            try:
                req_text = "\n".join(
                    " ".join(str(item[key] or "") for key in ("title", "source_quote", "clause_label"))
                    for item in conn.execute(
                        "SELECT title,source_quote,clause_label FROM v11_requirements "
                        "WHERE project_id=? AND lot_id=? AND is_current=1",
                        (scope.project_id, scope.lot_id)).fetchall())
            except Exception:
                req_text = ""
            combined_text = f"{req_text}\n{bid_file_text}"
            model_tokens = {token.casefold() for token in re.findall(
                r"[A-Za-z]{1,6}\d{2,}[A-Za-z0-9-]*", combined_text)}
            bindings = [dict(row) for row in conn.execute(
                "SELECT * FROM project_asset_bindings WHERE project_id=? AND lot_id=? ORDER BY bound_at, binding_id",
                (scope.project_id, scope.lot_id)).fetchall()]
            if vendor_id:
                bindings = [row for row in bindings if str(row.get("vendor_id") or "") == vendor_id]
            counts = {verdict: 0 for verdict in VERDICTS}
            items: list[dict[str, Any]] = []
            now = iso()

            def _item_from(asset: dict[str, Any] | None, *, binding: dict[str, Any] | None = None,
                           trace_scan: dict[str, Any] | None = None,
                           evaluation: dict[str, Any] | None = None,
                           product_group: str = "", requested_model: str = "") -> dict[str, Any]:
                binding = binding or {}
                asset = asset or {}
                trace_scan = trace_scan or {}
                evaluation = evaluation or {}
                verdict = str(evaluation.get("reuse_verdict") or "missing_in_pool")
                file_status = str(evaluation.get("file_status") or "ok")
                findings = _trace_findings(trace_scan)
                return {
                    "binding_id": binding.get("binding_id"),
                    "asset_id": asset.get("asset_id") or binding.get("asset_id"),
                    "vendor_name": asset.get("vendor_name") or binding.get("vendor_name") or "",
                    "product_model": asset.get("product_model") or binding.get("product_model") or requested_model,
                    "asset_type": asset.get("asset_type") or binding.get("asset_type") or "",
                    "product_group": product_group or binding.get("product_group") or "",
                    "reuse_verdict": verdict,
                    "verdict_label": _FILE_STATUS_LABELS.get(file_status, verdict_labels.get(verdict, verdict)),
                    "validity_ok": bool(evaluation.get("validity_ok")),
                    "valid_until": asset.get("valid_until"),
                    "model_match_ok": bool(evaluation.get("model_match_ok")),
                    "trace_status": evaluation.get("trace_status") or "unscanned",
                    "file_status": file_status,
                    "trace_findings": findings,
                    "trace_audit": {"trace_status": evaluation.get("trace_status") or "unscanned",
                                    "file_status": file_status, "trace_scan": trace_scan},
                    "action_required": _action_required(
                        verdict, asset, evaluation, findings,
                        requested_model=requested_model, bid_deadline=deadline),
                }

            if bindings:
                for binding in bindings:
                    asset = self.pool.get_asset(str(binding["asset_id"]))
                    inspection = self._inspect_asset_file(asset, terms)
                    trace_scan = inspection["trace_scan"]
                    requested = str(binding.get("product_model") or "")
                    evaluation = _apply_file_inspection(
                        evaluate_reuse_verdict(asset, requested, deadline, inspection["trace_status"]), inspection
                    )
                    if (evaluation["file_status"] == "ok" and asset is not None
                            and requested and not evaluation["model_match_ok"]):
                        evaluation["reuse_verdict"] = "must_reissue"
                    counts[evaluation["reuse_verdict"]] += 1
                    conn.execute(
                        "UPDATE project_asset_bindings SET reuse_verdict=?,validity_ok=?,model_match_ok=?,"
                        "trace_audit_json=?,bound_at=? WHERE project_id=? AND lot_id=? AND binding_id=?",
                        (evaluation["reuse_verdict"], 1 if evaluation["validity_ok"] else 0,
                         1 if evaluation["model_match_ok"] else 0,
                         json_dump({"trace_status": evaluation["trace_status"], "file_status": evaluation["file_status"],
                                    "trace_scan": trace_scan, "evaluation": evaluation}), now,
                         scope.project_id, scope.lot_id, binding["binding_id"]),
                    )
                    items.append(_item_from(asset, binding=binding, trace_scan=trace_scan,
                                            evaluation=evaluation, requested_model=requested))
            else:
                assets = self.pool.list_assets(org_id=org_id)
                if vendor_id:
                    assets = [item for item in assets if str(item.get("vendor_id") or "") == vendor_id]
                pool_models_by_vendor: dict[str, set[str]] = {}
                for asset in assets:
                    vnorm = normalize_name(str(asset.get("vendor_name") or ""))
                    models = {_model_norm(asset.get("product_model"))} | {
                        _model_norm(m) for m in (asset.get("covered_models") or [])}
                    pool_models_by_vendor.setdefault(vnorm, set()).update(models)
                for asset in assets:
                    inspection = self._inspect_asset_file(asset, terms)
                    trace_scan = inspection["trace_scan"]
                    evaluation = _apply_file_inspection(
                        evaluate_reuse_verdict(asset, "", deadline, inspection["trace_status"]), inspection
                    )
                    vendor = str(asset.get("vendor_name") or "")
                    model = str(asset.get("product_model") or "")
                    covered = [str(x) for x in (asset.get("covered_models") or []) if str(x).strip()]
                    vendor_present = bool(vendor and vendor in combined_text)
                    model_present = any(m and m.casefold() in combined_text.casefold()
                                        for m in [model, *covered])
                    if evaluation["file_status"] == "ok" and vendor_present and model_tokens and not model_present:
                        evaluation["model_match_ok"] = False
                        evaluation["reuse_verdict"] = "must_reissue"
                    counts[evaluation["reuse_verdict"]] += 1
                    items.append(_item_from(asset, trace_scan=trace_scan, evaluation=evaluation))
                # Add requirement-derived missing_in_pool entries for known vendors/models absent from pool.
                if req_text:
                    seen_missing: set[tuple[str, str]] = set()
                    for vnorm, models in pool_models_by_vendor.items():
                        vendor_display = next((str(a.get("vendor_name") or "") for a in assets
                                               if normalize_name(str(a.get("vendor_name") or "")) == vnorm), "")
                        if not vendor_display or vendor_display not in req_text:
                            continue
                        for token in re.findall(r"[A-Za-z]{1,6}\d{2,}[A-Za-z0-9-]*", req_text):
                            if _model_norm(token) in models:
                                continue
                            key = (vnorm, _model_norm(token))
                            if key in seen_missing:
                                continue
                            seen_missing.add(key)
                            counts["missing_in_pool"] += 1
                            items.append({
                                "binding_id": None, "asset_id": None, "vendor_name": vendor_display,
                                "product_model": token, "asset_type": "", "product_group": "",
                                "reuse_verdict": "missing_in_pool",
                                "verdict_label": verdict_labels["missing_in_pool"],
                                "validity_ok": False, "valid_until": None, "model_match_ok": False,
                                "trace_status": "unscanned", "trace_findings": [], "trace_audit": {},
                                "action_required": _action_required(
                                    "missing_in_pool", {}, {}, [], requested_model=token,
                                    bid_deadline=deadline),
                            })
            return {
                "project_id": scope.project_id, "lot_id": scope.lot_id,
                "bidder_name": terms.get("bidder_name", ""), "bid_deadline": deadline,
                "summary": counts, "counts": counts, "total": len(items),
                "items": items, "from_bid_file": bool(from_bid_file),
                "project_terms": terms,
            }

    def reusable_assets_for(self, scope: Scope, actor: ActorContext, *,
                            vendor_id: str | None = None,
                            product_group: str | None = None) -> list[dict[str, Any]]:
        with self.repo.open(scope, actor) as (_p, conn, _r):
            rows = [dict(row) for row in conn.execute(
                "SELECT * FROM project_asset_bindings WHERE project_id=? AND lot_id=? "
                "AND reuse_verdict='reusable' ORDER BY bound_at", (scope.project_id, scope.lot_id)).fetchall()]
        results = []
        for row in rows:
            if vendor_id and str(row.get("vendor_id") or "") not in {vendor_id, ""}:
                continue
            if product_group and str(row.get("product_group") or "") not in {product_group, ""}:
                continue
            asset = self.pool.get_asset(str(row["asset_id"]))
            if asset:
                results.append({**row, "asset": asset})
        return results

AssetPoolService = AssetService
