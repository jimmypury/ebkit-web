"""在已识别的本页块上保守恢复标题、图注、脚注和引用等语义。

只就地修改块字典的 ``kind``，并在能确定层级时写入或更新标题的 ``level``；
不修改 ``text``、``box``、``scripts``，不增删或重排块。判断只使用本页块、
物理页号、该页 TOC 项和页面矩形：

* 先用该物理页的 TOC 项匹配独立标题，层级以 TOC 为准；同页同名但层级
  冲突时不猜测。
* 其余按可靠章节编号（第 X 章/节、Chapter/Part/Section、附录、1.2 等）
  恢复 1..6 级。已是标题的块直接补层级；普通段落只有在编号明确且文本像
  独立短标题时才升级。行内提及、列表、参考文献条目、普通句子和数字正文
  保持原样。
* 段首独立图/表编号且不像正文的段落改为 ``caption``；页底带脚注标记的
  段落改为 ``footnote``；整块由成对引号包住的段落改为 ``quote``。
  优先级为 TOC 标题 > 图注 > 脚注 > 引用 > 编号标题。
"""

from __future__ import annotations

import re
import unicodedata

import fitz

__all__ = ["recover_semantics"]

_MAX_LEVEL = 6
_BOTTOM_FRACTION = 0.72
_KINDS = frozenset(
    {
        "paragraph",
        "heading",
        "caption",
        "list",
        "code",
        "figure",
        "table",
        "formula",
        "footnote",
        "quote",
    }
)

_CN_NUMBER = "0-9零〇一二三四五六七八九十百千万两"
_CHAPTER_CN_RE = re.compile(
    rf"^第\s*[{_CN_NUMBER}]+\s*([章卷部篇节])(?=$|[\s:：、.．\-—])"
)
_CHAPTER_EN_RE = re.compile(
    r"^(?:Chapter|Part|Book)\s+(?:\d+|[IVXLCDM]+)(?=$|[\s:：、.．\-—])", re.I
)
_SECTION_EN_RE = re.compile(
    r"^Section\s+(\d+(?:\.\d+)*)(?=$|[\s:：、.．\-—])", re.I
)
_APPENDIX_RE = re.compile(
    r"^(?:Appendix|附录)\s*(?:[A-Za-z]|\d+|[一二三四五六七八九十]+)?"
    r"(?=$|[\s:：、.．\-—])",
    re.I,
)
_NUMBERED_RE = re.compile(r"^(\d+(?:\.\d+)*)(?:[.．、]\s*|\s+)(\S.*)$")
_STRIP_PATTERNS = (
    re.compile(rf"^第\s*[{_CN_NUMBER}]+\s*[章卷部篇节]"),
    re.compile(
        r"^(?:Chapter|Part|Book|Section|Appendix)\s+"
        r"(?:\d+(?:\.\d+)*|[IVXLCDM]+|[A-Z])(?=$|[\s:：、.．\-—])",
        re.I,
    ),
    re.compile(r"^附录\s*(?:[A-Za-z]|\d+|[一二三四五六七八九十]+)?(?=$|[\s:：、.．\-—])"),
    re.compile(r"^\d+(?:\.\d+)+[.)、．]?\s*"),
    re.compile(r"^\d+[.)、．]\s*"),
    re.compile(r"^\d+\s+"),
    re.compile(r"^[（(]\s*\d+\s*[)）]\s*"),
)

_DASH_RE = re.compile(r"[‐‑‒–—―−﹣－]+")
_TITLE_END_BAD = re.compile(r"[.。．!！?？;；,，]$")
_TITLE_BREAK_BAD = re.compile(r"[。！？；;，,]")
_BODY_UNIT_EN_RE = re.compile(
    r"^(?:million|billion|trillion|thousand|hundred|percent|per\s+cent|times?|"
    r"years?|months?|days?|hours?|minutes?|seconds?|people|persons?|km|kg|cm|mm|"
    r"met(?:er|re)s?|miles?|dollars?|euros?|yuan|degrees?)\b",
    re.I,
)
_BODY_UNIT_ZH_RE = re.compile(r"^(?:[万亿千百%％]|\d|是|的|了|为|约)")

