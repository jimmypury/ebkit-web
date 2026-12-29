"""Detect native (non-OCR) figures, tables and display formulas on one PDF page.

The returned rectangles use PyMuPDF's unrotated page coordinates (origin at the
top-left of the crop box).  Only read-only page APIs are used: this module never
crops, renders, overwrites or rotates the page.  Callers decide how to enrich
the converted book with the returned regions.
"""

from __future__ import annotations

import re
import statistics
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field

import fitz

# --- colours of the heuristics -------------------------------------------------
_PAGE_BACKGROUND_COVER = 0.55   # single filled path covering the page: background
_SCAN_IMAGE_COVER = 0.80        # scanned full-page image
_MIN_IMAGE_AREA = 0.0035        # fraction of page (and absolute minimum below)
_MIN_VECTOR_AREA = 0.0035
_FIGURE_MERGE_PAD = 5.0
_LABEL_PAD_RATIO = 0.030
_FIGURE_REACH_RATIO = 0.045
_GRID_PROSE_GUARD_COVER = 0.50

_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_MATH_SYMBOL_RE = re.compile(
    r"[\u0370-\u03ff\u2100-\u214f\u2190-\u21ff\u2200-\u22ff\u27c0-\u27ff"
    r"\u2980-\u2aff\u2b00-\u2bff\U0001d400-\U0001d7ff±∓×÷·⋅∞]"
)
_SUPER_SUB_RE = re.compile(r"[\u00b2\u00b3\u00b9\u2070-\u209f]")
_RELATION_RE = re.compile(r"[=<>≤≥≈≡≠∝∈∉⊂⊃⊆⊇→←↔⇒⇔]")
_MATH_TRIGGER_RE = re.compile(
    r"[=<>≤≥≈≡≠∝∈∉⊂⊃⊆⊇→←↔⇒⇔±∓×÷·⋅*/^_∑∏∫∮√∂∇∀∃∞"
    r"\u0370-\u03ff\U0001d400-\U0001d7ff\u2070-\u209f²³¹]"
)
_LETTER_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_CAPTION_RE = re.compile(
    r"^\s*(?:图|表|圖片|图片|figure|fig\.?|table|plate|chart)\s*[\d一二三四五六七八九十]", re.I
)
_TOC_TITLE_RE = re.compile(r"^\s*(?:目录|目\s*录|contents|table\s+of\s+contents)\s*$", re.I)
_TOC_DOTS_RE = re.compile(r"(?:\.{3,}|…{2,}|·{3,})")
_CHAPTER_RE = re.compile(r"^\s*(?:第\s*[0-9一二三四五六七八九十百千]+\s*[章节篇部]|"
                         r"(?:chapter|part|section)\s+[0-9ivxlcdm]+)", re.I)
_HEADING_NUMBER_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)*[、.．]?|[一二三四五六七八九十]+[、.．])\s*$"
)

_MATH_FONT_RE = re.compile(
    r"(?i)(?:cm(?:mi|sy|ex|bsy|mib)|ms(?:am|bm)|eufm|eusm|esint|mt.?extra|"
    r"symbol|stix.{0,12}math|cambria.{0,3}math|latin.?modern.{0,3}math|"
    r"xits.{0,3}math|asana.{0,3}math|euler|euclid|wasy|rsfs|mathjax|lmmath)"
)
_MATH_FUNCS = {
    "sin", "cos", "tan", "cot", "sec", "csc", "arcsin", "arccos", "arctan",
    "sinh", "cosh", "tanh", "coth", "sech", "csch", "log", "ln", "lg", "exp",
    "lim", "max", "min", "sup", "inf", "det", "dim", "ker", "deg", "gcd", "mod",
    "sgn", "sign", "arg", "const", "var", "cov", "rank", "trace", "abs", "sqrt",
}
_MATH_UNITS = {"mol", "cm", "mm", "km", "kg", "ms", "hz", "pa", "kpa", "mpa", "ev", "mev"}
_MATH_WORDS = _MATH_FUNCS | _MATH_UNITS
_STOP2 = {
    "is", "to", "of", "in", "it", "if", "on", "at", "by", "or", "an", "as", "be",
    "we", "he", "me", "my", "no", "so", "up", "us", "do", "go", "am", "are",
}


@dataclass
class _Frag:
    text: str
    size: float
    rect: fitz.Rect


@dataclass
class _Row:
    frags: list[_Frag]
    rect: fitz.Rect
    text: str
    strong: bool = False
    operand: bool = False
    prose: bool = False
    has_script: bool = False
    math_font: bool = False


@dataclass(frozen=True)
class _Seg:
    pos: float
    start: float
    end: float


@dataclass(frozen=True)
class _Span:
    text: str
    rect: fitz.Rect
    font: str
    size: float
    flags: int


@dataclass
class _Math:
    prose: bool
    strong: bool
    operand: bool


@dataclass
class _TableCells:
    rows: list[list[tuple[int, fitz.Rect, str]]] = field(default_factory=list)


# --- small geometry helpers ----------------------------------------------------
def _area(rect: fitz.Rect) -> float:
    return max(0.0, rect.width) * max(0.0, rect.height)


def _inter(a: fitz.Rect, b: fitz.Rect) -> float:
    r = a & b
    return 0.0 if r.is_empty else _area(r)


def _union(rects) -> fitz.Rect:
    # Rect.__or__ discards zero-width/height rects; horizontal rules and axis
    # strokes are exactly such rects, so union their coordinates explicitly.
    xs0: list[float] = []
    ys0: list[float] = []
    xs1: list[float] = []
    ys1: list[float] = []
    for rect in rects:
        r = fitz.Rect(rect)
        if r.width < 0 or r.height < 0:
            continue
        xs0.append(r.x0)
        ys0.append(r.y0)
        xs1.append(r.x1)
        ys1.append(r.y1)
    if not xs0:
        return fitz.Rect()
    return fitz.Rect(min(xs0), min(ys0), max(xs1), max(ys1))


def _covered(rect: fitz.Rect, boxes, ratio: float = 0.5) -> bool:
    area = _area(rect)
    if area <= 0:
        return False
    return any(_inter(rect, box) >= area * ratio for box in boxes)


def _points_in(rect: fitz.Rect, box: fitz.Rect, ratio: float = 0.6) -> bool:
    area = _area(rect)
    return area > 0 and _inter(rect, box) >= area * ratio


# --- text helpers --------------------------------------------------------------
def _fragments(lines, bounds: fitz.Rect) -> list[_Frag]:
    out: list[_Frag] = []
    for text, size, box in lines or []:
        if not isinstance(text, str) or not text.strip():
            continue
        try:
            rect = fitz.Rect(box) & bounds
        except Exception:
            continue
        if rect.is_empty or rect.width <= 0 or rect.height <= 0:
            continue
        out.append(_Frag(text.strip(), float(size), rect))
    return out


