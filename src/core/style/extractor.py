"""Offline four-stage style distillation pipeline (Wave 3 REQ-05).

Stages
------
1. **Pairing** — pair tender inputs with gold references and company drafts
   with final references inside the external corpus root.
2. **Distillation** — compute deterministic ``CaseStyleSignals`` per case and
   abstract them across industries through a real model call.  The call is
   injected by the CLI (``WorkbenchLLMClient``) so every invocation is logged in
   ``llm_invocation_logs``; no template or regex may masquerade as the model.
3. **Emission** — render the six-dimension distillation report and the modular
   versioned prompt pack, pinning every digest in ``manifest.json``.
4. **Pre-write gate** — every buffer passes ``DesensitizationScanner`` before it
   touches disk; one targeted model redaction retry is allowed, then the run
   aborts with ``DESENSITIZATION_VIOLATION``.

The corpus root is strictly read-only: this module only ever opens source files
for reading and never writes inside it.
"""

from __future__ import annotations

import difflib
import hashlib
import html
import json
import re
import shutil
import subprocess
import tempfile
import zipfile
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from core.security.desensitize import (
    DesensitizationScanner,
    DesensitizationViolation,
    DesensitizeReport,
    scanner_for_corpus,
)

BANNED_MODEL_RE = re.compile(r"deepseek[-_ ]?v4[-_ ]?pro", re.I)
DEFAULT_MODEL_LABEL = "deepseek-v4.1-flash"
MAX_SOURCE_BYTES = 600 * 1024 * 1024

SEGMENT_TENDER = "01-tender-and-addendum"
SEGMENT_VENDOR = "02-vendor-materials"
SEGMENT_DRAFT = "03-company-drafts-and-refs"
SEGMENT_ASSEMBLY = "04-commercial-and-assembly"
SEGMENT_GOLD = "05-gold-reference"

PAIR_KINDS: tuple[str, ...] = (
    "tender_outline",
    "tender_deviation",
    "tender_standard_prose",
    "tender_clause_response",
    "tender_commercial",
    "draft_to_final",
)

FORBIDDEN_PHRASES: tuple[str, ...] = (
    "我方将", "我们将", "我方承诺", "确保", "零故障", "完全满足", "百分之百",
    "大约", "左右", "尽量", "酌情", "基本满足",
)
T_PLUS_N_RE = re.compile(r"(?<![A-Za-z0-9_])T\s*\+\s*\d+(?:\.\d+)?\s*(?:天|日|工作日|个月|月|周)")
_ORG_MASK_RE = re.compile(
    r"[\u4e00-\u9fffA-Za-z0-9（）()·]{2,50}?(?:有限责任公司|股份有限公司|有限公司|集团公司|集团|公司|"
    r"研究院|设计院|医院|银行|大学|学院|中心|委员会|局|厅|院)"
)
CLAUSE_MARKER_RE = re.compile(
    r"(?m)^\s*(?:\d+(?:\.\d+)*|[一二三四五六七八九十]+[、.]|第[一二三四五六七八九十百]+条)")
SENTENCE_SPLIT_RE = re.compile(r"[。！？；!?;]\s*|\n+")
PARAGRAPH_SPLIT_RE = re.compile(r"\n+")
_READABLE_SUFFIXES = {
    ".md", ".txt", ".docx", ".docm", ".doc", ".pdf", ".xlsx", ".xls", ".wps", ".rtf",
}
_MAX_LIBREOFFICE_BYTES = 160 * 1024 * 1024


