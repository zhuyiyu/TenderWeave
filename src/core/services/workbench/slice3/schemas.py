from __future__ import annotations

import threading
import re
from typing import Any
from pydantic import BaseModel, ConfigDict, Field, model_validator

"""Slice 3 outline, chapter drafting, attachments and deterministic guards."""

_MANUAL_HEADING = re.compile(r"^\s*(?:\d+(?:\.\d+)*[.\s、]|第[一二三四五六七八九十]+[章节条款]|第[一二三四五六七八九十\d]+[章节]|[（(][一二三四五六七八九十\d]+[）)])")

_LIST = re.compile(r"(?m)^\s*(?:[-*•●▪▫]|(?:\d+|[a-zA-Z])[.)、]|（\d+）|\(\d+\)|[①-⑳])\s+")

_PSEUDO = re.compile(r"第一[，,、：:].+?第二|一是.+?二是|首先.+?其次|其一.+?其二")

_BRACKET = re.compile(r"（[^）\n]+）|\([^)\n]+\)")

_PROMISE = re.compile(r"我方将|我们将|我方承诺|我方计划|确保|保证按期|保证交付|零事故|零故障|零误码|零闪断|万无一失|杜绝")

_NUM_UNIT = re.compile(r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*(Tbps|Gbps|Mbps|Mpps|TB|GB|MB|U|W|ms|天|个月|月|年|小时|分钟|%|‰|台|套|个|路|口|核|万元|元)?", re.I)

_DEADLINE = re.compile(r"T\s*\+\s*\d+(?:\.\d+)?\s*(?:天|日|工作日|日历天|月|个月)|\d+(?:\.\d+)?\s*(?:年|个月|天|工作日|日历天|小时|分钟)(?:内|以内|响应|到场|修复|维保)?|7\s*[×xX*]\s*24|5\s*[×xX*]\s*8")

_SUBJECT = {"bidder": re.compile(r"我方|投标人|供应商|乙方"), "vendor": re.compile(r"原厂|制造商|生产厂家"),
            "tenderer": re.compile(r"招标人|采购人|甲方")}

_WHITELIST = ("三化六防", "零侵入", "零信任", "五元组", "千兆", "万兆", "百兆", "新华三",
              "3,000万条", "三级甲等", "同一", "统一", "一般", "第三方", "第一时间", "一次验收", "双活", "两地三中心", "N+1")

SUBJECT_OK_RE = re.compile(r"^(?:在[^，。]+，)?(?:我方|本项目团队|项目管理人员|原厂维护人员|实施团队|运维团队|本方案)")

SUBJECTLESS_VERB_RE = re.compile(r"^(?:确保|提供|配置|支持|完成|通过|满足|部署)")

LIST_LINE_RE = re.compile(r"(?m)^\s*(?:[-*•●▪▫]|(?:\d+|[a-zA-Z])[.)、]|（\d+）|\(\d+\)|[①-⑳])\s+")

PSEUDO_ORDINAL_RE = re.compile(r"第一[，,、：:].+?第二|一是.+?二是|首先.+?其次|其一.+?其二")

BRACKET_RE = re.compile(r"（[^）\n]+）|\([^)\n]+\)")

_LEGAL_BRACKET_RE = re.compile(
    r"(?:法定代表人|单位负责人)[（(](?:单位负责人|法定代表人|或其委托代理人|或委托代理人|或授权代表)[)）]"
    r"|(?:招标人|采购人|投标人|供应商|响应人)[（(](?:采购人|招标人|供应商|投标人|牵头人|联合体牵头人|甲方|乙方)[)）]"
    r"|委托代理人[（(]授权代表[)）]"
    r"|联合体[（(](?:如适用|如有)[)）]"
    r"|[（(](?:含税|不含税|人民币|人民币元|元|万元|工作日|日历天|自然日|小时|分钟|年|个月|"
    r"如有|如适用|下同|以下简称(?:甲方|乙方|采购人|招标人|投标人|供应商|牵头人|联合体|本项目|本系统|发包人|承包人)|"
    r"(?:GB/T|GB|ISO/IEC|ISO|YD/T|GA/T|DL/T|JR/T|RFC)\s*[\d.\-A-Za-z]{1,20})[)）]"
)

_AI_META_PHRASE_RE = re.compile(
    r"以\s*【待补充(?:[：:][^】]{0,20})?】\s*标注"
    r"|【待补充[：:]\s*[…\.·]{1,6}\s*】"
    r"|(?:纳入|列入|加入|登记至|记入|进入)?待补充(?:清单|列表|台账|事项|目录|项)"
    r"|以待补充标注|待补充标注|标注为待补充|已标注待补充|按待补充处理|作为待补充|以【待补充】标注"
)

RAW_MARKDOWN_PIPE_RE = re.compile(r"(?m)^\s*\|[^|\n]*\|[^|\n]*\|")

RAW_JSON_SYNTAX_RE = re.compile(
    r'(?m)(?:"paragraphs"\s*:|"cited_req_ids"\s*:|"evidence_refs"\s*:'
    r'|"sub_heading"\s*:|"writing_mode"\s*:|^\s*```json\b|^\s*[\[\]{},]+\s*$)')

_PROCEDURAL_SECTION_RE = re.compile(
    r"采购文件组成|投标文件组成|采购文件获取|平台注册|文件获取|评审与成交|开启与记录|开启谈判|"
    r"结果公示|成交与合同授予|发票开具|税务责任|填表说明|响应有效|谈判变更|主体资格|供应商资格|"
    r"联合体与分包|廉洁自律|商务响应文件编制|商务合规与响应文件支撑|"
    r"投标资格|主体合规|资格证明|招标文件澄清|澄清响应|商务报价|商务响应|承诺函|履约保函|"
    r"文件递交|平台填报|评审机制|投标形式|装订密封|投标文件编制|评标规则|评标办法|评标标准|"
    r"评审标准|开标|投标人须知|法定资格|资格条件|资格审查|投标人基本信息|报价表|价格表|"
    r"分项报价|开标一览表|格式要求|签字盖章|废标条款|投标有效期|投标保证金|"
    r"封装|递交|评审响应|采购程序合规|程序合规|投标文件封装|开标纪律|代理服务费|质疑投诉|串标|围标")

INTERNAL_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:REQ|MOD|DEV|BLK|ART|ASM|TSK|LOG|EVD)-[A-Za-z0-9_-]{2,}(?![A-Za-z0-9_])"
    r"|(?<![A-Za-z0-9_])[\w.+-]+@(?:example|test)\.(?:com|org|net)(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])example\.com(?![A-Za-z0-9_])")