def _same_row(row: _Row, frag: _Frag) -> bool:
    overlap = min(row.rect.y1, frag.rect.y1) - max(row.rect.y0, frag.rect.y0)
    return overlap >= 0.4 * min(row.rect.height, frag.rect.height)


def _row_text(frags: list[_Frag]) -> str:
    ordered = sorted(frags, key=lambda f: (f.rect.x0, f.rect.y0))
    parts: list[str] = []
    prev: _Frag | None = None
    for frag in ordered:
        piece = frag.text.strip()
        if not piece:
            continue
        if prev is not None:
            gap = frag.rect.x0 - prev.rect.x1
            if gap > 0.2 * max(frag.size, prev.size):
                parts.append(" ")
        parts.append(piece)
        prev = frag
    return "".join(parts).strip()


def _make_row(frags: list[_Frag]) -> _Row:
    return _Row(frags, _union(f.rect for f in frags), _row_text(frags))


def _group_rows(frags: list[_Frag], bounds: fitz.Rect | None = None) -> list[_Row]:
    rows: list[_Row] = []
    for frag in sorted(frags, key=lambda f: (f.rect.y0, f.rect.x0)):
        target = None
        for row in rows:
            if _same_row(row, frag):
                target = row
                break
        if target is None:
            rows.append(_make_row([frag]))
        else:
            target.frags.append(frag)
            target.rect = _union((target.rect, frag.rect))
            target.text = _row_text(target.frags)
    rows.sort(key=lambda r: (r.rect.y0, r.rect.x0))
    return rows


def _group_single_rows(rows: list[_Row]) -> list[_Row]:
    """Attach tiny superscript/subscript fragments that barely overlap their base row."""
    rows = sorted(rows, key=lambda r: (r.rect.y0, r.rect.x0))
    used = [False] * len(rows)
    merged: list[_Row] = []
    for i, row in enumerate(rows):
        if used[i] or len(row.frags) != 1:
            continue
        small = row.frags[0]
        best = None
        for j, other in enumerate(rows):
            if i == j or used[j] or other.rect.height < small.rect.height * 1.15:
                continue
            gap = max(other.rect.x0 - small.rect.x1, small.rect.x0 - other.rect.x1)
            if gap < -1 or gap > 0.55 * other.rect.height:
                continue
            if not (other.rect.y0 - small.rect.height <= small.rect.y0 <= other.rect.y1):
                continue
            if best is None or abs(gap) < best[0]:
                best = (abs(gap), j)
        if best is not None:
            other = rows[best[1]]
            other.frags.append(small)
            other.rect = _union((other.rect, small.rect))
            other.text = _row_text(other.frags)
            used[i] = True
    merged = [row for i, row in enumerate(rows) if not used[i]]
    merged.sort(key=lambda r: (r.rect.y0, r.rect.x0))
    return merged


# --- geometry helpers for tables/figures --------------------------------------
def _drawing_segments(drawings, bounds: fitz.Rect) -> tuple[list[_Seg], list[_Seg]]:
    hs: list[_Seg] = []
    vs: list[_Seg] = []

    def add_h(y: float, a: float, b: float):
        if b - a >= 4.0:
            hs.append(_Seg(y, min(a, b), max(a, b)))

    def add_v(x: float, a: float, b: float):
        if b - a >= 4.0:
            vs.append(_Seg(x, min(a, b), max(a, b)))

    for drawing in drawings:
        rect = fitz.Rect(drawing.get("rect", fitz.Rect())) & bounds
        if rect.is_empty and not drawing.get("items"):
            continue
        for item in drawing.get("items", []):
            kind = item[0]
            if kind == "l":
                p1, p2 = item[1], item[2]
                if abs(p1.y - p2.y) <= 0.8:
                    add_h((p1.y + p2.y) / 2, p1.x, p2.x)
                elif abs(p1.x - p2.x) <= 0.8:
                    add_v((p1.x + p2.x) / 2, p1.y, p2.y)
            elif kind == "re":
                r = fitz.Rect(item[1]) & bounds
                if r.is_empty:
                    continue
                add_h(r.y0, r.x0, r.x1)
                add_h(r.y1, r.x0, r.x1)
                add_v(r.x0, r.y0, r.y1)
                add_v(r.x1, r.y0, r.y1)
    hs.sort(key=lambda s: (s.pos, s.start))
    vs.sort(key=lambda s: (s.pos, s.start))
    return hs, vs


def _merge_segments(segments: list[_Seg], pos_tol: float = 1.5, gap: float = 2.5) -> list[_Seg]:
    if not segments:
        return []
    segments = sorted(segments, key=lambda s: (s.pos, s.start))
    groups: list[tuple[list[float], list[tuple[float, float]]]] = []
    for seg in segments:
        if groups and abs(seg.pos - groups[-1][0][-1]) <= pos_tol:
            groups[-1][0].append(seg.pos)
            groups[-1][1].append((seg.start, seg.end))
        else:
            groups.append(([seg.pos], [(seg.start, seg.end)]))
    out: list[_Seg] = []
    for positions, intervals in groups:
        pos = sum(positions) / len(positions)
        intervals.sort()
        cur_a, cur_b = intervals[0]
        for a, b in intervals[1:]:
            if a <= cur_b + gap:
                cur_b = max(cur_b, b)
            else:
                out.append(_Seg(pos, cur_a, cur_b))
                cur_a, cur_b = a, b
        out.append(_Seg(pos, cur_a, cur_b))
    out.sort(key=lambda s: (s.pos, s.start))
    return out


def _cluster_positions(values, tol: float = 1.8) -> list[float]:
    if not values:
        return []
    vals = sorted(values)
    clusters: list[list[float]] = [[vals[0]]]
    for v in vals[1:]:
        if v - clusters[-1][-1] <= tol:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    return [sum(c) / len(c) for c in clusters]


class _UF:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, a: int) -> int:
        while self.parent[a] != a:
            self.parent[a] = self.parent[self.parent[a]]
            a = self.parent[a]
        return a

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


# --- table detection -----------------------------------------------------------
def _cell_slot(values: list[float], v: float) -> int | None:
    i = bisect_right(values, v) - 1
    if 0 <= i < len(values) - 1:
        return i
    return None


def _prose_cell(text: str) -> bool:
    text = text.strip()
    if not text:
        return False
    words = text.split()
    if len(text) >= 38 and (len(words) >= 6 or len(_CJK_RE.findall(text)) >= 16):
        return True
    return len(text) >= 60


