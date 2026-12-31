"""DOCX multi-level numbering resolver (w:numPr + numbering.xml + styles.xml)."""

from __future__ import annotations

import io
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _w(node: ET.Element, name: str, default: str = "") -> str:
    return str(node.attrib.get(f"{{{W_NS}}}{name}") or node.attrib.get(name) or default)


def _to_chinese(number: int) -> str:
    digits = "零一二三四五六七八九"
    if number <= 0:
        return str(number)
    if number < 10:
        return digits[number]
    if number < 20:
        return "十" + (digits[number - 10] if number > 10 else "")
    if number < 100:
        tens, ones = divmod(number, 10)
        return digits[tens] + "十" + (digits[ones] if ones else "")
    hundreds, rest = divmod(number, 100)
    text = digits[hundreds] + "百"
    if rest == 0:
        return text
    if rest < 10:
        return text + "零" + digits[rest]
    return text + _to_chinese(rest)


def _to_letters(number: int, *, upper: bool) -> str:
    if number <= 0:
        return str(number)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if upper else "abcdefghijklmnopqrstuvwxyz"
    if number <= 26:
        return alphabet[number - 1]
    return alphabet[(number - 1) % 26] * ((number - 1) // 26 + 1)


def _to_roman(number: int, *, upper: bool) -> str:
    if number <= 0 or number >= 4000:
        return str(number)
    pairs = (
        (1000, "M"),
        (900, "CM"),
        (500, "D"),
        (400, "CD"),
        (100, "C"),
        (90, "XC"),
        (50, "L"),
        (40, "XL"),
        (10, "X"),
        (9, "IX"),
        (5, "V"),
        (4, "IV"),
        (1, "I"),
    )
    out = []
    remaining = number
    for value, symbol in pairs:
        while remaining >= value:
            out.append(symbol)
            remaining -= value
    text = "".join(out)
    return text if upper else text.lower()


@dataclass
class _Level:
    num_fmt: str = "decimal"
    lvl_text: str = "%1"
    start: int = 1
    p_style: str = ""


@dataclass
class DocxNumberingResolver:
    numbering_xml: bytes | str | ET.Element | None = None
    styles_xml: bytes | str | ET.Element | None = None
    _abstract: dict[str, dict[int, _Level]] = field(default_factory=dict, init=False, repr=False)
    _nums: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _overrides: dict[str, dict[int, int]] = field(default_factory=dict, init=False, repr=False)
    _style_num: dict[str, tuple[str, int]] = field(default_factory=dict, init=False, repr=False)
    _counters: dict[str, list[int]] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self._load_numbering(self.numbering_xml)
        self._load_styles(self.styles_xml)

    @classmethod
    def from_docx(cls, data: bytes) -> DocumentNumbering:
        numbering = styles = None
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
            if "word/numbering.xml" in names:
                numbering = archive.read("word/numbering.xml")
            if "word/styles.xml" in names:
                styles = archive.read("word/styles.xml")
        return cls(numbering, styles)

    def _parse_root(self, value: bytes | str | ET.Element | None) -> ET.Element | None:
        if value is None:
            return None
        if isinstance(value, ET.Element):
            return value
        if isinstance(value, bytes):
            value = value.decode("utf-8", "ignore")
        text = value.lstrip("\ufeff \t\r\n")
        return ET.fromstring(text)

    def _load_numbering(self, value: bytes | str | ET.Element | None) -> None:
        root = self._parse_root(value)
        if root is None:
            return
        for node in root:
            if _local(node.tag) == "abstractNum":
                abstract_id = _w(node, "abstractNumId")
                levels: dict[int, _Level] = {}
                for lvl in node:
                    if _local(lvl.tag) != "lvl":
                        continue
                    ilvl = int(_w(lvl, "ilvl", "0") or 0)
                    fmt, text, start, pstyle = "decimal", "%1", 1, ""
                    for child in lvl:
                        tag = _local(child.tag)
                        if tag == "numFmt":
                            fmt = _w(child, "val", "decimal")
                        elif tag == "lvlText":
                            text = _w(child, "val", "%1")
                        elif tag == "start":
                            try:
                                start = int(_w(child, "val", "1"))
                            except ValueError:
                                start = 1
                        elif tag == "pStyle":
                            pstyle = _w(child, "val", "")
                    levels[ilvl] = _Level(fmt, text, start, pstyle)
                self._abstract[abstract_id] = levels
            elif _local(node.tag) == "num":
                num_id = _w(node, "numId")
                abstract_ref = ""
                for child in node:
                    tag = _local(child.tag)
                    if tag == "abstractNumId":
                        abstract_ref = _w(child, "val")
                    elif tag == "lvlOverride":
                        ilvl = int(_w(child, "ilvl", "0") or 0)
                        for ov in child:
                            if _local(ov.tag) == "startOverride":
                                try:
                                    self._overrides.setdefault(num_id, {})[ilvl] = int(_w(ov, "val", "1"))
                                except ValueError:
                                    pass
                if abstract_ref:
                    self._nums[num_id] = abstract_ref

    def _load_styles(self, value: bytes | str | ET.Element | None) -> None:
        root = self._parse_root(value)
        if root is None:
            return
        for node in root:
            if _local(node.tag) != "style":
                continue
            style_id = _w(node, "styleId")
            if not style_id:
                continue
            for ppr in node:
                if _local(ppr.tag) != "pPr":
                    continue
                for child in ppr:
                    if _local(child.tag) != "numPr":
                        continue
                    num_id, ilvl = "", 0
                    for item in child:
                        tag = _local(item.tag)
                        if tag == "numId":
                            num_id = _w(item, "val")
                        elif tag == "ilvl":
                            try:
                                ilvl = int(_w(item, "val", "0"))
                            except ValueError:
                                ilvl = 0
                    if num_id:
                        self._style_num[style_id] = (num_id, ilvl)

    def _format(self, value: int, fmt: str) -> str:
        if fmt == "decimal":
            return str(value)
        if fmt in {"chineseCounting", "chineseCountingThousand"}:
            return _to_chinese(value)
        if fmt == "upperLetter":
            return _to_letters(value, upper=True)
        if fmt == "lowerLetter":
            return _to_letters(value, upper=False)
        if fmt == "upperRoman":
            return _to_roman(value, upper=True)
        if fmt == "lowerRoman":
            return _to_roman(value, upper=False)
        if fmt == "bullet":
            return "•"
        return str(value)

    def next_prefix(self, num_id: str | int, ilvl: int = 0, *, style_id: str = "") -> str:
        num_key = str(num_id or "")
        level_index = max(0, min(int(ilvl or 0), 8))
        if not num_key and style_id:
            num_key, style_level = self._style_num.get(style_id, ("", 0))
            level_index = max(0, min(int(style_level or 0), 8))
        abstract_id = self._nums.get(num_key, num_key)
        levels = self._abstract.get(abstract_id, {})
        counters = self._counters.setdefault(num_key or style_id or "default", [0] * 9)
        for index in range(level_index + 1):
            level = levels.get(index, _Level())
            if index == level_index:
                if counters[index] == 0:
                    override = self._overrides.get(num_key, {}).get(index)
                    counters[index] = override if override is not None else level.start
                else:
                    counters[index] += 1
            elif counters[index] == 0:
                counters[index] = level.start
        for index in range(level_index + 1, 9):
            counters[index] = 0
        level = levels.get(level_index, _Level())
        if level.num_fmt == "bullet":
            return level.lvl_text.replace("%1", "•") if "%" in level.lvl_text else "•"
        rendered = level.lvl_text or f"%{level_index + 1}"
        for index in range(9):
            if f"%{index + 1}" in rendered:
                lvl = levels.get(index, _Level())
                value = counters[index] or lvl.start
                rendered = rendered.replace(f"%{index + 1}", self._format(value, lvl.num_fmt))
        return rendered

    def reset(self) -> None:
        self._counters.clear()

    def heading_path_for(self, num_id: str | int, ilvl: int, *, title: str = "", style_id: str = "") -> str:
        prefix = self.next_prefix(num_id, ilvl, style_id=style_id).strip()
        title = str(title or "").strip()
        if not title:
            return prefix
        if not prefix:
            return title
        return f"{prefix} {title}"


DocumentNumbering = DocxNumberingResolver