_PIPE_SEP_RE = re.compile(r"^[-:|\s]+$")

_INTERNAL_META_RE = re.compile(
    r"(?:商务)?子模块\s*[1-8一-八](?:\s*[-–—至到]\s*[1-8一-八])?"
    r"|第?\s*\d+\s*批次(?:生成|草稿)|聚焦[^。；\n]{0,16}子模块"
    r"|outline_meta|chapter_draft_|commercial_draft")

_BROKEN_PUNCT_RE = re.compile(
    r"（[、，,；;。．]+|[、，,；;]+）|[。！？；][、，,]+|[、]{2,}"
    r"|(?<=[按依据]、)[载规约明要所列述]|（\s*）|\(\s*\)|【\s*】|^[、，,；;。]+")

_PLACEHOLDER_ONLY_RE = re.compile(
    r"^\s*(?:【待补充[^】]*】|待确认（GAP-[0-9A-Fa-f]{8}：[^）]*）)[。；;\s]*$")

_SUPPLEMENT_ONLY_RE = re.compile(r"^\s*【待补充[^】]*】[。；;\s]*$")

_TECHNICAL_KEEP_RE = re.compile(
    r"技术协议|性能|接口|国产化|架构|带宽|时延|吞吐|容量|协议|算法|加密|冗余|备份|"
    r"硬件|软件|平台|系统|网络|存储|安全|部署|集成|运维|实施|参数|指标|端口|并发")

_COMMERCIAL_INTENT_RE = re.compile(
    r"商务响应|售后服务|维保|质保|实施计划|项目实施|交付|培训|付款|应急保障|商务履约|"
    r"履约管理|履约保障|运维|服务保障|服务响应|SLA")

_COMMERCIAL_EXCLUDE_RE = re.compile(
    r"业绩|案例|资质|财务|审计|信用|违约争议|法律声明|报价|语言|计量|资格|主体合规")

_INTERNAL_CODE_ALL_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:REQ|MOD|BLK|ROW|GAP|DEV|ART|ASM|TSK|LOG|EVD|DOC|BND|AST|VID)-[A-Za-z0-9_]{1,40}(?![A-Za-z0-9_])"
    r"|unit\s*#\s*\d+", re.I)

_TEMPLATE_GAP_MARKER_RE = re.compile(r"\{\{?GAP:([A-Za-z_]+)\|([^}]{1,40})\}\}?")

_TICKET_PHRASE_RULES = (
    (re.compile(r"结论为待确认"), "【待填决策结论】"),
    (re.compile(r"当前尚未取得规格书"), "【待填产品规格书】"),
    (re.compile(r"尚未获取原厂(?:资料|依据|证明)?"), "【待填原厂依据】"),
    (re.compile(r"待补充证据"), "【待填佐证材料】"),
    (re.compile(r"暂缺佐证(?:材料)?"), "【待填佐证材料】"),
    (re.compile(r"本条存在风险需核实"), "【待填风险处置】"),
    (re.compile(r"建议向厂商核实"), "【待填参数确认】"),
)