class StyleExtractionError(RuntimeError):
    """Deterministic failure for the style pipeline (CLI maps the code)."""

    code = "STYLE_EXTRACTION_FAILED"

    def __init__(self, message: str, *, code: str | None = None,
                 details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code
        self.message = message
        self.details = details or {}


class BannedModelError(StyleExtractionError):
    code = "BANNED_MODEL"


class StyleEmissionBlocked(StyleExtractionError):
    code = "DESENSITIZATION_VIOLATION"

    def __init__(self, report: DesensitizeReport) -> None:
        super().__init__("脱敏扫描未通过，已拒绝落盘", code="DESENSITIZATION_VIOLATION",
                         details={"findings": len(report.findings)})
        self.report = report


def assert_model_allowed(model_id: str | None) -> str:
    """Reject the banned ``deepseek-v4-pro`` family before any call is made."""
    value = str(model_id or "").strip()
    if not value:
        raise BannedModelError("未配置风格提炼模型", code="MODEL_NOT_CONFIGURED")
    if BANNED_MODEL_RE.search(value):
        raise BannedModelError("严禁使用 deepseek-v4-pro 系模型", code="BANNED_MODEL",
                               details={"model_id": value})
    return value


@dataclass(frozen=True)
class StylePair:
    case_id: str
    kind: str
    source: Path
    reference: Path

    def to_dict(self) -> dict[str, Any]:
        return {"case_id": self.case_id, "kind": self.kind,
                "source": self.source.name, "reference": self.reference.name}


@dataclass
class CaseStyleSignals:
    case_id: str
    pairs: int = 0
    documents: int = 0
    skipped: int = 0
    avg_sentence_len: float = 0.0
    avg_paragraph_len: float = 0.0
    clause_marker_coverage: float = 0.0
    t_plus_n_anchors: int = 0
    forbidden_phrases: dict[str, int] = field(default_factory=dict)
    revision_hunks: int = 0
    revision_ratio: float = 0.0
    excerpts: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id, "pairs": self.pairs, "documents": self.documents,
            "skipped": self.skipped,
            "avg_sentence_len": round(self.avg_sentence_len, 2),
            "avg_paragraph_len": round(self.avg_paragraph_len, 2),
            "clause_marker_coverage": round(self.clause_marker_coverage, 4),
            "t_plus_n_anchors": self.t_plus_n_anchors,
            "forbidden_phrases": dict(sorted(self.forbidden_phrases.items())),
            "revision_hunks": self.revision_hunks,
            "revision_ratio": round(self.revision_ratio, 4),
            "excerpts": list(self.excerpts),
        }


@dataclass
class StyleAbstraction:
    methodology: list[str] = field(default_factory=list)
    skeleton: list[str] = field(default_factory=list)
    sentence_redlines: list[str] = field(default_factory=list)
    placeholders: list[str] = field(default_factory=list)
    model_id: str = ""
    log_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"methodology": list(self.methodology), "skeleton": list(self.skeleton),
                "sentence_redlines": list(self.sentence_redlines),
                "placeholders": list(self.placeholders),
                "model_id": self.model_id, "log_ids": list(self.log_ids)}


class StyleLLM(Protocol):
    """Injected real model adapter (one JSON abstraction call per run)."""

    model_id: str

    def distil(self, system: str, user: str) -> tuple[dict[str, Any], str | None]:
        """Return ``(abstraction_payload, log_id)`` from a real logged call."""
        ...


@dataclass(frozen=True)
class StyleExtractionResult:
    pairs: list[StylePair]
    signals: list[CaseStyleSignals]
    abstraction: StyleAbstraction | None
    report: str
    denylist_loaded: bool
    style_version: str

    def summary(self) -> dict[str, Any]:
        return {
            "cases": [item.case_id for item in self.signals],
            "pairs": len(self.pairs),
            "pair_kinds": dict(sorted(Counter(pair.kind for pair in self.pairs).items())),
            "denylist_loaded": self.denylist_loaded,
            "style_version": self.style_version,
            "model": self.abstraction.model_id if self.abstraction else None,
            "log_ids": list(self.abstraction.log_ids) if self.abstraction else [],
        }


def _docx_zip_text(path: Path, max_chars: int) -> str:
    """Bounded extraction for very large DOCX/DOCM files."""
    try:
        with zipfile.ZipFile(path) as archive, archive.open("word/document.xml") as handle:
            raw = handle.read(min(max_chars * 8, 8 * 1024 * 1024))
        raw = re.sub(rb"<w:p[ >]", b"\n<w:p ", raw)
        text = re.sub(rb"<[^>]+>", b" ", raw).decode("utf-8", errors="ignore")
        return html.unescape(re.sub(r"\s+", " ", text)).strip()[:max_chars]
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return ""


