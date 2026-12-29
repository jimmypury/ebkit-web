"""从页面文本与标题提示生成目录（书签）的领域算法。

输入：
* ``pages``：按物理顺序排列的页面，每页 ``{"text": str, "headings": list[str]}``。
  ``headings`` 是页面提取器给出的大字号/显著行等提示，可能包含页眉、书名等噪声。
* ``existing``：PyMuPDF ``get_toc()`` 形式的已有书签 ``[level, title, page]``（页码 1-based）。
* ``decide``：可选模型选择回调。输入最多 120 个候选 ``{"page", "title", "level"}``，
  返回同格式列表；最多调用一次。

输出 ``(toc, source, warnings)``：
* ``toc``：非空、可直接传给 PyMuPDF ``set_toc`` 的 ``[level, title, page]`` 列表；
* ``source``：中文来源短名（见 ``SOURCE_*`` 常量）；
* ``warnings``：中文警告列表。

优先级：已有可靠书签 → 印刷目录（页码对齐 + 标题互证）→ 标题识别（必要时模型从候选里选取）
→ 按页导航。任何阶段证据不足都退回更保守的来源，不做猜测；模型返回的条目只能落在
候选集合内，不能编造标题或页码。
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass

Toc = list[list]
Decide = Callable[[list[dict]], list[dict]]

SOURCE_EXISTING = "已有书签"
SOURCE_PRINTED_TOC = "印刷目录"
SOURCE_HEADINGS = "标题识别"
SOURCE_MODEL = "模型辅助"
SOURCE_PAGE_NAV = "按页导航"

#: 交给模型筛选的候选上限
MAX_DECISION_CANDIDATES = 120

#: 至少多少条、覆盖多少个不同物理页才算「可靠章节」
_MIN_OUTLINE_ITEMS = 2
_MIN_OUTLINE_PAGES = 2

#: 模型建议层级可接受的取值范围（超出或非整数时保留候选的本地层级）
_MAX_OUTLINE_LEVEL = 6

_MAX_TITLE = 200
_MAX_HEADING_LEN = 80
_MAX_EVIDENCE_LINE = 120
_MAX_TOC_TITLE = 120

_WS_RE = re.compile(r"\s+")
_TITLE_EDGE_RE = re.compile(r"^[\s·．.…•・]+|[\s·．.…•・]+$")
_MATCH_STRIP_RE = re.compile(
    r"[\s·.．…•・,，。:：;；、!！?？\-—–_()（）\[\]【】\"'“”‘’/\\]+"
)
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")
_LEADER_RE = re.compile(r"[.．·…•・]{2,}")
_TOC_DOT_RE = re.compile(r"[.．·…•・]")
_STANDALONE_NUM_RE = re.compile(r"^[-–—]?\s*(\d{1,4})\s*[-–—]?$")
_HAVE_ALPHA_RE = re.compile(r"[^\W\d_]", re.UNICODE)
_SENTENCE_PUNCT_RE = re.compile(r"[。；;！!？?]")
_INLINE_COMMA_RE = re.compile(r"[，,]")
_CN_NUMERAL = "0-9０-９一二三四五六七八九十百千零〇两"
_CN_STRUCT_RE = re.compile(
    rf"^第\s*(?P<num>[{_CN_NUMERAL}]+)\s*(?P<unit>[章回篇部卷编节讲课])(?P<rest>.*)$"
)
_CN_NUMBERED_RE = re.compile(r"^[一二三四五六七八九十百]+[、.．]\s*\S")
_CN_PAREN_RE = re.compile(r"^[（(][一二三四五六七八九十百]+[）)]\s*\S")
_EN_NUM_WORD = (
    r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|"
    r"fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|hundred|"
    r"first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|last)"
)
_EN_STRUCT_RE = re.compile(
    r"^(?P<kw>chapter|part|section|unit|book|volume|lesson|lecture)\s+"
    rf"(?P<num>\d{{1,3}}|[ivxlcdm]{{1,8}}|{_EN_NUM_WORD})\b(?P<rest>.*)$",
    re.IGNORECASE,
)
_ARABIC_HEADING_RE = re.compile(
    r"^(?P<num>\d{1,3}(?:[.．]\d{1,3}){0,3})[.．]?\s+(?P<rest>\S.*)$"
)
_TOC_LINE_RE = re.compile(
    r"^(?P<title>.+?)[\s.．·…•・\-—–_]+(?P<page>\d{1,4}|[ivxlcdm]{1,8})\s*$",
    re.IGNORECASE,
)
_TOC_LEADER_LINE_RE = re.compile(
    r"^(?P<title>.+?)\s*(?:(?:[.．·…•・]\s*){2,}|\t+|\s{2,})\s*(?P<page>\d{1,4})\s*$"
)
_TOC_HEADER_KEYS = frozenset(
    {
        "目录", "目錄", "目次", "总目录", "contents", "tableofcontents",
        "briefcontents", "detailedcontents", "contentsataglance", "contentsinbrief",
    }
)
_STRUCTURAL_ONLY = frozenset(
    {
        "chapter", "part", "section", "unit", "book", "volume", "lesson", "lecture",
        "appendix", "appendices", "目录", "目次",
    }
)
_HEADING_SEPARATORS = " \t:：、.．-—–·"
_HEADING_UNIT_CHARS = frozenset("章回篇部卷编节讲课")
_PROSE_PARTICLES = frozenset("了的是在把被这那其之与和及等或")
_CN_MATTER_KEYWORDS = (
    "自序", "译者序", "再版前言", "第三版前言", "前言", "序言", "序", "引言", "导言",
    "绪论", "导论", "后记", "跋", "结语", "结论", "结束语", "附录", "参考文献",
    "致谢", "谢辞", "索引", "作者简介", "译者简介", "内容简介", "出版说明", "编者的话",
    "凡例", "体例说明", "缩写表", "符号表", "名词术语", "大事年表", "推荐序", "译后记",
)
_EN_MATTER_KEYWORDS = (
    "acknowledgements", "acknowledgments", "table of contents", "list of figures",
    "list of tables", "list of contributors", "about the author", "about the authors",
    "author's note", "translator's note", "further reading", "introduction", "preface",
    "foreword", "prologue", "epilogue", "conclusion", "afterword", "appendix",
    "appendices", "references", "bibliography", "index", "glossary", "notes",
    "summary", "abstract",
)
_CN_MATTER_RE = re.compile(
    "^(?:"
    + "|".join(re.escape(k) for k in sorted(_CN_MATTER_KEYWORDS, key=len, reverse=True))
    + r")(?:$|[\s:：\-—–·、].*$)"
)
_EN_MATTER_RE = re.compile(
    "^(?:"
    + "|".join(re.escape(k) for k in sorted(_EN_MATTER_KEYWORDS, key=len, reverse=True))
    + r")\b(?:$|[\s:：\-—–].*$)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------- 文本工具


def _clean_title(value: object) -> str:
    """规范化空白与全半角，保留原文字。非字符串返回空串。"""
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value).replace("\u3000", " ")
    text = _WS_RE.sub(" ", text).strip()
    text = _TITLE_EDGE_RE.sub("", text)
    return text[:_MAX_TITLE].strip()


def _match_key(value: str) -> str:
    """用于比较的宽松键：去空白、标点并转小写。"""
    text = unicodedata.normalize("NFKC", value).casefold()
    return _MATCH_STRIP_RE.sub("", text)


def _keys_match(left: str, right: str) -> bool:
    """宽松键的相等或强包含匹配（短串至少 3 字符、覆盖 60% 以上）。"""
    if not left or not right:
        return False
    if left == right:
        return True
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    if len(shorter) < 3:
        return False
    return shorter in longer and len(shorter) * 10 >= len(longer) * 6


def _split_lines(text: str) -> list[str]:
    return _LINE_BREAK_RE.split(text)


def _has_letters(text: str) -> bool:
    return bool(_HAVE_ALPHA_RE.search(text))


def _looks_like_sentence(text: str) -> bool:
    if len(text) > _MAX_HEADING_LEN:
        return True
    if _SENTENCE_PUNCT_RE.search(text):
        return True
    if text.endswith((".", "，", ",", "、", "：", ":")):
        return True
    return bool(_INLINE_COMMA_RE.search(text) and len(text) > 30)


# ---------------------------------------------------------------- 标题识别


def _is_toc_header(line: str) -> bool:
    key = _match_key(line)
    key = re.sub(r"\d+$", "", key)
    return key in _TOC_HEADER_KEYS


def _looks_like_toc_line(line: str) -> bool:
    """带点引导符或明显间隔、并以页码结尾的行，避免把目录行当作正文章节。"""
    return bool(_TOC_LEADER_LINE_RE.match(line))


def _is_matter_heading(text: str) -> bool:
    if len(text) > 60:
        return False
    if not (_CN_MATTER_RE.match(text) or _EN_MATTER_RE.match(text)):
        return False
    return not _looks_like_sentence(text)


def _heading_from_line(line: str) -> tuple[int, str] | None:
    """若整行是通用中英文结构标题，返回 ``(level, title)``；否则 None。"""
    text = _clean_title(line)
    if not text or len(text) > _MAX_HEADING_LEN:
        return None
    if _is_toc_header(text) or _looks_like_toc_line(text):
        return None
    if _looks_like_sentence(text):
        return None

    match = _CN_STRUCT_RE.match(text)
    if match:
        rest = match.group("rest")
        if rest and rest[0] not in _HEADING_SEPARATORS:
            # 「第一章绪论」这类无分隔写法只在很短且不像续写时接受。
            if (
                len(text) > 20
                or rest[0] in _HEADING_UNIT_CHARS
                or any(ch in _PROSE_PARTICLES for ch in rest)
            ):
                return None
        level = 2 if match.group("unit") == "节" else 1
        return level, text

    match = _EN_STRUCT_RE.match(text)
    if match:
        rest = match.group("rest")
        if rest and rest[0] not in _HEADING_SEPARATORS:
            return None
        level = 2 if match.group("kw").casefold() == "section" else 1
        return level, text

    if _is_matter_heading(text):
        return 1, text

    if _CN_NUMBERED_RE.match(text):
        return 2, text
    if _CN_PAREN_RE.match(text):
        return 3, text

    match = _ARABIC_HEADING_RE.match(text)
    if match:
        number = match.group("num")
        depth = number.count(".") + number.count("．") + 1
        return min(depth, 4), text
    return None


def _pattern_level(title: str) -> int | None:
    """仅按标题文字推断层级，供印刷目录条目使用。"""
    parsed = _heading_from_line(title)
    if parsed is not None:
        return parsed[0]
    return None


def _is_plausible_weak_title(text: str) -> bool:
    if not 2 <= len(text) <= 60:
        return False
    if not _has_letters(text):
        return False
    if _is_toc_header(text) or _looks_like_toc_line(text):
        return False
    if _looks_like_sentence(text):
        return False
    if "://" in text or "@" in text:
        return False
    if _STANDALONE_NUM_RE.match(text):
        return False
    return True


# ---------------------------------------------------------------- 输入归一化


def _normalize_pages(pages: object) -> tuple[list[str], list[list[str]]]:
    texts: list[str] = []
    headings: list[list[str]] = []
    if not isinstance(pages, (list, tuple)):
        return texts, headings
    for page in pages:
        if isinstance(page, dict):
            text = page.get("text", "")
            raw_headings = page.get("headings", [])
        else:
            text, raw_headings = "", []
        texts.append(text if isinstance(text, str) else "")
        if isinstance(raw_headings, str):
            raw_headings = [raw_headings]
        if not isinstance(raw_headings, (list, tuple)):
            raw_headings = []
        headings.append(
            [h for h in raw_headings if isinstance(h, str) and h.strip()]
        )
    return texts, headings


# ---------------------------------------------------------------- 层级与可靠性


def _normalize_levels(items: list[list]) -> None:
    """就地修正层级：首项为 1，之后只能逐个加深，消除非法跳级。"""
    if not items:
        return
    first_level = int(items[0][0])
    shift = max(0, first_level - 1)
    prev = 1
    for index, item in enumerate(items):
        level = int(item[0])
        if index == 0:
            level = 1
        else:
            level = max(1, level - shift)
            level = min(level, prev + 1)
        item[0] = level
        prev = level


def _is_reliable(items: list[list]) -> bool:
    if len(items) < _MIN_OUTLINE_ITEMS:
        return False
    return len({int(item[2]) for item in items}) >= _MIN_OUTLINE_PAGES


# ---------------------------------------------------------------- 已有书签


def _existing_outline(
    existing: object, page_count: int, warnings: list[str]
) -> list[list] | None:
    """验证并采用已有书签；不可靠或为空时返回 None。"""
    if not isinstance(existing, (list, tuple)) or not existing:
        return None
    total = len(existing)
    valid: list[list] = []
    dropped = 0
    for raw in existing:
        if not isinstance(raw, (list, tuple)) or len(raw) < 3:
            dropped += 1
            continue
        level_raw, title_raw, page_raw = raw[0], raw[1], raw[2]
        if isinstance(level_raw, bool) or not isinstance(level_raw, int) or level_raw < 1:
            dropped += 1
            continue
        if isinstance(page_raw, bool) or not isinstance(page_raw, int):
            dropped += 1
            continue
        title = _clean_title(title_raw)
        if not title or page_raw < 1 or page_raw > page_count:
            dropped += 1
            continue
        valid.append([level_raw, title, page_raw])

    if dropped:
        warnings.append(
            f"已有书签中有 {dropped} 项无效（标题为空或页码越界），已忽略。"
        )
    if not valid or len(valid) * 2 < total:
        warnings.append(
            f"已有书签可用项过少（{len(valid)}/{total}），未采用已有书签。"
        )
        return None

    deduped: list[list] = []
    seen: set[tuple[int, str]] = set()
    for item in valid:
        key = (int(item[2]), _match_key(item[1]))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    if len(deduped) != len(valid):
        warnings.append(f"已有书签中有 {len(valid) - len(deduped)} 项重复，已去重。")
    if not deduped:
        return None
    _normalize_levels(deduped)
    return deduped


# ---------------------------------------------------------------- 印刷目录


@dataclass(slots=True)
class _TocEntry:
    title: str
    printed: int | None
    roman: bool
    indent: int
    leader: bool
    level: int = 1
    order: int = 0


@dataclass(slots=True)
class _TocPageStat:
    entries: list[_TocEntry]
    header: bool
    meaningful: int


def _parse_toc_line(raw: str) -> _TocEntry | None:
    expanded = raw.expandtabs(4)
    stripped = expanded.strip()
    if not stripped or _is_toc_header(stripped):
        return None
    match = _TOC_LINE_RE.match(stripped)
    if not match:
        return None
    title = _clean_title(match.group("title"))
    if not title or len(title) > _MAX_TOC_TITLE or not _has_letters(title):
        return None
    if _looks_like_sentence(title):
        return None
    if _match_key(title) in _STRUCTURAL_ONLY:
        # 「Chapter 1」「Part I」这样的分组标题不是「标题 + 页码」。
        return None
    token = match.group("page")
    separator = stripped[match.end("title"):match.start("page")]
    leader = bool(_TOC_DOT_RE.search(separator))
    if token.isdigit():
        printed: int | None = int(token)
        roman = False
    else:
        printed = None
        roman = True
    indent = len(expanded) - len(expanded.lstrip())
    return _TocEntry(title, printed, roman, indent, leader)


def _scan_toc_candidate(text: str) -> _TocPageStat:
    entries: list[_TocEntry] = []
    header = False
    meaningful = 0
    for raw in _split_lines(text):
        stripped = raw.strip()
        if not stripped:
            continue
        if _is_toc_header(stripped):
            header = True
            continue
        if _STANDALONE_NUM_RE.match(stripped):
            continue
        meaningful += 1
        entry = _parse_toc_line(raw)
        if entry is not None:
            entries.append(entry)
    return _TocPageStat(entries, header, meaningful)


def _detect_toc_pages(
    texts: list[str],
) -> tuple[list[bool], list[_TocPageStat]]:
    stats = [_scan_toc_candidate(text) for text in texts]
    flags = [False] * len(texts)
    frontier = max(30, len(texts) // 3)
    for index, stat in enumerate(stats):
        if stat.header:
            # 明确写着目录/Contents 的页面不当作正文标题来源，即使目录行未解析出页码。
            flags[index] = True
        if not stat.entries:
            continue
        ratio = len(stat.entries) / max(1, stat.meaningful)
        leaders = sum(1 for entry in stat.entries if entry.leader)
        if stat.header and len(stat.entries) >= 2 and ratio >= 0.4:
            flags[index] = True
        elif index < frontier and len(stat.entries) >= 4 and ratio >= 0.5 and leaders >= 2:
            flags[index] = True
        elif len(stat.entries) >= 6 and ratio >= 0.7 and leaders >= 3:
            flags[index] = True

    # 目录续页：紧邻目录页、且仍有成批「标题 + 页码」行的页面。
    changed = True
    while changed:
        changed = False
        for index in range(len(texts) - 1):
            if not flags[index] or flags[index + 1]:
                continue
            stat = stats[index + 1]
            if not stat.entries:
                continue
            ratio = len(stat.entries) / max(1, stat.meaningful)
            if len(stat.entries) >= 3 and ratio >= 0.5:
                flags[index + 1] = True
                changed = True
    return flags, stats


def _assign_toc_levels(entries: list[_TocEntry]) -> None:
    tiers: dict[int, int] = {}
    for indent in sorted({entry.indent for entry in entries}):
        tiers[indent] = min(3, len(tiers) + 1)
    for entry in entries:
        level = _pattern_level(entry.title)
        entry.level = level if level is not None else tiers.get(entry.indent, 1)


def _collect_toc_entries(
    stats: list[_TocPageStat], flags: list[bool]
) -> list[_TocEntry]:
    entries: list[_TocEntry] = []
    order = 0
    for index, flag in enumerate(flags):
        if not flag:
            continue
        for entry in stats[index].entries:
            entry.order = order
            order += 1
            entries.append(entry)
    _assign_toc_levels(entries)
    return entries


def _match_flat(
    title_key: str,
    flat: list[tuple[str, int]],
    exact: dict[str, set[int]],
) -> set[int]:
    pages = set(exact.get(title_key, ()))
    title_length = len(title_key)
    for key, page in flat:
        if page in pages:
            continue
        key_length = len(key)
        if title_length > key_length:
            if key_length * 10 < title_length * 6:
                continue
        elif title_length * 10 < key_length * 6:
            continue
        if _keys_match(title_key, key):
            pages.add(page)
    return pages


def _build_evidence(
    texts: list[str], headings: list[list[str]], toc_flags: list[bool]
) -> tuple[
    list[tuple[str, int]], list[tuple[str, int]], dict[str, set[int]], dict[str, set[int]]
]:
    """构造非目录页的强/弱标题证据索引（页码 1-based）。"""
    strong_flat: list[tuple[str, int]] = []
    weak_flat: list[tuple[str, int]] = []
    strong_exact: dict[str, set[int]] = defaultdict(set)
    weak_exact: dict[str, set[int]] = defaultdict(set)

    for index, text in enumerate(texts):
        if toc_flags[index]:
            continue
        page = index + 1
        strong_keys: list[str] = []
        weak_keys: list[str] = []

        def add_strong(line: str) -> None:
            clean = _clean_title(line)
            if not clean or len(clean) > _MAX_EVIDENCE_LINE or not _has_letters(clean):
                return
            key = _match_key(clean)
            if key and key not in strong_keys:
                strong_keys.append(key)

        for hint in headings[index]:
            add_strong(hint)
        lines = _split_lines(text)
        for line in lines:
            clean = _clean_title(line)
            if not clean or len(clean) > _MAX_EVIDENCE_LINE:
                continue
            if _heading_from_line(clean) is not None:
                add_strong(clean)

        count = 0
        for line in lines:
            clean = _clean_title(line)
            if not clean:
                continue
            count += 1
            if count > 3:
                break
            if not _has_letters(clean):
                continue
            key = _match_key(clean)
            if not key or key in strong_keys or key in weak_keys:
                continue
            weak_keys.append(key)

        for key in strong_keys:
            strong_flat.append((key, page))
            strong_exact[key].add(page)
        for key in weak_keys:
            weak_flat.append((key, page))
            weak_exact[key].add(page)

    return strong_flat, weak_flat, dict(strong_exact), dict(weak_exact)


def _footer_offset_votes(texts: list[str], toc_flags: list[bool], printed=None) -> Counter:
    """从页首/页尾单独成行的印刷页码推断「物理页 - 印刷页」偏移。"""
    votes: Counter = Counter()
    for index, text in enumerate(texts):
        if toc_flags[index]:
            continue
        if printed is not None:
            number = printed[index]
            if type(number) is int and 1 <= number <= 9999:
                votes[index + 1 - number] += 1
            continue
        lines = [line.strip() for line in _split_lines(text) if line.strip()]
        if not lines:
            continue
        seen: set[int] = set()
        for line in (lines[0], lines[-1]):
            match = _STANDALONE_NUM_RE.match(line)
            if not match:
                continue
            number = int(match.group(1))
            if not 1 <= number <= 9999:
                continue
            offset = (index + 1) - number
            if offset not in seen:
                seen.add(offset)
                votes[offset] += 1
    return votes


def _format_pages(pages: list[int]) -> str:
    values = sorted(set(pages))
    if not values:
        return ""
    parts: list[str] = []
    start = previous = values[0]
    for page in values[1:]:
        if page == previous + 1:
            previous = page
            continue
        parts.append(str(start) if start == previous else f"{start}–{previous}")
        start = previous = page
    parts.append(str(start) if start == previous else f"{start}–{previous}")
    return "、".join(parts)


def _outline_from_printed_toc(
    entries: list[_TocEntry],
    texts: list[str],
    headings: list[list[str]],
    toc_flags: list[bool],
    warnings: list[str],
    printed=None,
) -> list[list] | None:
    """把印刷目录条目映射到物理页；映射不可靠时返回 None（绝不硬猜）。"""
    page_count = len(texts)
    toc_pages = [index + 1 for index, flag in enumerate(toc_flags) if flag]
    page_label = _format_pages(toc_pages)

    strong_flat, weak_flat, strong_exact, weak_exact = _build_evidence(
        texts, headings, toc_flags
    )
    cache: dict[str, tuple[set[int], set[int]]] = {}

    def matched(title: str) -> tuple[set[int], set[int]]:
        key = _match_key(title)
        if key not in cache:
            strong_pages = _match_flat(key, strong_flat, strong_exact)
            weak_pages = _match_flat(key, weak_flat, weak_exact) - strong_pages
            cache[key] = (strong_pages, weak_pages)
        return cache[key]

    def unique_page(title: str) -> int | None:
        strong_pages, weak_pages = matched(title)
        if len(strong_pages) == 1:
            return next(iter(strong_pages))
        if not strong_pages and len(weak_pages) == 1:
            return next(iter(weak_pages))
        return None

    # 1) 用「标题在物理页上唯一出现」的条目投票推断印刷页与物理页的偏移。
    votes: Counter = Counter()
    matched_count = 0
    for entry in entries:
        if entry.printed is None:
            continue
        physical = unique_page(entry.title)
        if physical is None:
            continue
        matched_count += 1
        votes[physical - entry.printed] += 1
    offset: int | None = None
    offset_from_footer = False
    if votes and matched_count >= 2:
        ranked = votes.most_common(2)
        best, count = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else 0
        if count >= 2 and count > second and count * 2 >= matched_count:
            offset = best

    # 2) 标题有歧义时，退而用页眉/页脚单独成行的印刷页码定位，再逐条标题复核。
    if offset is None:
        foot = _footer_offset_votes(texts, toc_flags, printed)
        if foot:
            ranked = foot.most_common(2)
            best, count = ranked[0]
            second = ranked[1][1] if len(ranked) > 1 else 0
            if count >= 3 and count > second and count * 2 >= sum(foot.values()):
                offset = best
                offset_from_footer = True

    # 3) 页码对齐 + 标题互证；罗马数字或无页码条目只接受标题唯一确认。
    accepted: list[tuple[int, _TocEntry]] = []
    rejected = 0
    for entry in entries:
        page: int | None = None
        if entry.printed is not None:
            if offset is not None:
                predicted = entry.printed + offset
                if 1 <= predicted <= page_count and not toc_flags[predicted - 1]:
                    strong_pages, weak_pages = matched(entry.title)
                    if predicted in strong_pages or predicted in weak_pages:
                        page = predicted
        else:
            candidate = unique_page(entry.title)
            if candidate is not None and not toc_flags[candidate - 1]:
                page = candidate
        if page is None:
            rejected += 1
        else:
            accepted.append((page, entry))

    if not accepted:
        if offset is None:
            warnings.append(
                f"检测到印刷目录页（第 {page_label} 页），但目录页码与正文标题无法可靠互证，已忽略目录条目。"
            )
            return None
        warnings.append(
            f"印刷目录页（第 {page_label} 页）的条目均未能与正文标题互相印证，已忽略。"
        )
        return None

    if offset is None:
        warnings.append(
            f"印刷目录页（第 {page_label} 页）的页码未能与正文标题可靠对齐，"
            f"仅采用可由标题唯一确认的 {len(accepted)} 项。"
        )
    else:
        if offset_from_footer:
            warnings.append(
                "印刷目录页码依据页面上的印刷页码对齐（标题逐条复核），请人工抽查。"
            )
        if rejected:
            warnings.append(
                f"印刷目录中有 {rejected} 项未能与正文标题互相印证，已忽略。"
            )

    accepted.sort(key=lambda pair: (pair[0], pair[1].order))
    items: list[list] = []
    seen: set[tuple[int, str]] = set()
    duplicates = 0
    for page, entry in accepted:
        key = (page, _match_key(entry.title))
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        items.append([entry.level, entry.title, page])
    if duplicates:
        warnings.append(f"印刷目录中有 {duplicates} 项重复，已去重。")
    _normalize_levels(items)
    if not _is_reliable(items):
        warnings.append(
            f"印刷目录中可靠条目不足（{len(items)} 项），已改用本地标题识别。"
        )
        return None
    return items


# ---------------------------------------------------------------- 标题候选


@dataclass(slots=True)
class _Candidate:
    page: int
    title: str
    level: int
    strong: bool
    from_hint: bool
    order: int


def _collect_heading_candidates(
    texts: list[str], headings: list[list[str]], toc_flags: list[bool]
) -> tuple[list[_Candidate], list[_Candidate]]:
    strong: list[_Candidate] = []
    weak: list[_Candidate] = []
    for index, text in enumerate(texts):
        if toc_flags[index]:
            continue
        page = index + 1
        order = 0
        for raw in _split_lines(text):
            clean = _clean_title(raw)
            if not clean:
                continue
            order += 1
            parsed = _heading_from_line(clean)
            if parsed is not None:
                strong.append(_Candidate(page, parsed[1], parsed[0], True, False, order))
        for hint in headings[index]:
            clean = _clean_title(hint)
            if not clean or len(clean) > _MAX_TOC_TITLE:
                continue
            order += 1
            if _is_toc_header(clean) or _looks_like_toc_line(clean):
                continue
            parsed = _heading_from_line(clean)
            if parsed is not None:
                strong.append(_Candidate(page, parsed[1], parsed[0], True, True, order))
            elif _is_plausible_weak_title(clean):
                weak.append(_Candidate(page, clean, 1, False, True, order))

    # 同一标题在多个物理页出现（书眉/总书名）只保留一处：若大字号提示唯一定位则取该页，
    # 否则取最早出现页；这避免把每页重复的页眉当成章节。
    groups: dict[str, list[_Candidate]] = {}
    for candidate in strong:
        key = _match_key(candidate.title)
        if key:
            groups.setdefault(key, []).append(candidate)
    strong_by_title: list[_Candidate] = []
    for group in groups.values():
        hint_pages = {candidate.page for candidate in group if candidate.from_hint}
        if len(hint_pages) == 1:
            chosen_page = next(iter(hint_pages))
            chosen = min(
                (c for c in group if c.page == chosen_page), key=lambda c: c.order
            )
        else:
            chosen = min(group, key=lambda c: (c.page, c.order))
        strong_by_title.append(chosen)
    strong_by_title.sort(key=lambda c: (c.page, c.order))

    strong_keys = set(groups)
    strong_by_page: dict[int, list[str]] = defaultdict(list)
    for candidate in strong_by_title:
        strong_by_page[candidate.page].append(_match_key(candidate.title))

    weak_groups: dict[str, list[_Candidate]] = {}
    for candidate in weak:
        key = _match_key(candidate.title)
        if not key or key in strong_keys:
            continue
        weak_groups.setdefault(key, []).append(candidate)
    weak_by_title: list[_Candidate] = []
    for key, group in weak_groups.items():
        pages = {candidate.page for candidate in group}
        if len(pages) != 1:
            continue
        chosen = min(group, key=lambda c: c.order)
        if any(
            _keys_match(key, strong_key)
            for strong_key in strong_by_page.get(chosen.page, ())
        ):
            continue
        weak_by_title.append(chosen)
    weak_by_title.sort(key=lambda c: (c.page, c.order))
    return strong_by_title, weak_by_title


def _to_toc(candidates: list[_Candidate]) -> list[list]:
    items = [[candidate.level, candidate.title, candidate.page] for candidate in candidates]
    _normalize_levels(items)
    return items


def _decision_candidates(
    strong: list[_Candidate], weak: list[_Candidate], warnings: list[str]
) -> list[_Candidate] | None:
    """返回可提交模型的完整候选；超过上限时整体跳过决策，绝不丢强候选。"""
    ordered = sorted(strong + weak, key=lambda c: (c.page, c.order))
    if len(ordered) > MAX_DECISION_CANDIDATES:
        warnings.append(
            f"候选标题共 {len(ordered)} 项，超过 {MAX_DECISION_CANDIDATES} 项上限，"
            "已跳过模型辅助（不截断候选），采用本地识别结果。"
        )
        return None
    return ordered


def _valid_model_level(value: object) -> int | None:
    """模型建议的层级只有 1.._MAX_OUTLINE_LEVEL 的整数才被采纳。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 1 <= value <= _MAX_OUTLINE_LEVEL else None