_CAPTION_RE = re.compile(
    r"^(?P<label>图|表|Figure|Fig\.?|Table|Tab\.?)\s*"
    r"(?P<num>(?:\d+|[一二三四五六七八九十百千]+)(?:[.\-–—](?:\d+|[一二三四五六七八九十百]+))*)"
    r"(?P<tail>.*)$",
    re.I,
)
_CAPTION_SEPS = ":：.、-–—|"
_CAPTION_BODY_EN_RE = re.compile(
    r"^(?:shows?|illustrates?|displays?|presents?|depicts?|lists?|summari[sz]es?|"
    r"compares?|gives?|reports?|describes?|contains?|is|are|was|were|and|or)\b",
    re.I,
)
_CAPTION_BODY_ZH_RE = re.compile(
    r"^(?:显示|展示|给出|列出|说明|描述|反映|比较|汇总|表明|表示|呈现|包含|"
    r"是|为|可|中|所示|和|与|及|或)"
)

# (正则, 强度)；强度 2 的标记也可把页底 list 判为脚注，0 为最弱的纯编号。
_FOOTNOTE_PATTERNS = (
    (re.compile(r"^\[\s*\d{1,3}\s*\]\s*"), 2),
    (re.compile(r"^[①-⑳]\s*"), 2),
    (re.compile(r"^[⁰¹²³⁴⁵⁶⁷⁸⁹]+\s*"), 2),
    (re.compile(r"^(?:注|注释|Notes?|Footnotes?)\s*[:：]\s*"), 2),
    (re.compile(r"^[（(]\s*\d{1,3}\s*[)）]\s*"), 1),
    (re.compile(r"^[*†‡§¶]\s*"), 1),
    (re.compile(r"^\d{1,3}\s*[.)、．]\s+(?=\S)"), 0),
    (re.compile(r"^\d{1,3}\s+(?=\S)"), 0),
)

_QUOTE_PAIRS = {"“": "”", "‘": "’", "「": "」", "『": "』", '"': '"', "'": "'", "«": "»"}
_QUOTE_TAIL_RE = re.compile(r"^[。.!！?？…]*$")
_MARKDOWN_QUOTE_RE = re.compile(r"^[>＞]\s+\S")

_REF_TITLES = frozenset(
    {
        "references",
        "reference",
        "bibliography",
        "workscited",
        "literaturecited",
        "参考文献",
        "引用文献",
        "主要参考文献",
        "参考资料",
        "延伸阅读",
        "furtherreading",
        "recommendedreading",
    }
)
_REF_NUMBER_RE = re.compile(r"^(?:\[\s*\d{1,3}\s*\]|\d{1,3}\s*[.)、．]\s|\d{1,3}\s+)")
_REF_YEAR_RE = re.compile(r"(?:19|20)\d{2}")
_REF_AUTHOR_RE = re.compile(r"\b[A-Z][a-z]+,\s*[A-Z]\.")
_REF_ET_AL_RE = re.compile(r"\bet al\.", re.I)
_REF_TYPE_RE = re.compile(r"\[\s*(?:M|J|D|C|N|R|S|P|Z|EB/OL|J/OL|M/OL)\s*\]", re.I)


def _rect(value) -> fitz.Rect | None:
    if isinstance(value, fitz.Rect):
        return value
    if value is None:
        return None
    try:
        return fitz.Rect(value)
    except (TypeError, ValueError):
        return None


def _key(text: str) -> str:
    """TOC 与标题匹配用的规范化键：忽略大小写、空白、破折号变体和首尾标点。"""
    s = unicodedata.normalize("NFKC", text).casefold()
    s = _DASH_RE.sub("-", s)
    s = re.sub(r"\s+", "", s)
    return s.strip(".,。．:：;；")


def _strip_numbering(text: str) -> str | None:
    t = text.strip()
    for pattern in _STRIP_PATTERNS:
        match = pattern.match(t)
        if not match:
            continue
        tail = t[match.end():].lstrip(" \t\u3000:：、.．-—")
        if tail.strip():
            return tail.strip()
    return None


def _keys(text: str) -> list[str]:
    result = []
    full = _key(text)
    if full:
        result.append(full)
    rest = _strip_numbering(text)
    if rest:
        key = _key(rest)
        if key and key not in result:
            result.append(key)
    return result


def _page_matches(value, page_no: int) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return int(value) == page_no
    if isinstance(value, str):
        try:
            return int(value.strip()) == page_no
        except ValueError:
            return False
    return False