def _xlsx_text(path: Path, max_chars: int) -> str:
    try:
        import openpyxl

        workbook = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        chunks: list[str] = []
        try:
            for sheet in workbook.worksheets[:4]:
                for row in sheet.iter_rows(min_row=1, max_row=400, values_only=True):
                    cells = [str(value).strip() for value in row if value is not None and str(value).strip()]
                    if cells:
                        chunks.append(" | ".join(cells))
                    if sum(len(item) for item in chunks) >= max_chars:
                        break
                if sum(len(item) for item in chunks) >= max_chars:
                    break
        finally:
            workbook.close()
        return "\n".join(chunks)[:max_chars]
    except Exception:
        return ""


def _pdf_text(path: Path, max_chars: int) -> str:
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        chunks: list[str] = []
        for page in reader.pages[:24]:
            chunks.append(page.extract_text() or "")
            if sum(len(item) for item in chunks) >= max_chars:
                break
        return "\n".join(chunks)[:max_chars]
    except Exception:
        return ""


def _libreoffice_text(path: Path, max_chars: int) -> str:
    if path.stat().st_size > _MAX_LIBREOFFICE_BYTES:
        return ""
    executable = shutil.which("soffice") or shutil.which("libreoffice")
    if not executable:
        return ""
    with tempfile.TemporaryDirectory(prefix="gaw-style-") as directory:
        try:
            subprocess.run(
                [executable, "--headless", "--convert-to", "txt:Text", "--outdir", directory,
                 str(path)],
                check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        target = Path(directory) / f"{path.stem}.txt"
        if not target.is_file():
            return ""
        try:
            return target.read_text(encoding="utf-8", errors="replace")[:max_chars]
        except OSError:
            return ""


def _read_text(path: Path, *, max_chars: int = 600_000) -> str | None:
    """Read a corpus document as plain text with bounded, no-write parsing."""
    suffix = path.suffix.lower()
    try:
        if path.stat().st_size > MAX_SOURCE_BYTES:
            return None
        if suffix in {".md", ".txt"}:
            return path.read_text(encoding="utf-8", errors="replace")[:max_chars]
        if suffix in {".docx", ".docm"}:
            if path.stat().st_size > 80 * 1024 * 1024:
                text = _docx_zip_text(path, max_chars)
                if text:
                    return text
            import docx

            document = docx.Document(str(path))
            chunks = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
            for table in document.tables:
                for row in table.rows:
                    cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                    if cells:
                        chunks.append(" | ".join(cells))
            return "\n".join(chunks)[:max_chars]
        if suffix == ".pdf":
            return _pdf_text(path, max_chars)
        if suffix == ".xlsx":
            return _xlsx_text(path, max_chars)
        if suffix in {".doc", ".xls", ".wps", ".rtf"}:
            return _libreoffice_text(path, max_chars)
    except Exception:
        return None
    return None


def _case_id(slug_dir: Path) -> str:
    manifest = slug_dir / "MANIFEST.json"
    if manifest.is_file():
        try:
            payload = json.loads(manifest.read_text(encoding="utf-8"))
            case_id = str(payload.get("case_id") or "").strip()
            if case_id:
                return case_id
        except (OSError, ValueError):
            pass
    return slug_dir.name.split("-", 1)[0] or slug_dir.name


def _infer_kind(name: str) -> str:
    lowered = name.casefold()
    for token, kind in (("deviation", "tender_deviation"), ("clause", "tender_clause_response"),
                        ("outline", "tender_outline"), ("commercial", "tender_commercial"),
                        ("price", "tender_commercial"), ("assembly", "tender_commercial"),
                        ("chapter", "tender_standard_prose")):
        if token in lowered:
            return kind
    return ""


def _sanitize_excerpt(text: str, denylist: Sequence[str]) -> str:
    value = text
    for term in sorted(denylist, key=len, reverse=True):
        if term:
            value = value.replace(term, "【主体】")
    value = _ORG_MASK_RE.sub("【主体】", value)
    value = re.sub(r"(?<![A-Za-z0-9])\d{17}[\dXx](?![A-Za-z0-9])", "【证件】", value)
    value = re.sub(r"(?<![A-Za-z0-9])1[3-9]\d{9}(?![A-Za-z0-9])", "【电话】", value)
    value = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "【邮箱】", value)
    value = re.sub(r"(?:￥|¥|RMB|CNY)\s?\d[\d,]*(?:\.\d+)?", "【金额】", value)
    return value