def _grid_tables(hs: list[_Seg], vs: list[_Seg], frags: list[_Frag],
                 bounds: fitz.Rect) -> list[fitz.Rect]:
    hs = [s for s in hs if s.end - s.start >= 8.0]
    vs = [s for s in vs if s.end - s.start >= 8.0]
    if len(hs) < 3 or len(vs) < 3:
        return []
    uf = _UF(len(hs) + len(vs))
    vxs = [v.pos for v in vs]
    for i, h in enumerate(hs):
        lo = bisect_left(vxs, h.start - 2.0)
        hi = bisect_right(vxs, h.end + 2.0)
        for j in range(lo, hi):
            v = vs[j]
            if v.start - 2.0 <= h.pos <= v.end + 2.0:
                uf.union(i, len(hs) + j)
    comps: dict[int, tuple[list[_Seg], list[_Seg]]] = {}
    for i, h in enumerate(hs):
        comps.setdefault(uf.find(i), ([], []))[0].append(h)
    for j, v in enumerate(vs):
        comps.setdefault(uf.find(len(hs) + j), ([], []))[1].append(v)
    boxes: list[fitz.Rect] = []
    page_area = _area(bounds)
    for hh, vv in comps.values():
        if len(hh) < 3 or len(vv) < 3:
            continue
        ys = _cluster_positions([h.pos for h in hh], 2.0)
        xs = _cluster_positions([v.pos for v in vv], 2.0)
        if len(ys) < 3 or len(xs) < 3:
            continue
        box = fitz.Rect(xs[0], ys[0], xs[-1], ys[-1]) & bounds
        if box.is_empty or _area(box) <= 0:
            continue
        occupied: dict[tuple[int, int], list[_Frag]] = {}
        for frag in frags:
            cx = (frag.rect.x0 + frag.rect.x1) / 2
            cy = (frag.rect.y0 + frag.rect.y1) / 2
            ix, iy = _cell_slot(xs, cx), _cell_slot(ys, cy)
            if ix is not None and iy is not None and box.contains(fitz.Point(cx, cy)):
                occupied.setdefault((iy, ix), []).append(frag)
        if len(occupied) < 4:
            continue
        rows = {iy for iy, _ in occupied}
        cols = {ix for _, ix in occupied}
        multi_rows = sum(1 for iy in rows if len({ix for j, ix in occupied if j == iy}) >= 2)
        multi_cols = sum(1 for ix in cols if len({iy for iy, j in occupied if j == ix}) >= 2)
        if len(rows) < 2 or len(cols) < 2 or multi_rows < 2 or multi_cols < 2:
            continue
        prose_cells = {cell for cell, fs in occupied.items()
                       if any(_prose_cell(f.text) for f in fs)}
        if (_area(box) >= _GRID_PROSE_GUARD_COVER * page_area
                and len(prose_cells) >= max(2, len(occupied) / 2)):
            continue
        rects = [f.rect for fs in occupied.values() for f in fs]
        boxes.append(_union([box, *rects]) & bounds)
    return boxes


def _row_cells(row: _Row) -> list[tuple[fitz.Rect, str]]:
    cells: list[list[_Frag]] = []
    for frag in sorted(row.frags, key=lambda f: f.rect.x0):
        if cells:
            prev = cells[-1][-1]
            gap = frag.rect.x0 - prev.rect.x1
            if gap <= max(3.5, 0.5 * max(frag.size, prev.size)):
                cells[-1].append(frag)
                continue
        cells.append([frag])
    return [(_union(f.rect for f in group), " ".join(f.text.strip() for f in group))
            for group in cells]


def _cell_like(text: str) -> bool:
    text = text.strip()
    if not text or len(text) > 48:
        return False
    if text[-1] in ".!?。！？;；":
        return False
    if any(p in text for p in ("。", "！", "？", "；")):
        return False
    words = text.split()
    if len(words) >= 8:
        return False
    if len(words) >= 4:
        low = sum(w.lower().strip(".,()[]") in _STOP2 for w in words)
        if low >= 2:
            return False
    # CJK running prose: many particles or a comma-heavy phrase
    cjk = len(_CJK_RE.findall(text))
    if cjk >= 2:
        particles = sum(text.count(ch) for ch in "的了是在和与及或而但也就都又很更最")
        if particles >= 2 or sum(text.count(ch) for ch in "，,、") >= 2:
            return False
    return True


def _column_cells(rows: list[list[tuple[int, fitz.Rect, str]]], left: bool = True):
    """Cluster cell edges into columns, returning cells whose column repeats."""
    points: list[tuple[float, int, tuple[int, fitz.Rect, str]]] = []
    for row in rows:
        for cell in row:
            x = cell[1].x0 if left else cell[1].x1
            points.append((x, cell[0], cell))
    points.sort(key=lambda p: (p[0], p[1]))
    clusters: list[list[tuple[float, int, tuple[int, fitz.Rect, str]]]] = []
    for point in points:
        if clusters and abs(point[0] - clusters[-1][-1][0]) <= 5.0:
            clusters[-1].append(point)
        else:
            clusters.append([point])
    good = []
    for cluster in clusters:
        row_ids = {p[1] for p in cluster}
        if len(row_ids) >= 2:
            good.append([p[2] for p in cluster])
    return good


def _verify_text_table(rows: list[list[tuple[int, fitz.Rect, str]]]
                       ) -> tuple[list[tuple[int, fitz.Rect, str]], bool]:
    if not rows:
        return [], False
    multi_rows = sum(1 for row in rows if len(row) >= 2)
    if multi_rows < 2:
        return [], False
    best_cols: list[list[tuple[int, fitz.Rect, str]]] = []
    for left in (True, False):
        cols = _column_cells(rows, left)
        if len(cols) > len(best_cols):
            best_cols = cols
    if len(best_cols) < 2:
        return [], False
    cells = [c for col in best_cols for c in col]
    # Ignore cells in rows that no longer have at least two aligned cells.
    by_row: dict[int, list[tuple[int, fitz.Rect, str]]] = {}
    for c in cells:
        by_row.setdefault(c[0], []).append(c)
    if sum(1 for v in by_row.values() if len(v) >= 2) < 2:
        return [], False
    all_text = " ".join(c[2] for c in cells)
    numeric = any(any(ch.isdigit() for ch in c[2]) for c in cells)
    short = sum(1 for c in cells if len(c[2]) <= 16) >= 0.8 * len(cells)
    columns = len(best_cols)
    if columns == 2 and not numeric and not short:
        return [], False
    if _TOC_DOTS_RE.search(all_text):
        return [], False
    return cells, True