def _decide_select(
    candidates: list[_Candidate],
    decide: Callable[[list[dict]], list[dict]],
    warnings: list[str],
) -> list[_Candidate] | None:
    """调用一次模型并严格回验；异常/格式错误返回 None。"""
    payload = [
        {"page": c.page, "title": c.title, "level": c.level} for c in candidates
    ]
    try:
        if not callable(decide):
            raise TypeError("decide is not callable")
        result = decide(payload)
    except Exception:  # 模型/网络/回调异常一律降级本地，警告不泄露原始内容。
        warnings.append("模型辅助生成目录失败，已降级为本地识别结果。")
        return None
    if not isinstance(result, (list, tuple)):
        warnings.append("模型返回的目录格式无效，已降级为本地识别结果。")
        return None

    index: dict[tuple[int, str], _Candidate] = {
        (c.page, _match_key(c.title)): c for c in candidates
    }
    picked: dict[tuple[int, str], _Candidate] = {}
    invalid = 0
    for raw in result:
        if not isinstance(raw, dict):
            invalid += 1
            continue
        page = raw.get("page")
        title = raw.get("title")
        if (
            isinstance(page, bool)
            or not isinstance(page, int)
            or not isinstance(title, str)
        ):
            invalid += 1
            continue
        candidate = index.get((page, _match_key(title)))
        if candidate is None:
            invalid += 1
            continue
        # 页码与标题以候选为准；层级可采纳模型建议，但必须在合法范围内，否则保留本地值。
        level = _valid_model_level(raw.get("level"))
        if level is not None and level != candidate.level:
            candidate = _Candidate(
                candidate.page,
                candidate.title,
                level,
                candidate.strong,
                candidate.from_hint,
                candidate.order,
            )
        key = (candidate.page, _match_key(candidate.title))
        if key not in picked:
            picked[key] = candidate
    if invalid:
        warnings.append(
            f"模型返回的 {invalid} 项目录无效或不在候选中（不得编造标题和页码），已忽略。"
        )
    return sorted(picked.values(), key=lambda c: (c.page, c.order))