class StyleExtractor:
    """Pairing → distillation → emission with a hard pre-write desensitization gate."""

    def __init__(self, corpus_root: str | Path, *, cases: Iterable[str] | None = None,
                 scanner: DesensitizationScanner | None = None,
                 style_version: str = "v1.4.0") -> None:
        self.corpus_root = Path(corpus_root).expanduser().resolve()
        if not self.corpus_root.is_dir():
            raise StyleExtractionError("校标库目录不存在", code="INVALID_INPUT",
                                       details={"corpus_root": str(self.corpus_root)})
        self.cases = [str(case).strip() for case in cases or () if str(case).strip()]
        self.scanner = scanner or scanner_for_corpus(self.corpus_root)
        self.style_version = style_version

    # -- stage 1: pairing ----------------------------------------------

    def case_dirs(self) -> list[Path]:
        dirs = [item for item in sorted(self.corpus_root.iterdir())
                if item.is_dir() and not item.name.startswith(".")]
        if self.cases:
            wanted = {case.casefold() for case in self.cases}
            dirs = [item for item in dirs
                    if _case_id(item).casefold() in wanted
                    or item.name.casefold() in wanted
                    or item.name.split("-", 1)[0].casefold() in wanted]
        return dirs

    @staticmethod
    def _segment_files(slug_dir: Path, segment: str) -> list[Path]:
        base = slug_dir / segment
        if not base.is_dir():
            return []
        return sorted(item for item in base.rglob("*")
                      if item.is_file() and item.suffix.lower() in _READABLE_SUFFIXES)

    def pair(self) -> list[StylePair]:
        pairs: list[StylePair] = []
        for slug_dir in self.case_dirs():
            case_id = _case_id(slug_dir)
            tenders = self._segment_files(slug_dir, SEGMENT_TENDER)
            drafts = self._segment_files(slug_dir, SEGMENT_DRAFT)
            golds = self._segment_files(slug_dir, SEGMENT_GOLD)
            if not golds:
                continue
            tender = tenders[0] if tenders else None
            rotation = [kind for kind in PAIR_KINDS if kind != "draft_to_final"]
            rotated = 0
            for index, gold in enumerate(golds):
                if drafts and index % 3 == 2:
                    pairs.append(StylePair(case_id, "draft_to_final", drafts[0], gold))
                    continue
                if tender is None:
                    continue
                kind = _infer_kind(gold.name)
                if not kind:
                    kind = rotation[rotated % len(rotation)]
                    rotated += 1
                pairs.append(StylePair(case_id, kind, tender, gold))
        return pairs

    # -- stage 2: distillation ------------------------------------------

    def signals(self, pairs: Sequence[StylePair]) -> list[CaseStyleSignals]:
        grouped: dict[str, list[StylePair]] = {}
        for pair in pairs:
            grouped.setdefault(pair.case_id, []).append(pair)
        results: list[CaseStyleSignals] = []
        for case_id, case_pairs in sorted(grouped.items()):
            signals = CaseStyleSignals(case_id=case_id, pairs=len(case_pairs))
            sentence_lengths: list[int] = []
            paragraph_lengths: list[int] = []
            clause_lines = 0
            total_lines = 0
            phrases: Counter[str] = Counter()
            hunks = 0
            ratios: list[float] = []
            for pair in case_pairs:
                reference_text = _read_text(pair.reference)
                if reference_text is None:
                    signals.skipped += 1
                    continue
                signals.documents += 1
                paragraphs = [item.strip() for item in PARAGRAPH_SPLIT_RE.split(reference_text)
                              if item.strip()]
                paragraph_lengths.extend(len(item) for item in paragraphs)
                for sentence in SENTENCE_SPLIT_RE.split(reference_text):
                    if sentence.strip():
                        sentence_lengths.append(len(sentence.strip()))
                if len(signals.excerpts) < 3:
                    pool = list(paragraphs[:10]) + [line.strip() for line in reference_text.splitlines() if line.strip()]
                    for candidate in pool[:40]:
                        if len(candidate) < 40 or len(candidate) > 500:
                            continue
                        excerpt = _sanitize_excerpt(candidate.strip(), self.scanner.denylist)
                        if excerpt in signals.excerpts:
                            continue
                        if self.scanner.scan_text(excerpt, file="<style-excerpt>").clean:
                            signals.excerpts.append(excerpt)
                        if len(signals.excerpts) >= 3:
                            break
                for line in reference_text.splitlines():
                    if line.strip():
                        total_lines += 1
                        clause_lines += bool(CLAUSE_MARKER_RE.match(line))
                signals.t_plus_n_anchors += len(T_PLUS_N_RE.findall(reference_text))
                for phrase in FORBIDDEN_PHRASES:
                    phrases[phrase] += reference_text.count(phrase)
                if pair.kind == "draft_to_final":
                    source_text = _read_text(pair.source) or ""
                    source_paras = [item for item in PARAGRAPH_SPLIT_RE.split(source_text)
                                    if item.strip()]
                    matcher = difflib.SequenceMatcher(None, source_paras, paragraphs)
                    hunks += sum(1 for opcode in matcher.get_opcodes() if opcode[0] != "equal")
                    ratios.append(1.0 - matcher.ratio())
            signals.avg_sentence_len = (
                sum(sentence_lengths) / len(sentence_lengths) if sentence_lengths else 0.0)
            signals.avg_paragraph_len = (
                sum(paragraph_lengths) / len(paragraph_lengths) if paragraph_lengths else 0.0)
            signals.clause_marker_coverage = (clause_lines / total_lines) if total_lines else 0.0
            signals.forbidden_phrases = {key: value for key, value in phrases.items() if value}
            signals.revision_hunks = hunks
            signals.revision_ratio = sum(ratios) / len(ratios) if ratios else 0.0
            results.append(signals)
        return results

    def distill(self, llm: StyleLLM, signals: Sequence[CaseStyleSignals]) -> StyleAbstraction:
        """Abstract across cases with a real, logged model call (no templates)."""
        model_id = assert_model_allowed(getattr(llm, "model_id", ""))
        system = (
            "你是投标写作方法论提炼专家。只输出可跨项目迁移的写作方法、章节骨架、句式红线与"
            "脱敏占位范例；禁止出现任何真实客户名、项目编号、联系信息、金额或年份；"
            "禁止输出具体行业专有名词组合，只保留抽象方法论。严格输出 JSON。"
        )
        payload = {"cases": [item.to_dict() for item in signals]}
        user = ("<STYLE_SIGNALS>" + json.dumps(payload, ensure_ascii=False) + "</STYLE_SIGNALS>\n"
                "请归纳六维写作资产：methodology（大纲规划方法）、skeleton（跨行业主章骨架）、"
                "sentence_redlines（句式与用词红线）、placeholders（脱敏占位与缺证写法）。"
                "请同时依据 citations 中的脱敏正文样本归纳层级、段落与逐条响应方式，不得复述客户名或项目名。"
                "每项 3–8 条，单条不超过 60 字。")
        raw, log_id = llm.distil(system, user)
        abstraction = StyleAbstraction(
            methodology=[str(item) for item in raw.get("methodology") or []][:8],
            skeleton=[str(item) for item in raw.get("skeleton") or []][:8],
            sentence_redlines=[str(item) for item in raw.get("sentence_redlines") or []][:8],
            placeholders=[str(item) for item in raw.get("placeholders") or []][:8],
            model_id=model_id,
            log_ids=[log_id] if log_id else [],
        )
        if not abstraction.methodology and not abstraction.skeleton:
            raise StyleExtractionError("模型未返回可用风格方法论", code="STYLE_MODEL_EMPTY")
        return abstraction

    # -- stage 3/4: emission + pre-write gate ---------------------------

    def render_report(self, signals: Sequence[CaseStyleSignals],
                      abstraction: StyleAbstraction | None, *,
                      generated_at: str | None = None) -> str:
        lines = [
            "# V1.4 风格提炼报告（100% 脱敏）",
            "",
            f"- style_version: `{self.style_version}`",
            f"- 生成时间: {generated_at or '确定性离线统计'}",
            f"- 案例数: {len(signals)}",
            "",
            "## 一、量化统计",
            "",
            "| 案例 | 分析对 | 平均句长 | 平均段长 | 条款映射行占比 | T+N 锚点 | 初终稿改动块 |",
            "|---|---|---|---|---|---|---|",
        ]
        for item in signals:
            lines.append(
                f"| {item.case_id} | {item.pairs} | {item.avg_sentence_len:.1f} | "
                f"{item.avg_paragraph_len:.1f} | {item.clause_marker_coverage:.1%} | "
                f"{item.t_plus_n_anchors} | {item.revision_hunks} |")
        phrase_totals: Counter[str] = Counter()
        for item in signals:
            phrase_totals.update(item.forbidden_phrases)
        lines.extend(["", "## 二、禁用词分布", ""])
        if phrase_totals:
            lines.append("、".join(f"{word}×{count}" for word, count in phrase_totals.most_common()))
        else:
            lines.append("未检出禁用词。")
        lines.extend([
            "",
            "## 三、D1 大纲规划思路",
            "",
            "- 评分点、★ 与 ▲ 条款先登记再聚类，按跨行业主章骨架映射到末级章节。",
            "- 二至四级标题 4–12 字，不写手写编号前缀，同级粒度一致。",
            "",
            "## 四、D2 自然段技术叙事",
            "",
            "- 五段式展开，纯自然段陈述句，履约主语明确。",
            "- 阿拉伯数字指标高密度，缺证统一【待补充：…】。",
            "",
            "## 五、D3 逐条响应范式",
            "",
            "- 保序保留招标层级编号，另起“我方响应：”。",
            "- 结论、机制、量化佐证三要素实质应答，数值与主体零漂移。",
            "",
            "## 六、D4 偏离表应答范式",
            "",
            "- 简洁事实句式，无偏离附依据，正偏离给可验证增量。",
            "- 缺证固定“待补充证据”，零未来时态承诺。",
            "",
            "## 七、D5 商务实施与运维",
            "",
            "- 进度统一 T+N 并声明起算点，覆盖八大商务实施子模块。",
            "",
            "## 八、D6 初终稿润色与体检语义规则",
            "",
            "- 六类人工纠偏：残留清除、时态纠偏、指标回补、主语具体化、表文对齐、套话压缩。",
        ])
        if abstraction is not None:
            lines.extend(["", "## 九、跨项目抽象（真实模型归纳）", ""])
            payload = abstraction.to_dict()
            for title, key in (("方法论", "methodology"), ("骨架", "skeleton"),
                               ("句式红线", "sentence_redlines"), ("脱敏占位", "placeholders")):
                values = payload.get(key) or []
                lines.append(f"### {title}")
                if values:
                    lines.extend(f"- {value}" for value in values)
                else:
                    lines.append("- 无")
                lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def assert_buffers_clean(self, buffers: dict[str, str]) -> None:
        """Stage 4: scan every buffer before any byte reaches disk."""
        findings: list[Any] = []
        for name, text in buffers.items():
            report = self.scanner.scan_text(text, file=name)
            findings.extend(report.findings)
        if findings:
            raise StyleEmissionBlocked(
                DesensitizeReport(clean=False, scanned_files=len(buffers), findings=findings))

    def emit_assets(self, target_dir: str | Path, *,
                    base_pack_dir: str | Path | None = None) -> dict[str, Any]:
        """Write the 7 markdown modules + a self-consistent manifest, gate first."""
        import importlib
        pack_loader = importlib.import_module("packs.bidding.prompts.loader")

        base = Path(base_pack_dir) if base_pack_dir else pack_loader.PACK_DIR
        buffers: dict[str, str] = {}
        for name in pack_loader.REQUIRED_FILES:
            source = base / name
            if not source.is_file():
                raise StyleExtractionError(f"缺少基线风格资产: {name}", code="PACK_ASSET_MISSING")
            buffers[name] = source.read_text(encoding="utf-8")
        self.assert_buffers_clean(buffers)
        digests = {name: hashlib.sha256(text.encode("utf-8")).hexdigest()
                   for name, text in buffers.items()}
        manifest = {
            "schema_version": pack_loader.SCHEMA_VERSION,
            "style_version": self.style_version,
            "desensitized": True,
            "desensitizer": "core.security.desensitize.DesensitizationScanner",
            "files": digests,
            "slots": {slot: list(names) for slot, names in pack_loader.SLOT_FILES.items()},
            "review_rules_file": pack_loader.REVIEW_RULES_FILE,
            "review_rules_sha8": digests[pack_loader.REVIEW_RULES_FILE][:8],
            "combined_sha12": pack_loader.combined_sha12(digests),
        }
        manifest_text = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
        self.assert_buffers_clean({"manifest.json": manifest_text})
        target = Path(target_dir)
        target.mkdir(parents=True, exist_ok=True)
        for name, text in buffers.items():
            (target / name).write_text(text, encoding="utf-8")
        (target / pack_loader.MANIFEST_NAME).write_text(manifest_text, encoding="utf-8")
        return {"path": str(target), **manifest}

    def run(self, *, llm: StyleLLM | None = None,
            generated_at: str | None = None) -> StyleExtractionResult:
        pairs = self.pair()
        if not pairs:
            raise StyleExtractionError("校标库中没有可分析的分析对", code="NO_PAIRING_SAMPLES")
        signals = self.signals(pairs)
        abstraction = self.distill(llm, signals) if llm is not None else None
        report = self.render_report(signals, abstraction, generated_at=generated_at)
        try:
            self.assert_buffers_clean({"style-distillation-report.md": report})
        except StyleEmissionBlocked:
            redact = getattr(llm, "redact", None) if llm is not None else None
            if redact is None:
                raise
            # Exactly one targeted desensitization retry, then fail closed.
            report = str(redact(report))
            self.assert_buffers_clean({"style-distillation-report.md": report})
        return StyleExtractionResult(
            pairs=pairs, signals=signals, abstraction=abstraction, report=report,
            denylist_loaded=bool(self.scanner.denylist), style_version=self.style_version,
        )