def _borderless_tables(frags: list[_Frag], tables: list[fitz.Rect], bounds: fitz.Rect,
                       rules: list[_Seg]) -> list[fitz.Rect]:
    usable = [f for f in frags if not _covered(f.rect, tables, 0.5)]
    rows = _group_rows(usable)
    row_cells = [_row_cells(row) for row in rows]
    boxes: list[fitz.Rect] = []
    i = 0
    while i < len(rows):
        cells_i = row_cells[i]
        if len(cells_i) < 2 or not all(_cell_like(t) for _, t in cells_i):
            i += 1
            continue
        start = i
        group = [(i, cells_i)]
        i += 1
        while i < len(rows):
            gap = rows[i].rect.y0 - rows[i - 1].rect.y1
            if gap > 0.9 * max(rows[i].rect.height, rows[i - 1].rect.height) + 4.0:
                break
            if not row_cells[i] or not all(_cell_like(t) for _, t in row_cells[i]):
                break
            group.append((i, row_cells[i]))
            i += 1
        # trim single-cell rows at the edges
        while group and len(group[0][1]) < 2:
            group.pop(0)
        while group and len(group[-1][1]) < 2:
            group.pop()
        # A two-row alignment is too often a pair of numbered headings in a
        # real table of contents / section opening.  Borderless tables need at
        # least three rows of evidence.
        if len(group) < 3:
            continue
        table_rows = [
            [(local, rect, text) for rect, text in cells]
            for local, (_, cells) in enumerate(group)
        ]
        accepted, ok = _verify_text_table(table_rows)
        if not ok:
            continue
        if len({c[0] for c in accepted}) < 3:
            continue
        # "1 | 标题" / "1.1 | 小节名" / "1.2 | 小节名" is a numbered heading
        # column followed by single-column prose, not a borderless table.
        if all(len(cells) == 2 for _, cells in group):
            lefts = [cells[0][1].strip() for _, cells in group]
            rights = [cells[1][1].strip() for _, cells in group]
            if (all(_HEADING_NUMBER_RE.fullmatch(left) for left in lefts)
                    and all(2 <= len(right) <= 40
                            and re.search(r"[A-Za-z\u4e00-\u9fff]", right)
                            and not re.fullmatch(r"[\d.,%+\-−±/()\s]+", right)
                            for right in rights)):
                continue
        # reject dot-leader TOC even when the title is on the preceding line
        toc_title = any(
            _TOC_TITLE_RE.fullmatch(f.text.strip())
            for f in usable if 0 <= rows[group[0][0]].rect.y0 - f.rect.y1 <= 60
        )
        # Contents pages look like a two-column key/value table.  Dot leaders,
        # page numbers and chapter labels are strong signals against tables.
        two_col_numeric = False
        if len(group) >= 3 and all(len(cells) == 2 for _, cells in group):
            lefts = [cells[0][1].strip() for _, cells in group]
            rights = [cells[1][1].strip() for _, cells in group]
            two_col_numeric = (all(re.fullmatch(r"\d{1,4}", r) for r in rights)
                               and any(_CHAPTER_RE.match(left) for left in lefts))
        if two_col_numeric or (toc_title and re.search(r"\b\d+\b", " ".join(c[2] for c in accepted))):
            continue
        # Keep the aligned columns as evidence, but use every cell of the
        # group inside their horizontal extent.  This preserves left-aligned
        # headers above right-aligned numeric columns.
        x0 = min(c[1].x0 for c in accepted)
        x1 = max(c[1].x1 for c in accepted)
        used_rects = [
            rect for _, cells in group for rect, _ in cells
            if x0 - 6.0 <= (rect.x0 + rect.x1) / 2 <= x1 + 6.0
        ]
        box = _union(used_rects)
        # Attach horizontal rules that frame this text table.
        for rule in rules:
            if _covered(fitz.Rect(rule.start, rule.pos - 1, rule.end, rule.pos + 1), tables, 0.7):
                continue
            if not (box.y0 - 8.0 <= rule.pos <= box.y1 + 8.0):
                continue
            overlap = min(box.x1, rule.end) - max(box.x0, rule.start)
            if overlap < 0.6 * box.width or rule.end - rule.start > box.width + 90.0:
                continue
            box = _union([box, fitz.Rect(rule.start, rule.pos, rule.end, rule.pos)])
        boxes.append(box & bounds)
    return boxes


def _ruled_text_tables(hs: list[_Seg], vs: list[_Seg], frags: list[_Frag],
                       existing: list[fitz.Rect], bounds: fitz.Rect) -> list[fitz.Rect]:
    hs = [s for s in hs if s.end - s.start >= 20.0]
    if len(hs) < 3:
        return []
    rules = [s for s in hs if not _covered(fitz.Rect(s.start, s.pos - 1, s.end, s.pos + 1),
                                           existing, 0.7)]
    rules.sort(key=lambda s: s.pos)
    boxes: list[fitz.Rect] = []
    for i, top in enumerate(rules):
        aligned = [
            r for r in rules[i + 1:]
            if abs(r.start - top.start) <= 6.0 and abs(r.end - top.end) <= 6.0
            and 4.0 < r.pos - top.pos <= 0.72 * bounds.height
        ]
        for j in range(len(aligned) - 1):
            mid, bottom = aligned[j], aligned[j + 1]
            if bottom.pos <= mid.pos + 4:
                continue
            region = fitz.Rect(min(top.start, bottom.start) - 4, top.pos - 3,
                               max(top.end, bottom.end) + 4, bottom.pos + 3) & bounds
            pieces = [f for f in frags if region.contains(fitz.Point((f.rect.x0 + f.rect.x1) / 2,
                                                                     (f.rect.y0 + f.rect.y1) / 2))
                      and not _covered(f.rect, existing, 0.5)]
            if not pieces:
                continue
            # header and body must both carry text
            header = [f for f in pieces if f.rect.y1 <= mid.pos + 2]
            body = [f for f in pieces if f.rect.y0 >= mid.pos - 2]
            if not header or not body:
                continue
            rows: list[list[tuple[int, fitz.Rect, str]]] = []
            by_row = _group_rows(pieces)
            for ri, row in enumerate(by_row):
                cells = _row_cells(row)
                if all(_cell_like(t) for _, t in cells):
                    rows.append([(ri, rect, text) for rect, text in cells])
            accepted, ok = _verify_text_table(rows)
            if not ok:
                continue
            used = [c[1] for c in accepted]
            box = _union([fitz.Rect(top.start, top.pos, top.end, top.pos),
                          fitz.Rect(mid.start, mid.pos, mid.end, mid.pos),
                          fitz.Rect(bottom.start, bottom.pos, bottom.end, bottom.pos), *used])
            boxes.append(box & bounds)
    return boxes


def _merge_table_boxes(boxes: list[fitz.Rect]) -> list[fitz.Rect]:
    boxes = [fitz.Rect(b) for b in boxes if not b.is_empty]
    changed = True
    while changed:
        changed = False
        out: list[fitz.Rect] = []
        for box in boxes:
            for i, old in enumerate(out):
                if _inter(box, old) >= 0.35 * min(_area(box), _area(old)) or old.contains(box) or box.contains(old):
                    out[i] = old | box
                    changed = True
                    break
            else:
                out.append(box)
        boxes = out
    return boxes


# --- figure detection ----------------------------------------------------------
def _is_long_rule(rect: fitz.Rect, bounds: fitz.Rect) -> bool:
    return ((rect.width >= 0.70 * bounds.width and rect.height <= 4.0)
            or (rect.height >= 0.70 * bounds.height and rect.width <= 4.0))