def _coerce_level(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        level = int(value)
    except (TypeError, ValueError):
        return None
    if level < 1:
        return None
    return min(level, _MAX_LEVEL)


def _toc_lookup(toc, page_no: int) -> dict[str, set[int]]:
    lookup: dict[str, set[int]] = {}
    if not isinstance(toc, (list, tuple)):
        return lookup
    for entry in toc:
        if not isinstance(entry, (list, tuple)) or len(entry) < 3:
            continue
        level = _coerce_level(entry[0])
        title = entry[1]
        if level is None or not isinstance(title, str) or not _page_matches(entry[2], page_no):
            continue
        for key in _keys(title):
            lookup.setdefault(key, set()).add(level)
    return lookup


def _toc_level(text: str, lookup: dict[str, set[int]]) -> int | None:
    for key in _keys(text):
        levels = lookup.get(key)
        if levels:
            return next(iter(levels)) if len(levels) == 1 else None
    return None


def _toc_standalone(text: str) -> bool:
    t = text.strip()
    return bool(t) and len(t) <= 200 and bool(re.search(r"[^\W\d_]", t))


def _numbered_heading(text: str) -> tuple[int, bool, str] | None:
    """返回 (层级, 编号是否明确, 编号后的题名)；无法识别时返回 None。"""
    t = text.strip()
    match = _CHAPTER_CN_RE.match(t)
    if match:
        level = 2 if match.group(1) == "节" else 1
        return level, True, t[match.end():].lstrip(" \t\u3000:：、.．-—").strip()
    match = _CHAPTER_EN_RE.match(t)
    if match:
        return 1, True, t[match.end():].lstrip(" \t\u3000:：、.．-—").strip()
    match = _SECTION_EN_RE.match(t)
    if match:
        depth = match.group(1).count(".") + 1
        level = max(2, min(depth, _MAX_LEVEL))
        return level, True, t[match.end():].lstrip(" \t\u3000:：、.．-—").strip()
    match = _APPENDIX_RE.match(t)
    if match:
        return 1, True, t[match.end():].lstrip(" \t\u3000:：、.．-—").strip()
    match = _NUMBERED_RE.match(t)
    if match:
        depth = match.group(1).count(".") + 1
        return min(depth, _MAX_LEVEL), depth >= 2, match.group(2).strip()
    return None


def _title_like(text: str, limit: int = 80) -> bool:
    t = text.strip()
    if not t or len(t) > limit:
        return False
    if _TITLE_END_BAD.search(t) or _TITLE_BREAK_BAD.search(t):
        return False
    return True


def _plausible_heading(text: str, rest: str) -> bool:
    if len(text.strip()) > 100:
        return False
    if not rest:
        return _title_like(text, 30)
    if not _title_like(rest):
        return False
    if re.match(r"[a-z]", rest) or _BODY_UNIT_ZH_RE.match(rest) or _BODY_UNIT_EN_RE.match(rest):
        return False
    return True


def _caption_kind(text: str) -> str | None:
    match = _CAPTION_RE.match(text.strip())
    if not match:
        return None
    label = match.group("label").lower().rstrip(".")
    if label in ("图", "figure", "fig"):
        kind = "figure"
    elif label in ("表", "table", "tab"):
        kind = "table"
    else:
        return None
    raw_tail = match.group("tail")
    if raw_tail and not (raw_tail[0].isspace() or raw_tail[0] in _CAPTION_SEPS):
        return None
    rest = raw_tail.lstrip()
    if rest[:1] in _CAPTION_SEPS:
        rest = rest[1:].lstrip()
    rest = rest.strip()
    if not rest:
        return kind
    if len(text.strip()) > 160 or len(rest) > 120:
        return None
    if re.search(r"[。！？!?；;]", rest):
        return None
    if re.match(r"[a-z]", rest):
        return None
    if _CAPTION_BODY_EN_RE.match(rest) or _CAPTION_BODY_ZH_RE.match(rest):
        return None
    return kind


def _at_page_bottom(box: fitz.Rect | None, rect: fitz.Rect) -> bool:
    if box is None or rect.is_empty or rect.height <= 0:
        return False
    return box.y0 - rect.y0 >= rect.height * _BOTTOM_FRACTION


def _footnote_marker(text: str) -> tuple[int, str] | None:
    t = text.strip()
    for pattern, strength in _FOOTNOTE_PATTERNS:
        match = pattern.match(t)
        if not match:
            continue
        rest = t[match.end():].strip()
        if not rest or not re.search(r"\w", rest):
            return None
        if strength == 0 and re.match(r"^(?:年|月|日|号|[%％])", rest):
            return None
        return strength, rest
    return None


def _whole_quote(text: str) -> bool:
    s = text.strip()
    if _MARKDOWN_QUOTE_RE.match(s):
        return True
    if not s or s[0] not in _QUOTE_PAIRS:
        return False
    stack: list[str] = []
    for index, char in enumerate(s):
        if stack and char == stack[-1]:
            stack.pop()
            if not stack:
                inner = s[1:index]
                tail = s[index + 1:].strip()
                return bool(re.search(r"\w", inner)) and bool(_QUOTE_TAIL_RE.fullmatch(tail))
        elif char in _QUOTE_PAIRS:
            stack.append(_QUOTE_PAIRS[char])
    return False


def _refs_title(text: str) -> bool:
    t = text.strip()
    if not t or len(t) > 40 or not _title_like(t, 40):
        return False
    rest = _strip_numbering(t) or t
    return _key(rest) in _REF_TITLES


def _looks_like_reference(text: str) -> bool:
    if re.search(r"\bdoi\b|https?://|arxiv", text, re.I):
        return True
    if not _REF_YEAR_RE.search(text):
        return False
    return bool(
        _REF_AUTHOR_RE.search(text) or _REF_ET_AL_RE.search(text) or _REF_TYPE_RE.search(text)
    )


def _reference_entry(text: str) -> bool:
    return bool(_REF_NUMBER_RE.match(text.strip())) or _looks_like_reference(text)


def _starts_chapter(text: str) -> bool:
    numbered = _numbered_heading(text)
    if numbered is None:
        return False
    level, strong, _rest = numbered
    return strong and level == 1


def recover_semantics(
    blocks: list[dict],
    *,
    toc: list[list],
    page_no: int,
    page_rect: fitz.Rect,
) -> None:
    """就地为识别块补语义；只改 ``kind`` 和标题 ``level``，返回 None。"""
    rect = _rect(page_rect) or fitz.Rect()
    lookup = _toc_lookup(toc, page_no)
    in_refs = False
    if not isinstance(blocks, list):
        return
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("kind")
        raw = block.get("text")
        if kind not in _KINDS or not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text:
            continue
        box = _rect(block.get("box"))

        toc_level = _toc_level(text, lookup) if kind in ("paragraph", "heading") else None
        refs_title = kind in ("paragraph", "heading") and _refs_title(text)
        if in_refs and not refs_title:
            if _starts_chapter(text) or (toc_level == 1 and kind in ("paragraph", "heading")):
                in_refs = False
        if refs_title:
            in_refs = True

        if kind == "heading":
            if toc_level is not None:
                block["level"] = toc_level
                continue
            if in_refs:
                if _reference_entry(text) and not _starts_chapter(text):
                    block["kind"] = "paragraph"
                    block.pop("level", None)
                continue
            numbered = _numbered_heading(text)
            if numbered is not None:
                level, _strong, rest = numbered
                if _plausible_heading(text, rest):
                    block["level"] = level
            continue

        if kind == "paragraph":
            if toc_level is not None and _toc_standalone(text):
                block["kind"] = "heading"
                block["level"] = toc_level
                continue
            caption = _caption_kind(text)
            if caption is not None:
                block["kind"] = "caption"
                continue
            if (
                not in_refs
                and _at_page_bottom(box, rect)
                and _footnote_marker(text) is not None
            ):
                block["kind"] = "footnote"
                continue
            if _whole_quote(text):
                block["kind"] = "quote"
                continue
            if not in_refs:
                numbered = _numbered_heading(text)
                if numbered is not None:
                    level, strong, rest = numbered
                    if strong and _plausible_heading(text, rest):
                        block["kind"] = "heading"
                        block["level"] = level
            continue

        if kind == "list" and not in_refs and _at_page_bottom(box, rect):
            marker = _footnote_marker(text)
            if marker is not None and marker[0] >= 2:
                block["kind"] = "footnote"
