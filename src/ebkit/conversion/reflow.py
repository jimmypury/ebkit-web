"""按阅读顺序把逐行文字与图/表/公式区域重排为可重排文本块。

坐标均为 PyMuPDF 页面坐标（原点左上，y 向下），不读写文件。调用方传入
``lines``（文字、字号、页面 bbox）、已定位的 ``regions`` 和页面矩形，返回
按阅读顺序排列的块：区域字典原样出现；文字块形如
``{"kind": "paragraph" | "heading" | "caption" | "list" | "code", "text": str}``。

启发式边界（按“精简可维护”取舍）：

* 先过滤落在图/表/公式区域里的文字：文字中心在区域内且至少一半面积重叠，
  或 75% 以上面积重叠。只有少量相交的外部正文会保留。
* 只有页面左右各有成片文字、栏间无文字跨越时才按明确的双栏排序：全宽元素
  上方、栏内先左后右、下方再全宽；其余情况按单栏从上到下。
* 标题来自 ``headings`` 文本提示、明显大于正文字号、或章节/小节编号开头；
  图注（图/表/式/Figure/Table 等）按标签与邻近区域判断；列表按行首标记；
  代码按行首关键字/赋值/调用与缩进等特征。不确定时按普通段落处理。
* 段内强制换行用 :func:`join_text` 合并（英文补空格、中文不加空格、行末
  断词去连字符、保留 U+E000–U+F8FF 行内数学占位字符）。列表每个条目一个
  ``list`` 块；代码块用换行保留行结构。
* 可选 ``text_regions`` 是版面模型给出的正文段落框：框内的多个段内行强制
  合并；分属不同框的行不合并；框外行仍按启发式处理。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import fitz

__all__ = ["compose_blocks", "join_text"]

# 表意文字、假名、谚文、CJK 标点/全角形式和私用区：拼接时两侧都不加空格。
_WIDE = (
    "\u2e80-\u9fff\u3000-\u303f\u3040-\u30ff\uac00-\ud7af"
    "\uf900-\ufaff\ufe30-\ufe4f\uff00-\uffef\ue000-\uf8ff"
)
_WIDE_RE = re.compile(f"[{_WIDE}]")
_SPACE_RE = re.compile(r"\s+")

_CLOSING = ",.;:!?%)]}>，。；：！？）】》”’…"
_OPENING = "([{<（【《“‘"
_SOFT_HYPHEN = "\u00ad"

_CAPTION_RE = re.compile(
    r"^(?P<label>(?:Figure|Fig\.?|Table|Tab\.?|Equation|Eq\.?)(?![A-Za-z])|[图表式])\s*"
    r"(?P<num>[（(]?\s*(?:\d+(?:[.\-–—]\d+)*|[一二三四五六七八九十]+)\s*[)）]?)"
    r"(?P<rest>.*)$",
    re.IGNORECASE,
)
_CHAPTER_RE = re.compile(
    r"^(?:第\s*[0-9一二三四五六七八九十百千万两〇]+\s*[章卷部篇节]"
    r"|(?:Chapter|Part|Book|Section)\s+(?:\d+|[IVXLCDM]+)\b)"
    r"(?:$|[\s:：.、．\-—])",
    re.IGNORECASE,
)
_SECTION_RE = re.compile(r"^\d+(?:\.\d+){1,3}\.?\s+\S")
_LIST_RE = re.compile(
    r"^\s{0,8}(?:"
    r"[•●○◦▪▫■□◆◇·‣⁃※→]\s*"
    r"|[-–—*]\s+"
    r"|\d{1,3}\s*[.)、．）]\s*(?!\d)"
    r"|[A-Za-z][.)]\s+"
    r"|[ivxlcdm]{1,4}[.)]\s+"
    r"|[一二三四五六七八九十百]+[、.．)）]\s*"
    r"|[（(]\s*(?:\d{1,3}|[A-Za-z]|[一二三四五六七八九十百]+|[ivxlcdm]+)\s*[)）]\s*"
    r"|[\u2460-\u2473\u3251-\u325f\u32b1-\u32bf]\s*"
    r")"
)
_TERMINAL_RE = re.compile(r"[.!?。！？…][\"'”’」』）)\]】]*$")

_CODE_KEYWORD_RE = re.compile(
    r"^(?:def\s+\w+\s*\(|class\s+\w+\s*[:(]|import\s+[\w.]+(?:\s+as\s+\w+)?\s*$|"
    r"from\s+[\w.]+\s+import\s+|return\b|yield\b|raise\b|assert\b|"
    r"pass\b|break\b|continue\b|"
    r"if\s*\(|elif\s*\(|if\s+\S.*:\s*$|elif\s+\S.*:\s*$|"
    r"for\s*\(|for\s+\w+\s+in\s+\S.*:\s*$|while\s*\(|while\s+\S.*:\s*$|"
    r"with\s+[\w.]+\s*(?:as\s+\w+)?\s*:\s*$|else\s*[:{]|try\s*:|except\b|"
    r"finally\s*:|function\s+\w+\s*\(|(?:const|let|var)\s+\w+\s*=|"
    r"public\s+|private\s+|protected\s+|static\s+|void\s+\w+\s*\(|"
    r"#include\b|#define\b|#pragma\b|using\s+namespace\b|"
    r"SELECT\b.+\bFROM\b|INSERT\s+INTO\b|UPDATE\s+\w+\s+SET\b|"
    r"DELETE\s+FROM\b|CREATE\s+(?:TABLE|INDEX|VIEW)\b|DROP\s+TABLE\b)"
)
_CODE_OPERATOR_RE = re.compile(r"(?:=>|->|::|==|!=|<=|>=|&&|\|\||:=|\+=|-=|\*=|/=)")
_CODE_CALL_RE = re.compile(r"^[A-Za-z_][\w.]*\s*\([^)]*\)\s*;?\s*$")
_CODE_ASSIGN_RE = re.compile(r"^[A-Za-z_][\w.\[\]]*\s*=\s*[^=]")
_CODE_HINT_RE = re.compile(r"[(){}\[\]=;<>+*/%&|]")
_CODE_LEXICAL_RE = re.compile(r"^(?:>>>|\$ |PS> |#include|#define)")


@dataclass
class _Line:
    text: str
    raw: str
    size: float
    box: fitz.Rect
    heading_hint: bool = False
    hint: str | None = None
    group: int | None = None


@dataclass
class _Region:
    data: dict
    box: fitz.Rect


def join_text(left: str, right: str) -> str:
    """连接两段因换行（或跨页）被拆开的文字，去掉接缝空白。

    英文单词之间补一个空格；中文、全角标点或私用区数学占位符与任一侧相邻时
    不加空格；行末 ``-`` 后接小写 ASCII 字母时按断词去掉连字符，大写/数字/
    中文开头则保留连字符；软连字符 ``U+00AD`` 总是删除。不增删其他字符。
    """
    l = left.strip()
    r = right.strip()
    if not l:
        return r
    if not r:
        return l
    if l.endswith(_SOFT_HYPHEN):
        return l.rstrip(_SOFT_HYPHEN) + r
    lc, rc = l[-1], r[0]
    if (
        lc == "-"
        and not l.endswith("--")
        and len(l) >= 2
        and l[-2].isalnum()
        and rc.isascii()
        and rc.islower()
    ):
        return l[:-1] + r
    if _WIDE_RE.match(lc) or _WIDE_RE.match(rc):
        return l + r
    if rc in _CLOSING or lc in _OPENING or lc in "-–—/":
        return l + r
    return l + " " + r


def compose_blocks(
    lines: list[tuple[str, float, fitz.Rect]],
    regions: list[dict],
    page_rect: fitz.Rect,
    headings: list[str],
    *,
    text_regions: list[fitz.Rect] | None = None,
    capture_bounds: bool = False,
) -> list[dict]:
    """把一页的逐行文字与已定位区域合成为按阅读顺序排列的块。

    ``lines`` 的每项为 ``(文字, 字号, 页面 bbox)``，可来自原生文字或 OCR，
    顺序不限；``regions`` 的每项含 ``kind``（figure/table/formula）与 ``box``
    （可带其他字段），输出的区域字典与输入为同一对象。``headings`` 是标题
    文字提示（如目录标题或页面抽出的显著行），用于把字号信息不可靠的标题
    从正文中分离。所有非空且不属于区域的文字都会进入某个文字块，不会被吞掉。
    ``text_regions`` 为可选的正文段落框（如版面模型的段落检测结果），同一框内
    的正文行合并为一个段落，不同框之间不会被强行合并。
    """
    page = fitz.Rect(page_rect)
    prepared = _prepare_regions(regions, page)
    parsed = _prepare_lines(lines, prepared)
    if not parsed and not prepared:
        return []
    _assign_text_regions(parsed, text_regions, page)

    layout = _detect_columns(parsed, page)
    items: list[_Line | _Region] = [*parsed, *(r for _, r in prepared)]
    segments = _build_segments(items, layout)
    segments = [_merge_fragments(seg) for seg in segments]

    hints = {_squash(h) for h in headings or () if _squash(h)}
    _mark_heading_hints(segments, hints)
    body_size = _body_size([l for seg in segments for l in seg if isinstance(l, _Line)])
    page_gap = _typical_gap([l for l in parsed])

    blocks: list[dict] = []
    for segment in segments:
        flow = _Flow.of(segment)
        typical_gap = _typical_gap(segment)
        if typical_gap <= 0:
            typical_gap = page_gap  # 短片段样本不足时借用整页行距
        _compose_segment(
            segment,
            flow=flow,
            typical_gap=typical_gap,
            body_size=body_size,
            regions=prepared,
            blocks=blocks,
            capture_bounds=capture_bounds,
        )
    return blocks


@dataclass(frozen=True)
class _Columns:
    split: float
    left_edge: float
    right_edge: float
    tol: float


def _prepare_regions(
    regions: list[dict], page: fitz.Rect
) -> list[tuple[fitz.Rect, _Region]]:
    """转换区域 bbox 并保留原字典；坐标损坏的区域放在页末仍原样输出。"""
    result: list[tuple[fitz.Rect, _Region]] = []
    for data in regions or ():
        try:
            box = fitz.Rect(data.get("box"))
            if box.is_infinite:
                raise ValueError
        except Exception:
            box = fitz.Rect(page.x0, page.y1, page.x0, page.y1)
        result.append((box, _Region(data=data, box=box)))
    return result


def _prepare_lines(
    lines: list[tuple[str, float, fitz.Rect]],
    regions: list[tuple[fitz.Rect, _Region]],
) -> list[_Line]:
    parsed: list[_Line] = []
    for raw_text, raw_size, raw_box in lines or ():
        text = _clean_text(raw_text)
        if not text:
            continue
        try:
            box = fitz.Rect(raw_box)
        except Exception:
            continue
        if box.is_infinite:
            continue
        raw = str(raw_text).replace("\r", " ").replace("\n", " ").rstrip()
        try:
            size = float(raw_size)
        except (TypeError, ValueError):
            size = 0.0
        if not size > 0 or size != size:  # 0、负数、NaN 用行高兜底
            size = box.height if box.height > 0 else 1.0
        if any(_covered_by_region(box, rbox) for rbox in (b for b, _ in regions)):
            continue
        parsed.append(_Line(text=text, raw=raw, size=size, box=box))
    return parsed


def _assign_text_regions(
    lines: list[_Line], text_regions: list[fitz.Rect] | None, page: fitz.Rect
) -> None:
    """把每行归入与其重叠最多的正文段落框；无法判定归属的行保持 None。"""
    boxes: list[fitz.Rect] = []
    for raw in text_regions or ():
        try:
            box = fitz.Rect(raw) & page
        except Exception:
            continue
        if box.is_infinite or box.is_empty:
            continue
        boxes.append(box)
    if not boxes:
        return
    for line in lines:
        area = line.box.get_area()
        best: int | None = None
        best_ratio = 0.0
        for index, box in enumerate(boxes):
            if area > 0:
                ratio = (line.box & box).get_area() / area
            else:
                inside = box.contains(fitz.Point(_cx(line.box), _cy(line.box)))
                ratio = 1.0 if inside else 0.0
            if ratio > best_ratio:
                best, best_ratio = index, ratio
        if best is not None and best_ratio >= 0.5:
            line.group = best


def _covered_by_region(box: fitz.Rect, region_box: fitz.Rect) -> bool:
    """文字是否属于区域内的重复文字；只擦边的外部正文返回 False。"""
    if region_box.get_area() <= 0:
        return False
    center_x, center_y = _cx(box), _cy(box)
    center_in = (
        region_box.x0 <= center_x <= region_box.x1
        and region_box.y0 <= center_y <= region_box.y1
    )
    area = box.get_area()
    if area <= 0:
        return center_in
    ratio = (box & region_box).get_area() / area
    return ratio >= 0.75 or (center_in and ratio >= 0.5)


def _clean_text(text: object) -> str:
    t = str(text).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    return _SPACE_RE.sub(" ", t).strip()


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _cx(box: fitz.Rect) -> float:
    return (box.x0 + box.x1) / 2


def _cy(box: fitz.Rect) -> float:
    return (box.y0 + box.y1) / 2


def _reading_order(items: list) -> list:
    """按行（同一基线的片段）从上到下、行内从左到右排序。"""
    ordered = sorted(items, key=lambda it: (_cy(it.box), it.box.x0))
    rows: list[list] = []
    for item in ordered:
        if rows:
            first = rows[-1][0]
            min_h = min(item.box.height, first.box.height)
            if min_h > 0 and abs(_cy(item.box) - _cy(first.box)) <= 0.5 * min_h:
                rows[-1].append(item)
                continue
        rows.append([item])
    result: list = []
    for row in rows:
        result.extend(sorted(row, key=lambda it: it.box.x0))
    return result


def _detect_columns(lines: list[_Line], page: fitz.Rect) -> _Columns | None:
    """只在左右两侧都有成片文字且栏间干净时判定为双栏。"""
    if len(lines) < 4 or page.width <= 0:
        return None
    mid = (page.x0 + page.x1) / 2
    tol = max(page.width * 0.02, 1.0)
    left: list[_Line] = []
    right: list[_Line] = []
    crossing = 0
    for line in lines:
        box = line.box
        if box.width <= 0 or box.height <= 0:
            continue
        if box.x0 < mid - tol and box.x1 > mid + tol:
            crossing += 1
            continue
        (left if _cx(box) < mid else right).append(line)
    if len(left) < 2 or len(right) < 2 or crossing > len(left) + len(right):
        return None

    def full(group: list[_Line]) -> float:
        widths = sorted(l.box.width for l in group)
        return widths[int(0.75 * (len(widths) - 1))]

    # 目录页码、封面左右元素等又窄又稀疏的“左右列”不算明确的双栏。
    if full(left) < page.width * 0.15 or full(right) < page.width * 0.15:
        return None
    left_max = max(l.box.x1 for l in left)
    right_min = min(l.box.x0 for l in right)
    if left_max > right_min + page.width * 0.01:
        return None
    overlap = min(max(l.box.y1 for l in left), max(l.box.y1 for l in right)) - max(
        min(l.box.y0 for l in left), min(l.box.y0 for l in right)
    )
    span_left = max(l.box.y1 for l in left) - min(l.box.y0 for l in left)
    span_right = max(l.box.y1 for l in right) - min(l.box.y0 for l in right)
    if overlap < 0.25 * min(span_left, span_right):
        return None
    return _Columns(
        split=(left_max + right_min) / 2,
        left_edge=left_max,
        right_edge=right_min,
        tol=max(page.width * 0.01, 1.0),
    )


def _column_of(box: fitz.Rect, cols: _Columns) -> str:
    cx = _cx(box)
    if cx < cols.split and box.x1 <= cols.right_edge + cols.tol:
        return "left"
    if cx >= cols.split and box.x0 >= cols.left_edge - cols.tol:
        return "right"
    return "span"


def _build_segments(
    items: list[_Line | _Region], cols: _Columns | None
) -> list[list]:
    """按阅读顺序切分文本流：跨栏/全宽元素把双栏切成水平带。"""
    if cols is None:
        return [_reading_order(items)]

    left: list = []
    right: list = []
    spans: list = []
    for item in items:
        side = _column_of(item.box, cols)
        {"left": left, "right": right, "span": spans}[side].append(item)
    left = _reading_order(left)
    right = _reading_order(right)
    spans = _reading_order(spans)

    chunks: list[list] = []
    span_mode = False

    def add(items_: list, span: bool = False) -> None:
        nonlocal span_mode
        if not items_:
            return
        if span and span_mode and chunks:
            chunks[-1].extend(items_)
        else:
            chunks.append(list(items_))
        span_mode = span

    li = ri = 0
    for span_item in spans:
        y = _cy(span_item.box)
        left_above: list = []
        while li < len(left) and _cy(left[li].box) < y:
            left_above.append(left[li])
            li += 1
        right_above: list = []
        while ri < len(right) and _cy(right[ri].box) < y:
            right_above.append(right[ri])
            ri += 1
        add(left_above)
        add(right_above)
        add([span_item], span=True)
    add(left[li:])
    add(right[ri:])
    return chunks


def _merge_fragments(items: list) -> list:
    """合并同一行被拆开的相邻文字片段（如章节号与标题、OCR 分段）。"""
    result: list = []
    for item in items:
        if result and isinstance(item, _Line) and isinstance(result[-1], _Line):
            prev = result[-1]
            min_h = min(prev.box.height, item.box.height)
            gap = item.box.x0 - prev.box.x1
            marker = bool(_LIST_RE.fullmatch(prev.text))
            limit = (4.5 if marker else 1.5) * max(prev.size, item.size)
            same_group = (
                not (
                    prev.group is not None
                    and item.group is not None
                    and prev.group != item.group
                )
            )
            if (
                min_h > 0
                and abs(_cy(item.box) - _cy(prev.box)) <= 0.5 * min_h
                and -limit <= gap <= limit
                and not _looks_like_code(prev.raw)
                and not _looks_like_code(item.raw)
                and same_group
            ):
                merged = join_text(prev.text, item.text)
                if (
                    gap > 0.4 * max(prev.size, item.size)
                    and (marker or _WIDE_RE.match(prev.text[-1] + item.text[0]))
                ):
                    # 同一视觉行上有明显间距的宽字符片段（如章节号与标题）保留分隔
                    merged = prev.text + " " + item.text
                result[-1] = _Line(
                    text=_clean_text(merged),
                    raw=prev.raw + " " + item.raw,
                    size=max(prev.size, item.size),
                    box=prev.box | item.box,
                    group=prev.group if prev.group is not None else item.group,
                )
                continue
        result.append(item)
    return result


def _mark_heading_hints(segments: list[list], hints: set[str]) -> None:
    if not hints:
        return
    longest = max(len(h) for h in hints)
    for segment in segments:
        i = 0
        while i < len(segment):
            if not isinstance(segment[i], _Line):
                i += 1
                continue
            acc = ""
            matched = 0
            for j in range(i, min(len(segment), i + 6)):
                if not isinstance(segment[j], _Line):
                    break
                acc += _squash(segment[j].text)
                if acc in hints:
                    matched = j - i + 1
                    break
                if len(acc) > longest:
                    break
            if matched:
                hint = acc
                for k in range(i, i + matched):
                    segment[k].heading_hint = True
                    segment[k].hint = hint
                i += matched
            else:
                i += 1


def _body_size(lines: list[_Line]) -> float:
    """正文字号：按非空白字符数加权取中位数（单行权重封顶 30）。

    小字号表格/脚注即使行数多，字符总量通常仍少于正文，不会把正文字号
    拉低；标题提示只排除“像标题”的行，被误提示的正文仍参与估计。
    """
    pool = [l for l in lines if not (l.heading_hint and _title_like(l.text))] or lines
    weights: dict[float, int] = {}
    for l in pool:
        weight = min(max(len(_squash(l.text)), 1), 30)
        weights[l.size] = weights.get(l.size, 0) + weight
    if not weights:
        return 0.0
    target = sum(weights.values()) / 2
    acc = 0
    for size in sorted(weights):
        acc += weights[size]
        if acc >= target:
            return size
    return max(weights)


def _looks_like_prose(text: str) -> bool:
    if re.search(r"[。！？]", text):
        return True
    words = text.split()
    if not text.endswith(".") or len(words) < 4:
        return False
    return sum(bool(re.fullmatch(r"[A-Za-z]+[,.;:]?", w)) for w in words) >= 3


def _looks_like_code(raw: str) -> bool:
    text = raw.strip()
    if not text:
        return False
    if _looks_like_prose(text):
        return False
    if _CODE_KEYWORD_RE.match(text):
        return True
    if re.search(r"[。！？]", text):
        return False
    if _CODE_OPERATOR_RE.search(text):
        return True
    if _CODE_ASSIGN_RE.match(text):
        return True
    if text.endswith(("{", "}", ";")) or text in ("else:", "try:", "finally:"):
        return True
    if _CODE_CALL_RE.match(text) and not text.endswith("."):
        return True
    if _CODE_LEXICAL_RE.match(text):
        return True
    return False


def _looks_like_caption_start(line: _Line, regions) -> str | None:
    match = _CAPTION_RE.match(line.text)
    if not match:
        return None
    label = match.group("label")
    kind = _caption_kind(label)
    rest = match.group("rest")
    tail = rest.strip()
    explicit = bool(rest[:1] and rest[:1] in ":：.、-–—|")
    spaced = bool(rest[:1].isspace() or not rest)
    near = _near_region(line.box, kind, regions)
    if label in "图表式":
        if re.search(r"[。！？]$", line.text.strip()):
            return None
        if not near:
            if not (explicit or spaced) or len(_squash(line.text)) > 80:
                return None
        elif not (explicit or spaced) and len(_squash(line.text)) > 60:
            return None
        return kind
    if explicit or not tail:
        return kind
    if spaced and tail[:1].islower():
        return None
    if not near and not (spaced and tail[:1].isupper()):
        return None
    if len(_squash(line.text)) > 160 and not near:
        return None
    return kind


def _caption_kind(label: str) -> str:
    normalized = label.lower().rstrip(".")
    if normalized in ("图", "figure", "fig"):
        return "figure"
    if normalized in ("表", "table", "tab"):
        return "table"
    return "formula"


def _near_region(box: fitz.Rect, kind: str, regions) -> bool:
    for rbox, region in regions:
        data = region.data
        if str(data.get("kind", "")).lower() != kind or rbox.get_area() <= 0:
            continue
        gap = max(rbox.y0 - box.y1, box.y0 - rbox.y1, 0.0)
        if gap > 4 * max(box.height, 1.0):
            continue
        if min(box.x1, rbox.x1) - max(box.x0, rbox.x0) > 0:
            return True
    return False


def _title_like(text: str) -> bool:
    """像标题：不以句末标点结尾，长度有限，内部没有句子/逗号分隔。

    大字号正文被 PDF 拆成多行时，中间行可能不带句末标点；这类带逗号或
    句号的行不能仅凭字号或标题提示判为标题。
    """
    t = text.strip()
    if not t or len(t) > 80 or _terminal(t):
        return False
    return not re.search(r"[。！？；;，,]", t)


def _looks_like_heading_text(text: str) -> bool:
    t = text.strip()
    if not t or len(t) > 80 or not _title_like(t):
        return False
    if _CHAPTER_RE.match(t):
        return True
    return len(t) <= 60 and bool(_SECTION_RE.match(t))


def _classify_line(line: _Line, body_size: float, regions) -> str:
    title_like = _title_like(line.text)
    # 完整句子/正文行即使是较大字号或出现在标题提示里，也按正文处理。
    if line.heading_hint and title_like:
        return "heading"
    if _looks_like_caption_start(line, regions):
        return "caption"
    if title_like:
        if _looks_like_heading_text(line.text):
            return "heading"
        if body_size > 0 and line.size >= body_size * 1.18 and line.size - body_size >= 0.8:
            return "heading"
    if _looks_like_code(line.raw):
        return "code"
    if _LIST_RE.match(line.text):
        return "list"
    return "paragraph"


@dataclass(frozen=True)
class _Flow:
    left: float
    right: float

    @classmethod
    def of(cls, items: list) -> _Flow:
        lines = [it for it in items if isinstance(it, _Line)]
        if not lines:
            return cls(0.0, 0.0)
        left = min(l.box.x0 for l in lines)
        right_edges = sorted(l.box.x1 for l in lines)
        return cls(left=left, right=right_edges[int(0.8 * (len(right_edges) - 1))])


def _short(line: _Line, flow: _Flow) -> bool:
    return flow.right - line.box.x1 > 1.2 * max(line.size, 1.0)


def _centered(line: _Line, flow: _Flow) -> bool:
    margin = max(line.size, 1.0)
    return line.box.x0 > flow.left + margin and flow.right - line.box.x1 > margin


def _terminal(text: str) -> bool:
    return bool(_TERMINAL_RE.search(text.strip()))


def _size_mismatch(a: _Line, b: _Line, tolerance: float = 0.18) -> bool:
    return abs(a.size - b.size) > tolerance * max(a.size, b.size) + 0.3


def _typical_gap(items: list) -> float:
    lines = sorted(
        (it for it in items if isinstance(it, _Line)), key=lambda l: l.box.y0
    )
    gaps: list[float] = []
    for a, b in zip(lines, lines[1:]):
        if b.box.y0 - a.box.y1 < 0 and b.box.y0 - a.box.y0 <= 0:
            continue
        if b.box.x1 < a.box.x0 or b.box.x0 > a.box.x1:
            continue
        dy = b.box.y0 - a.box.y0
        if dy > 0:
            gaps.append(b.box.y0 - a.box.y1)
    if len(gaps) < 3:
        return 0.0
    gaps.sort()
    # 用较低分位数而不是中位数：短页里段落间距可能占多数，中位数会把
    # 段间距误当行距，从而把真正的段落边界也抹平。
    return max(0.0, gaps[len(gaps) // 4])


def _paragraph_gap(prev: _Line, line: _Line, typical_gap: float) -> bool:
    h = max(1.0, min(prev.box.height, line.box.height))
    gap = line.box.y0 - prev.box.y1
    delta = max(0.3 * h, 0.35 * max(prev.size, line.size), 1.5)
    if typical_gap > 0:
        # 只与本文档的典型行距比较；固定按字高判定会把行距宽松的正文
        # （如 1.5–2 倍行距）每一行都拆成独立段落。
        return gap > typical_gap + delta
    return gap > delta


def _continues_paragraph(
    prev: _Line, line: _Line, flow: _Flow, typical_gap: float, base_left: float
) -> bool:
    if prev.group is not None and line.group is not None:
        if prev.group != line.group:
            return False  # 模型给出的不同段落框：不合并
        # 版面模型有时将相邻段装进同一长框。句末后同时有明确缩进时保留分段。
        if _terminal(prev.text) and line.box.x0 - base_left >= 1.25 * line.size:
            return False
        return True
    if _size_mismatch(prev, line) or _paragraph_gap(prev, line, typical_gap):
        return False
    if line.box.x0 - base_left > max(0.85 * line.size, 2.0):
        return False  # 首行缩进：新段落
    if _short(prev, flow) and _terminal(prev.text):
        return False
    return True


def _continues_heading(prev: _Line, line: _Line, typical_gap: float) -> bool:
    if prev.hint and line.hint and prev.hint != line.hint:
        return False
    if _size_mismatch(prev, line, 0.25):
        return False
    h = max(1.0, min(prev.box.height, line.box.height))
    gap = line.box.y0 - prev.box.y1
    return gap <= max(0.8 * h, typical_gap + 0.8 * h)


def _continues_caption(
    prev: _Line,
    line: _Line,
    flow: _Flow,
    typical_gap: float,
    base_left: float,
) -> bool:
    if _size_mismatch(prev, line) or _paragraph_gap(prev, line, typical_gap):
        return False
    both_centered = _centered(prev, flow) and _centered(line, flow)
    if not both_centered:
        if line.box.x0 - base_left > max(0.85 * line.size, 2.0):
            return False
        if _short(prev, flow):
            return False
    return True


def _continues_list(
    prev: _Line, line: _Line, flow: _Flow, typical_gap: float
) -> bool:
    if prev.group is not None and line.group is not None:
        return prev.group == line.group and not (_terminal(prev.text) and _short(prev, flow))
    if _size_mismatch(prev, line) or _paragraph_gap(prev, line, typical_gap):
        return False
    if _short(prev, flow):
        return False  # 条目末行通常较短，后续是普通正文
    return True


def _continues_code(prev: _Line, line: _Line, typical_gap: float) -> bool:
    if _size_mismatch(prev, line, 0.25):
        return False
    h = max(1.0, min(prev.box.height, line.box.height))
    gap = line.box.y0 - prev.box.y1
    # 允许源码里的空行（两次行距）仍属于同一代码块。
    if gap > typical_gap + 2.0 * h:
        return False
    if abs(line.box.x0 - prev.box.x0) > 6 * max(line.size, 1.0):
        return False
    raw = line.raw
    stripped = raw.strip()
    if not stripped:
        return False
    if re.match(r"^\s*(?:#|//|/\*|\*|--)\s*\S", raw):
        return True
    if _looks_like_code(raw):
        return True
    if raw[:1] in (" ", "\t"):
        if _looks_like_prose(stripped) or re.search(r"[\u3400-\u9fff]", stripped):
            return False
        return True
    if stripped[:1] in ".,)]}@":
        return True  # 方法链/装饰器续行，如 .read_line(&mut guess)
    if re.search(r"[\u3400-\u9fff]", stripped):
        return False  # 中文正文行即使以冒号结尾也不并入代码块
    if len(stripped.split()) >= 3 and not _CODE_HINT_RE.search(stripped):
        return False  # 普通英文句子不被前一行结尾的标点吸入代码块
    if stripped.endswith((":", "{", "(", "[", ",", "\\", "+", "-", "*", "/", "=", "&&", "||")):
        return True
    if prev.raw.rstrip().endswith((":", "{", "(", "[", ",", "\\", "+", "-", "*", "/", "=", "&&", "||")):
        return True
    return False


def _compose_segment(
    segment: list,
    *,
    flow: _Flow,
    typical_gap: float,
    body_size: float,
    regions,
    blocks: list[dict],
    capture_bounds: bool,
) -> None:
    kind = ""
    text = ""
    prev: _Line | None = None
    base_left = 0.0
    bounds = fitz.Rect()

    def flush() -> None:
        nonlocal kind, text, prev, base_left
        if kind and text.strip():
            block = {"kind": kind, "text": text}
            if capture_bounds:
                block['bounds'] = bounds
            blocks.append(block)
        kind, text, prev, base_left = "", "", None, 0.0

    def start(new_kind: str, line: _Line) -> None:
        nonlocal kind, text, prev, base_left, bounds
        kind = new_kind
        text = line.raw.rstrip() if new_kind == "code" else line.text
        prev = line
        base_left = line.box.x0
        bounds = fitz.Rect(line.box)

    def append(addition: str, box: fitz.Rect) -> None:
        nonlocal text, bounds
        text = addition
        if capture_bounds:
            bounds |= box

    from collections import Counter

    group_size = Counter(it.group for it in segment if isinstance(it, _Line) and it.group is not None)
    for item in segment:
        if isinstance(item, _Region):
            flush()
            blocks.append(item.data)
            continue
        line = item
        kind_hint = _classify_line(line, body_size, regions)
        if (kind_hint == 'heading' and group_size[line.group] > 1
                and not _CHAPTER_RE.match(line.text) and not line.heading_hint):
            # 形如 2.1 的段首编号也会出现在正文。多行正文框内不能把首行当作标题截走。
            kind_hint = 'paragraph'

        if (
            kind == "code"
            and kind_hint not in ("heading", "caption")
            and prev is not None
            and _continues_code(prev, line, typical_gap)
        ):
            append(text + "\n" + line.raw.rstrip(), line.box)
            prev = line
            continue

        if (
            kind == "caption"
            and kind_hint == "paragraph"
            and prev is not None
            and _continues_caption(prev, line, flow, typical_gap, base_left)
        ):
            append(join_text(text, line.text), line.box)
            prev = line
            base_left = min(base_left, line.box.x0)
            continue

        if (
            kind == "list"
            and kind_hint == "paragraph"
            and prev is not None
            and _continues_list(prev, line, flow, typical_gap)
        ):
            append(join_text(text, line.text), line.box)
            prev = line
            continue

        if kind_hint == "paragraph" and kind == "paragraph" and prev is not None:
            if _continues_paragraph(prev, line, flow, typical_gap, base_left):
                append(join_text(text, line.text), line.box)
                prev = line
                base_left = min(base_left, line.box.x0)
                continue

        if kind_hint == "heading" and kind == "heading" and prev is not None:
            if _continues_heading(prev, line, typical_gap):
                append(join_text(text, line.text), line.box)
                prev = line
                continue

        flush()
        start(kind_hint, line)

    flush()