FORBIDDEN_PROMISE_RE = re.compile(r"我方将|我们将|我司将|我方承诺|我司承诺|我方计划|确保|保证按期|保证交付|保证达到|完全满足|无条件满足|零事故|零故障|零误码|零闪断|万无一失|杜绝")

SENSITIVE_TERM_RE = re.compile(r"国产化?替代|\d+(?:\.\d+)?\s*(?:万元|元)(?=.*预算)")

CN_NUMERAL_UNIT_RE = re.compile(r"[一二两三四五六七八九十百千万亿]+\s*(?:台|套|个|项|名|人|年|个月|天|小时|分钟|秒|层|路|口|核|次|%)|百分之[一二三四五六七八九十百]+")

NON_T_SCHEDULE_RE = re.compile(r"(?<![A-Za-z0-9_])[A-SU-Za-su-z]\s*\+\s*\d+(?:\.\d+)?\s*(?:天|日|工作日|周|月|个月)")

T_SCHEDULE_RE = re.compile(r"(?<![A-Za-z0-9_])T\s*\+\s*\d+(?:\.\d+)?\s*(?:天|日|工作日|日历天|月|个月)")

T_ORIGIN_RE = re.compile(r"T\s*(?:为|指|代表|系|起算|[)）]\s*起)")

_WHITELIST_RE = re.compile("|".join(re.escape(item) for item in _WHITELIST))

_CN_NUMERAL_MASK_RE = re.compile(r"【待补充：[^】]+】|(?:GB/T|ISO/IEC|YD/T)\s*\d+(?:\.\d+)*|[A-Za-z]+[-/][A-Za-z0-9./-]+")

class _OutlineNode(BaseModel):
    level: int = 1
    title: str
    writing_mode: str = "standard_prose"
    mapped_requirement_ids: list[str] = Field(default_factory=list)
    scoring_basis: str | None = None
    children: list[_OutlineNode] = Field(default_factory=list)

class _OutlineOut(BaseModel):
    chapters: list[_OutlineNode] = Field(default_factory=list)

class _OutlineSubChapter(BaseModel):
    """Stage-1 local second-level skeleton for one requirement bucket."""

    title: str
    writing_mode: str = "standard_prose"
    mapped_requirement_ids: list[str] = Field(default_factory=list)
    scoring_basis: str | None = None

class _OutlineBucketOut(BaseModel):
    sub_chapters: list[_OutlineSubChapter] = Field(default_factory=list)

class _OutlineSynthNode(BaseModel):
    """Stage-2 node referencing stage-1 keys instead of repeating every id."""

    title: str
    writing_mode: str = "standard_prose"
    source_keys: list[str] = Field(default_factory=list)
    children: list[_OutlineSynthNode] = Field(default_factory=list)

class _OutlineSynthOut(BaseModel):
    chapters: list[_OutlineSynthNode] = Field(default_factory=list)

class _DraftParagraph(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1)
    cited_req_ids: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    sub_heading: str | None = None

class _DraftTable(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=80)
    headers: list[str] = Field(min_length=2, max_length=12)
    rows: list[list[str]] = Field(min_length=1, max_length=60)
    cited_req_ids: list[str] = Field(default_factory=list)
    after_paragraph_index: int | None = None

class _ChapterOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    writing_mode: str
    paragraphs: list[_DraftParagraph] = Field(min_length=1)
    tables: list[_DraftTable] = Field(default_factory=list)
    pending_placeholders: list[str] = Field(default_factory=list)
    t_origin_note: str | None = None

    @model_validator(mode="after")
    def non_empty(self) -> _ChapterOut:
        if not any(item.text.strip() for item in self.paragraphs):
            raise ValueError("章节正文不能为空")
        return self

class _IndexedParagraphFix(BaseModel):
    model_config = ConfigDict(extra="ignore")
    index: int
    text: str

class _LintRepairOut(BaseModel):
    model_config = ConfigDict(extra="ignore")
    fixes: list[_IndexedParagraphFix] = Field(default_factory=list)

_CHAPTER_DRAFT_LOCK = threading.Lock()

_CHAPTER_BATCH_CACHE: dict[tuple[str, ...], Any] = {}

_CHAPTER_CACHE_LOCK = threading.Lock()


class _Slice3Base:
    def __getattr__(self, name: str) -> Any:
        raise AttributeError(name)


def _pkg_attr(name: str) -> Any:
    import sys
    pkg = sys.modules.get("core.services.workbench.slice3")
    if pkg is not None and hasattr(pkg, name):
        return getattr(pkg, name)
    raise AttributeError(name)