def write_report(path: str | Path, report: str, scanner: DesensitizationScanner) -> Path:
    """Write the report only after a fresh 0-hit scan of the exact bytes."""
    target = Path(path)
    scanned = scanner.scan_text(report, file=str(target))
    if not scanned.clean:
        raise DesensitizationViolation(scanned)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(report, encoding="utf-8")
    return target


def rewrite_with_redaction(text: str, scanner: DesensitizationScanner,
                           redactor: Callable[[str], str] | None = None
                           ) -> tuple[str, DesensitizeReport]:
    """One targeted redaction retry before the caller aborts with exit code 3."""
    if redactor is None:
        raise StyleEmissionBlocked(scanner.scan_text(text))
    candidate = redactor(text)
    return candidate, scanner.scan_text(candidate)


__all__ = [
    "BANNED_MODEL_RE", "BannedModelError", "CaseStyleSignals", "DEFAULT_MODEL_LABEL",
    "PAIR_KINDS", "SEGMENT_ASSEMBLY", "SEGMENT_DRAFT", "SEGMENT_GOLD", "SEGMENT_TENDER",
    "SEGMENT_VENDOR", "StyleAbstraction", "StyleEmissionBlocked", "StyleExtractionError",
    "StyleExtractionResult", "StyleExtractor", "StyleLLM", "StylePair", "assert_model_allowed",
    "rewrite_with_redaction", "write_report",
]