def _drawing_kind(drawing, rect: fitz.Rect) -> str:
    w, h = rect.width, rect.height
    if (h <= 3.0 and w >= 6.0) or (w <= 3.0 and h >= 6.0):
        return "line"
    if _area(rect) <= 16.0:
        return "mark"
    return "solid"


def _figures_from_drawings(drawings, bounds: fitz.Rect, tables: list[fitz.Rect],
                           frags: list[_Frag]) -> list[fitz.Rect]:
    filtered: list[tuple[fitz.Rect, dict]] = []
    page_area = _area(bounds)
    for drawing in drawings:
        rect = fitz.Rect(drawing.get("rect", fitz.Rect())) & bounds
        if rect.width < 0 or rect.height < 0 or not drawing.get("items"):
            # horizontal/vertical strokes have a zero-width or zero-height rect
            continue
        if _covered(rect, tables, 0.5):
            continue
        dtype = drawing.get("type", "")
        fill = drawing.get("fill")
        stroke = drawing.get("color")
        # invisible or full-page backgrounds / page borders
        if (fill is None and stroke is None) or _area(rect) >= _PAGE_BACKGROUND_COVER * page_area:
            continue
        if (stroke is None and fill is not None and all(c >= 0.98 for c in fill)):
            continue
        if rect.width >= 0.85 * bounds.width and rect.height >= 0.85 * bounds.height:
            continue
        if _is_long_rule(rect, bounds):
            continue
        # light horizontal strips are text highlights, not chart bars
        if (fill is not None and stroke is None and rect.width > 2.5 * max(rect.height, 1)
                and rect.height <= 30 and all(c >= 0.8 for c in fill)):
            continue
        filtered.append((rect, drawing))
    if not filtered:
        return []
    # Charts often place axes a few tens of points away from the data marks;
    # labels live in that gap.  Merge vector parts a little more generously
    # than caption/label expansion, while long page rules are filtered above.
    reach = max(8.0, min(28.0, _FIGURE_REACH_RATIO * min(bounds.width, bounds.height)))
    uf = _UF(len(filtered))
    cells: dict[tuple[int, int], int] = {}
    size = max(24.0, reach * 2.0)
    for i, (rect, _) in enumerate(filtered):
        expanded = fitz.Rect(rect.x0 - reach / 2, rect.y0 - reach / 2,
                             rect.x1 + reach / 2, rect.y1 + reach / 2) & bounds
        x0 = int(expanded.x0 // size)
        x1 = int(expanded.x1 // size)
        y0 = int(expanded.y0 // size)
        y1 = int(expanded.y1 // size)
        for cx in range(x0, x1 + 1):
            for cy in range(y0, y1 + 1):
                other = cells.get((cx, cy))
                if other is None:
                    cells[(cx, cy)] = i
                else:
                    uf.union(i, other)
    comps: dict[int, list[tuple[fitz.Rect, dict]]] = {}
    for i, item in enumerate(filtered):
        comps.setdefault(uf.find(i), []).append(item)
    cores: list[fitz.Rect] = []
    min_area = max(250.0, _MIN_VECTOR_AREA * page_area)
    for items in comps.values():
        box = _union(r for r, _ in items)
        if box.width < 18.0 or box.height < 18.0 or _area(box) < min_area:
            continue
        kinds = [_drawing_kind(d, r) for r, d in items]
        solid = kinds.count("solid")
        lines = kinds.count("line")
        marks = kinds.count("mark")
        items_count = sum(len(d.get("items", [])) for _, d in items)
        curves = sum(1 for _, d in items for it in d.get("items", []) if it[0] == "c")
        ok = False
        if len(items) == 1:
            ok = (curves >= 2 and items_count >= 8)
        else:
            if solid >= 2:
                ok = True
            elif solid >= 1 and (lines >= 1 or marks >= 2):
                ok = True
            elif solid == 0 and lines >= 2 and marks >= 3:
                ok = True
        if not ok:
            continue
        # tiny decorations in the page margins are not figures
        if _area(box) < 0.01 * page_area and (
                box.y1 < 0.07 * bounds.height or box.y0 > 0.93 * bounds.height
                or box.x1 < 0.07 * bounds.width or box.x0 > 0.93 * bounds.width):
            continue
        if _area(box) >= 0.80 * page_area and (len(items) <= 4 or items_count <= 8):
            continue
        cores.append(box)
    return _merge_figure_boxes(cores, tables)


def _merge_figure_boxes(boxes: list[fitz.Rect], tables: list[fitz.Rect]) -> list[fitz.Rect]:
    boxes = [fitz.Rect(b) for b in boxes if not _covered(b, tables, 0.45)]
    changed = True
    while changed:
        changed = False
        out: list[fitz.Rect] = []
        for box in boxes:
            for i, old in enumerate(out):
                gap_x = max(box.x0 - old.x1, old.x0 - box.x1, 0.0)
                gap_y = max(box.y0 - old.y1, old.y0 - box.y1, 0.0)
                if (old & box).is_valid and (old & box).get_area() > 0:
                    out[i] = old | box
                    changed = True
                    break
                if gap_x <= _FIGURE_MERGE_PAD and gap_y <= _FIGURE_MERGE_PAD:
                    out[i] = old | box
                    changed = True
                    break
            else:
                out.append(box)
        boxes = out
    return boxes


def _image_cores(page, bounds: fitz.Rect, tables: list[fitz.Rect],
                 frags: list[_Frag]) -> list[fitz.Rect]:
    page_area = _area(bounds)
    cores: list[fitz.Rect] = []
    for info in page.get_image_info() or []:
        try:
            rect = fitz.Rect(info.get("bbox")) & bounds
        except Exception:
            continue
        if rect.is_empty:
            continue
        area = _area(rect)
        if area >= _SCAN_IMAGE_COVER * page_area:
            continue
        if area < max(300.0, _MIN_IMAGE_AREA * page_area):
            continue
        if min(rect.width, rect.height) < 12.0:
            continue
        if max(rect.width, rect.height) / max(1.0, min(rect.width, rect.height)) > 18.0:
            continue
        if area < 0.02 * page_area and (
                rect.y1 < 0.07 * bounds.height or rect.y0 > 0.93 * bounds.height
                or rect.x1 < 0.07 * bounds.width or rect.x0 > 0.93 * bounds.width):
            continue
        if _covered(rect, tables, 0.45):
            continue
        cores.append(rect)
    return _merge_figure_boxes(cores, tables)


def _label_like(frag: _Frag, median_size: float) -> bool:
    text = frag.text.strip()
    if not text or _CAPTION_RE.match(text):
        return False
    if len(text) > 36 or len(text.split()) > 8:
        return False
    if text[-1] in ".。!！?？;；":
        return False
    if frag.size > max(median_size * 1.3, 12.0):
        return False
    return True


def _expand_figure_labels(cores: list[fitz.Rect], frags: list[_Frag],
                          tables: list[fitz.Rect], bounds: fitz.Rect) -> list[fitz.Rect]:
    if not frags:
        return cores
    median_size = statistics.median(f.size for f in frags)
    pad = max(8.0, min(16.0, _LABEL_PAD_RATIO * min(bounds.width, bounds.height)))
    usable = [f for f in frags if not _covered(f.rect, tables, 0.5) and _label_like(f, median_size)]
    out: list[fitz.Rect] = []
    for core in cores:
        box = fitz.Rect(core)
        for _ in range(3):
            grown = False
            padded = fitz.Rect(box.x0 - pad, box.y0 - pad, box.x1 + pad, box.y1 + pad)
            for frag in usable:
                if not padded.intersects(frag.rect):
                    continue
                # Fully contained text already lies inside the bbox; partially
                # overlapping legend/label text must be allowed to extend it.
                if box.contains(frag.rect):
                    continue
                box |= frag.rect
                grown = True
            if not grown:
                break
        out.append(box & bounds)
    return out


# --- formula detection ---------------------------------------------------------
def _load_spans(page) -> list[_Span]:
    data = page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)
    spans: list[_Span] = []
    for block in data.get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                text = span.get("text", "")
                if not text.strip():
                    continue
                spans.append(_Span(text, fitz.Rect(span["bbox"]), span.get("font", ""),
                                   float(span.get("size", 0.0)), int(span.get("flags", 0))))
    return spans


def _span_evidence(rect: fitz.Rect, spans: list[_Span]) -> tuple[bool, bool]:
    total = math = 0
    script = False
    for span in spans:
        inter = _inter(span.rect, rect)
        if inter <= 0 or inter < 0.35 * _area(span.rect):
            continue
        count = len(span.text.strip())
        if not count:
            continue
        total += count
        if _MATH_FONT_RE.search(span.font):
            math += count
        if span.flags & fitz.TEXT_FONT_SUPERSCRIPT:
            script = True
    return (total > 0 and math >= max(1, 0.5 * total)), script


def _classify_math(text: str, has_script: bool = False, math_font: bool = False) -> _Math:
    text = text.strip()
    if not text:
        return _Math(True, False, False)
    prose = bool(_CJK_RE.search(text))
    if not prose:
        for ch in text:
            if not ch.isalpha():
                continue
            cp = ord(ch)
            if not (ch.isascii() or 0x370 <= cp <= 0x3FF or 0x1D400 <= cp <= 0x1D7FF):
                prose = True
                break
    if not prose:
        for word in _LETTER_WORD_RE.findall(text):
            low = word.lower()
            if (len(low) >= 3 and low not in _MATH_WORDS) or (len(low) == 2 and low in _STOP2):
                prose = True
                break
    operand = (not prose) and bool(
        re.search(r"[0-9A-Za-z]", text) or _MATH_SYMBOL_RE.search(text)
    )
    if prose or not operand:
        return _Math(prose, False, operand)
    letters = sum(ch.isalpha() for ch in text)
    digits = sum(ch.isdigit() for ch in text)
    syms = len(_MATH_SYMBOL_RE.findall(text))
    supers = len(_SUPER_SUB_RE.findall(text))
    ops = sum(ch in "+-−*/^_" for ch in text)
    relations = bool(_RELATION_RE.search(text))
    func = any(w.lower() in _MATH_FUNCS for w in _LETTER_WORD_RE.findall(text))
    has_script = has_script or bool(supers) or bool(re.search(r"[\^_]", text))
    strong = bool(
        relations
        or (has_script and (ops or syms or func))
        or (syms + supers >= 2 and (letters or digits or ops or func))
        or (ops >= 2 and (letters or digits or syms))
        or (func and (letters or digits or syms))
        or (math_font and (letters + digits + syms + supers) >= 2
            and (ops or syms or relations or func or letters >= 2))
    )
    return _Math(False, strong, True)


def _annotate_frag(frag: _Frag, spans: list[_Span]) -> tuple[_Math, bool, bool]:
    has_script = bool(re.search(r"[\^_]", frag.text)) or bool(_SUPER_SUB_RE.search(frag.text))
    math_font, flag = _span_evidence(frag.rect, spans)
    info = _classify_math(frag.text, has_script or flag, math_font)
    return info, has_script or flag, math_font


def _annotate_row(row: _Row, spans: list[_Span]) -> None:
    sizes = [f.size for f in row.frags]
    has_script = (max(sizes) > 1.2 * min(sizes)) if sizes else False
    has_script = has_script or bool(re.search(r"[\^_]", row.text)) or bool(_SUPER_SUB_RE.search(row.text))
    math_font, flag = _span_evidence(row.rect, spans)
    info = _classify_math(row.text, has_script or flag, math_font)
    row.prose, row.strong, row.operand = info.prose, info.strong, info.operand
    row.has_script, row.math_font = has_script or flag, math_font


def _bar_candidates(drawings, bounds: fitz.Rect, tables: list[fitz.Rect],
                    figures: list[fitz.Rect]) -> list[fitz.Rect]:
    bars: list[fitz.Rect] = []
    for drawing in drawings:
        rect = fitz.Rect(drawing.get("rect", fitz.Rect())) & bounds
        # A horizontal stroke has a zero-height rect; is_empty would drop it.
        if rect.width <= 0 or rect.height < 0:
            continue
        if _covered(rect, tables, 0.4) or _covered(rect, figures, 0.4):
            continue
        if rect.height > 3.2 or rect.width < 4.0 or rect.width > 0.68 * bounds.width:
            continue
        items = drawing.get("items", [])
        if not items:
            continue
        horiz = True
        for item in items:
            if item[0] == "l":
                if abs(item[1].y - item[2].y) > 1.2:
                    horiz = False
            elif item[0] == "re":
                if abs(item[1].height) > 3.2:
                    horiz = False
            else:
                horiz = False
        if horiz:
            bars.append(rect)
    return bars


def _near_frags(row_frags: list[_Frag], bar: fitz.Rect) -> list[_Frag]:
    center = (bar.x0 + bar.x1) / 2
    near = [f for f in row_frags if min(f.rect.x1, bar.x1) - max(f.rect.x0, bar.x0) > 0]
    if near:
        return near
    return [f for f in row_frags
            if abs((f.rect.x0 + f.rect.x1) / 2 - center) <= max(4.0, 0.6 * bar.width)]


def _fraction_blocks(frags: list[_Frag], spans: list[_Span], bars: list[fitz.Rect],
                     tables: list[fitz.Rect], figures: list[fitz.Rect],
                     bounds: fitz.Rect) -> tuple[list[fitz.Rect], set[int]]:
    info: dict[int, tuple[_Math, bool, bool]] = {}
    for frag in frags:
        info[id(frag)] = _annotate_frag(frag, spans)
    blocks: list[fitz.Rect] = []
    used: set[int] = set()
    for bar in bars:
        bar_y = (bar.y0 + bar.y1) / 2
        above = below = None
        best_a = best_b = 1e9
        for frag in frags:
            if id(frag) in used or _covered(frag.rect, tables, 0.5) or _covered(frag.rect, figures, 0.5):
                continue
            math_info, _, _ = info[id(frag)]
            if math_info.prose or not math_info.operand:
                continue
            cy = (frag.rect.y0 + frag.rect.y1) / 2
            if cy < bar_y and frag.rect.y1 <= bar_y + 2 and cy >= bar_y - max(18.0, 2.2 * frag.rect.height):
                gap = bar_y - frag.rect.y1
                if gap < best_a:
                    above, best_a = frag, gap
            if cy > bar_y and frag.rect.y0 >= bar_y - 2 and cy <= bar_y + max(18.0, 2.2 * frag.rect.height):
                gap = frag.rect.y0 - bar_y
                if gap < best_b:
                    below, best_b = frag, gap
        if above is None or below is None:
            continue
        if not _near_frags([above], bar) or not _near_frags([below], bar):
            continue
        ah, bh = above.rect.height, below.rect.height
        if not (-2.0 <= bar.y0 - above.rect.y1 <= max(6.0, ah)) or not (-2.0 <= below.rect.y0 - bar.y1 <= max(6.0, bh)):
            continue
        near_a, near_b = _near_frags([above], bar), _near_frags([below], bar)
        widths = [max(f.rect.width for f in near_a), max(f.rect.width for f in near_b)]
        max_near = max(widths)
        bar_center = (bar.x0 + bar.x1) / 2
        ua = _union(f.rect for f in near_a)
        ub = _union(f.rect for f in near_b)
        if abs((ua.x0 + ua.x1) / 2 - bar_center) > max(8.0, 0.4 * bar.width):
            continue
        if abs((ub.x0 + ub.x1) / 2 - bar_center) > max(8.0, 0.4 * bar.width):
            continue
        if bar.width > 3.0 * max_near + 16.0:
            continue
        strong = info[id(above)][0].strong or info[id(below)][0].strong
        if not strong and bar.width > 2.6 * max_near + 10.0:
            continue
        block = _union([bar, above.rect, below.rect])
        members = {id(above), id(below)}
        changed = True
        while changed:
            changed = False
            for frag in frags:
                fid = id(frag)
                if fid in used or fid in members:
                    continue
                if _covered(frag.rect, tables, 0.5) or _covered(frag.rect, figures, 0.5):
                    continue
                math_info, _, _ = info[fid]
                if not math_info.operand:
                    continue
                cy = (frag.rect.y0 + frag.rect.y1) / 2
                cx = (frag.rect.x0 + frag.rect.x1) / 2
                vertical_ok = block.y0 - 1 <= cy <= block.y1 + 1
                gap_x = max(frag.rect.x0 - block.x1, block.x0 - frag.rect.x1)
                if vertical_ok and gap_x <= max(14.0, 1.5 * frag.rect.height):
                    block |= frag.rect
                    members.add(fid)
                    changed = True
                    continue
                # a multi-line numerator/denominator continuation
                if (abs(cx - bar_center) <= max(8.0, 0.55 * bar.width)
                        and (0 <= block.y0 - frag.rect.y1 <= max(3.0, 0.35 * frag.rect.height)
                             or 0 <= frag.rect.y0 - block.y1 <= max(3.0, 0.35 * frag.rect.height))):
                    block |= frag.rect
                    members.add(fid)
                    changed = True
        blocks.append(block & bounds)
        used.update(members)
    # merge overlapping fraction blocks (nested fractions)
    merged: list[fitz.Rect] = []
    for block in blocks:
        for i, old in enumerate(merged):
            if _inter(block, old) >= 0.2 * min(_area(block), _area(old)):
                merged[i] = old | block
                break
        else:
            merged.append(block)
    return merged, used


def _grow_formula(block: fitz.Rect, drawings, images, tables, figures,
                  bounds: fitz.Rect, pad: float) -> fitz.Rect:
    grown = fitz.Rect(block)
    for _ in range(2):
        expanded = fitz.Rect(grown.x0 - pad, grown.y0 - pad, grown.x1 + pad, grown.y1 + pad)
        changed = False
        for drawing in drawings:
            rect = fitz.Rect(drawing.get("rect", fitz.Rect())) & bounds
            if rect.width < 0 or rect.height < 0:
                continue
            if _covered(rect, tables, 0.4) or _covered(rect, figures, 0.4):
                continue
            if _is_long_rule(rect, bounds):
                continue
            inside = (rect.x0 >= expanded.x0 and rect.y0 >= expanded.y0
                      and rect.x1 <= expanded.x1 and rect.y1 <= expanded.y1)
            if inside and _area(rect) < 0.7 * _area(grown):
                grown = _union([grown, rect])
                changed = True
        for info in images:
            try:
                rect = fitz.Rect(info.get("bbox")) & bounds
            except Exception:
                continue
            # A tiny image can be a symbol inside a formula; keep it even when
            # the coarse figure pass tentatively treated it as a figure.
            if rect.is_empty or _covered(rect, tables, 0.4):
                continue
            if _area(rect) > 0.35 * _area(grown) or _area(rect) > 0.05 * _area(bounds):
                continue
            if _inter(rect, expanded) >= 0.82 * _area(rect):
                grown = _union([grown, rect])
                changed = True
        if not changed:
            break
    return grown & bounds


def _typical_gap(rows: list[_Row]) -> float | None:
    gaps = []
    for a, b in zip(rows, rows[1:]):
        gap = b.rect.y0 - a.rect.y1
        if 0 <= gap <= 2.0 * max(a.rect.height, b.rect.height):
            gaps.append(gap)
    if len(gaps) < 2:
        return None
    return statistics.median(gaps)


def _isolated_display(group: _Row, rows: list[_Row], typical: float | None,
                      bounds: fitz.Rect) -> bool:
    above = [r for r in rows if r is not group and r.rect.y1 <= group.rect.y0 + 1.0]
    below = [r for r in rows if r is not group and r.rect.y0 >= group.rect.y1 - 1.0]
    near_a = max(above, key=lambda r: r.rect.y1) if above else None
    near_b = min(below, key=lambda r: r.rect.y0) if below else None
    prose_rows = [r for r in rows if r.prose]
    if not prose_rows:
        return True
    content_left = min(r.rect.x0 for r in prose_rows)
    content_right = max(r.rect.x1 for r in prose_rows)
    content_center = (content_left + content_right) / 2
    width = max(content_right - content_left, bounds.width * 0.5)
    centered = abs((group.rect.x0 + group.rect.x1) / 2 - content_center) <= max(10.0, 0.06 * width)
    indented = group.rect.x0 - content_left >= max(10.0, 0.07 * width)

    def tight(neighbor: _Row | None) -> bool:
        if neighbor is None or not neighbor.prose:
            return False
        gap = (group.rect.y0 - neighbor.rect.y1) if neighbor.rect.y1 <= group.rect.y0 else (neighbor.rect.y0 - group.rect.y1)
        limit = (typical * 1.35 + 1.5) if typical is not None else max(4.0, 0.8 * max(group.rect.height, neighbor.rect.height))
        return gap <= limit

    ta, tb = tight(near_a), tight(near_b)
    if not ta and not tb:
        return True
    if centered or indented:
        return True
    if ta and tb:
        return False
    return True


def _standalone_formula_blocks(rows: list[_Row], typical: float | None,
                               bounds: fitz.Rect) -> list[fitz.Rect]:
    strong = [i for i, row in enumerate(rows) if row.strong and not row.prose]
    used: set[int] = set()
    blocks: list[fitz.Rect] = []
    for i in strong:
        if i in used:
            continue
        group = [i]
        used.add(i)
        j = i + 1
        while j < len(rows):
            row = rows[j]
            if j in used or row.prose or not row.operand:
                break
            prev = rows[group[-1]]
            gap = row.rect.y0 - prev.rect.y1
            if gap > max(4.0, 0.75 * max(row.rect.height, prev.rect.height)):
                break
            overlap = min(row.rect.x1, prev.rect.x1) - max(row.rect.x0, prev.rect.x0)
            if overlap < 0.15 * min(row.rect.width, prev.rect.width):
                break
            if not row.strong and gap > max(3.0, 0.35 * row.rect.height):
                break
            group.append(j)
            used.add(j)
            j += 1
        first = rows[group[0]]
        last = rows[group[-1]]
        bbox = _union(r.rect for r in (rows[k] for k in group))
        probe = _Row([], bbox, "")
        probe.prose = False
        probe.rect = bbox
        if not _isolated_display(probe, rows, typical, bounds):
            continue
        blocks.append(bbox)
    return blocks


def _detect_formulas(page, frags: list[_Frag], drawings, images,
                     tables: list[fitz.Rect], figures: list[fitz.Rect],
                     bounds: fitz.Rect) -> list[fitz.Rect]:
    usable = [f for f in frags
              if not _covered(f.rect, tables, 0.5) and not _covered(f.rect, figures, 0.5)]
    if not usable:
        return []
    triggers = any(_MATH_TRIGGER_RE.search(f.text) for f in usable)
    page_fonts = [f[3] for f in (page.get_fonts() or [])]
    if any(_MATH_FONT_RE.search(name or "") for name in page_fonts):
        triggers = True
    bars = _bar_candidates(drawings, bounds, tables, figures)
    if not triggers and not bars:
        return []
    spans = _load_spans(page)
    blocks, used = _fraction_blocks(usable, spans, bars, tables, figures, bounds)
    # Grow fraction blocks with vector strokes and tiny raster symbols.
    blocks = [_grow_formula(b, drawings, images, tables, figures, bounds,
                            max(2.0, 0.18 * min(b.height, 30.0))) for b in blocks]
    remaining = [f for f in usable if id(f) not in used]
    rows = _group_single_rows(_group_rows(remaining))
    for row in rows:
        _annotate_row(row, spans)
    typical = _typical_gap(rows)
    rows = [r for r in rows if not _covered(r.rect, blocks, 0.6)]
    standalone = _standalone_formula_blocks(rows, typical, bounds)
    for block in standalone:
        pad = max(2.0, 0.18 * min(block.height, 30.0))
        blocks.append(_grow_formula(block, drawings, images, tables, figures, bounds, pad))
    # merge blocks that strongly overlap
    merged: list[fitz.Rect] = []
    for block in blocks:
        for k, old in enumerate(merged):
            if _inter(block, old) >= 0.25 * min(_area(block), _area(old)):
                merged[k] = old | block
                break
        else:
            merged.append(block)
    return merged


# --- public API ----------------------------------------------------------------
def detect_native(page: fitz.Page, lines: list[tuple[str, float, fitz.Rect]]
                  ) -> list[tuple[str, fitz.Rect]]:
    """Return ``(kind, bbox)`` for native figures, tables and display formulas.

    ``kind`` is one of ``"figure"``, ``"table"``, ``"formula"``.  Coordinates are
    in PyMuPDF's unrotated page coordinate system (the crop-box coordinate system
    used by ``page.get_text`` / ``page.get_drawings``), never a rotated page rect.
    The page is not modified.
    """
    bounds = fitz.Rect(0, 0, page.cropbox.width, page.cropbox.height)
    if bounds.is_empty or bounds.width <= 0 or bounds.height <= 0:
        return []
    frags = _fragments(lines, bounds)
    drawings = page.get_drawings() or []
    images = page.get_image_info() or []
    hs, vs = _drawing_segments(drawings, bounds)
    hs = _merge_segments(hs)
    vs = _merge_segments(vs)

    table_boxes = _merge_table_boxes(_grid_tables(hs, vs, frags, bounds))
    ruled = _ruled_text_tables(hs, vs, frags, table_boxes, bounds)
    table_boxes = _merge_table_boxes(table_boxes + ruled)
    borderless = _borderless_tables(frags, table_boxes, bounds, hs)
    table_boxes = _merge_table_boxes(table_boxes + borderless)

    figure_cores = _merge_figure_boxes(
        _image_cores(page, bounds, table_boxes, frags)
        + _figures_from_drawings(drawings, bounds, table_boxes, frags),
        table_boxes,
    )
    figure_boxes = _expand_figure_labels(figure_cores, frags, table_boxes, bounds)

    formula_boxes = _detect_formulas(page, frags, drawings, images,
                                     table_boxes, figure_boxes, bounds)

    # Resolve overlaps: tables win over figures/formulas; a figure containing a
    # formula keeps it as a label, while a formula containing a vector-heavy
    # figure keeps the formula.
    figures: list[fitz.Rect] = []
    for box in figure_boxes:
        if _covered(box, table_boxes, 0.45):
            continue
        if any(_inter(box, f) >= 0.7 * min(_area(box), _area(f)) and _area(f) > _area(box) * 0.7
               for f in formula_boxes if _area(f) >= 0.8 * _area(box)):
            continue
        figures.append(box)
    formulas: list[fitz.Rect] = []
    for box in formula_boxes:
        if _covered(box, table_boxes, 0.45):
            continue
        contained_by_figure = any(_inter(box, fig) >= 0.7 * _area(box) for fig in figures)
        if contained_by_figure:
            fig = max(figures, key=lambda g: _inter(box, g))
            if _area(fig) >= 2.0 * _area(box):
                continue
        formulas.append(box)

    regions: list[tuple[str, fitz.Rect]] = []
    regions.extend(("table", fitz.Rect(b)) for b in table_boxes)
    regions.extend(("figure", fitz.Rect(b)) for b in figures)
    regions.extend(("formula", fitz.Rect(b)) for b in formulas)
    regions.sort(key=lambda item: (round(item[1].y0, 1), round(item[1].x0, 1), item[0]))
    return regions