# ---------------------------------------------------------------- 按页导航与入口


def _page_navigation(page_count: int, warnings: list[str]) -> list[list]:
    warnings.append(
        "未找到可靠的章节标题，已生成按页导航书签（每页一项），请人工复核。"
    )
    if page_count <= 0:
        return [[1, "第 1 页", 1]]
    return [[1, f"第 {page} 页", page] for page in range(1, page_count + 1)]


def build_outline(
    pages: list[dict],
    existing: list[list],
    decide: Callable[[list[dict]], list[dict]] | None = None,
) -> tuple[list[list], str, list[str]]:
    """生成目录，返回 ``(toc, 来源短名, 中文警告列表)``。

    ``toc`` 保证非空、页码在 ``1..len(pages)``、层级从 1 开始且不跳级，可直接写入
    PyMuPDF ``set_toc``；即使 ``pages`` 为空也会返回占位的单页导航并给出警告。
    """
    warnings: list[str] = []
    texts, headings = _normalize_pages(pages)
    page_count = len(texts)

    # 1) 已有可靠书签优先。
    existing_toc = _existing_outline(existing, page_count, warnings)
    if existing_toc is not None:
        return existing_toc, SOURCE_EXISTING, warnings

    # 2) 印刷目录：页码对齐 + 标题互证，绝不把目录页当正文。
    toc_flags, toc_stats = _detect_toc_pages(texts)
    if any(toc_flags):
        entries = _collect_toc_entries(toc_stats, toc_flags)
        if entries:
            # 自动转换已经分离页眉页脚，只把专门确认的印刷页码用于偏移投票。
            printed = ([p.get('printed') for p in pages]
                       if all(isinstance(p, dict) and 'printed' in p for p in pages) else None)
            printed_toc = _outline_from_printed_toc(
                entries, texts, headings, toc_flags, warnings, printed
            )
            if printed_toc is not None:
                return printed_toc, SOURCE_PRINTED_TOC, warnings

    # 3) 标题识别；模型只能从候选（含弱标题）中选取，异常时降级本地。
    strong, weak = _collect_heading_candidates(texts, headings, toc_flags)
    local_toc = _to_toc(strong)
    local_reliable = _is_reliable(local_toc)
    if decide is not None and (strong or weak):
        candidates = _decision_candidates(strong, weak, warnings)
        if candidates is not None:
            picked = _decide_select(candidates, decide, warnings)
            if picked:
                model_toc = _to_toc(picked)
                if _is_reliable(model_toc):
                    return model_toc, SOURCE_MODEL, warnings
                warnings.append("模型选出的标题不足以构成可靠目录，已降级为本地识别结果。")
            elif picked is not None:
                warnings.append("模型未选出可用标题，已降级为本地识别结果。")
    if local_reliable:
        return local_toc, SOURCE_HEADINGS, warnings

    # 4) 无可靠章节：明确标示的按页导航。
    return _page_navigation(page_count, warnings), SOURCE_PAGE_NAV, warnings
