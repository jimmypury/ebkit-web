"""Detect running matter before flow reconstruction, in displayed (rotated) coordinates."""
from __future__ import annotations

import hashlib
import re
import statistics
import unicodedata
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass

import fitz

_NUMBER = re.compile(
    r'^(?:(?:第)?(\d{1,5})页(?:[/,，·-]?共?\d{1,5}页?)?'
    r'|(?:page|p\.?)(\d{1,5})(?:(?:of|/|共)\d{1,5})?'
    r'|(\d{1,5})(?:/|of)(?:共)?\d{1,5}页?|(\d{1,5}))$', re.I)
_ROMAN = re.compile(r'(?=[ivxlcdm]+$)m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})', re.I)
_NOTE = re.compile(r'^(?:[\[【(（]\d+[\]】)）]|[*†‡①-⑳⁰¹²³⁴⁵⁶⁷⁸⁹]|\d+[.)、．）](?!\d)|'
                   r'注[释]?[:：]|(?:note|footnote)s?\s*:|(?:图|表|fig\.?|figure|table)\s*\d)', re.I)
_MODEL = {'top': {'header', 'header_image'}, 'bottom': {'footer', 'footer_image'}}
_STRIP = ' \t·•|丨—–-―_~−.。'


def _normalized(text):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', text).casefold()).strip(_STRIP)


def _number(text):
    match = _NUMBER.fullmatch(text)
    if match:
        return int(next(x for x in match.groups() if x)), 'arabic', match[4] is None
    if _ROMAN.fullmatch(text):
        digits = dict(zip('ivxlcdm', (1, 5, 10, 50, 100, 500, 1000)))
        values = [digits[c] for c in text]
        return sum(-v if v < nxt else v for v, nxt in zip(values, values[1:] + [0])), 'roman', False
    return None, None, False


def _template(text):
    # Vary only a separated counter, never the chapter number inside a heading.
    text = unicodedata.normalize('NFKC', text).strip()
    split = re.fullmatch(r'(.+?)(?:\s*[|/·—–-]\s*|\s+)(?:第\s*|page\s*)?(\d{1,5})(?:\s*页)?', text, re.I)
    if split and not re.fullmatch(r'(?:chapter|part|section|book|volume|vol\.?|第)', split[1], re.I):
        return _normalized(split[1]), int(split[2])
    split = re.fullmatch(r'(?:第\s*|page\s*)?(\d{1,5})(?:\s*页)?(?:\s*[|/·—–-]\s*|\s+)(.+)', text, re.I)
    if split:
        return _normalized(split[2]), int(split[1])
    return _normalized(text), None


def _overlap(box, region):
    return (box & region).get_area() / max(.001, box.get_area())


@dataclass
class Candidate:
    page: int
    index: int | None
    side: str
    box: fitz.Rect
    text: str
    position: float
    align: int
    key: str
    isolated: bool
    small: bool
    signal: str
    score: float
    printed: int | None = None
    system: str | None = None
    explicit: bool = False
    counter: int | None = None
    large: bool = False


def _position(box, rect):
    y = (box.y0 + box.y1) / (2 * rect.height)
    return ('top' if y <= .135 else 'bottom' if y >= .865 else None,
            y, min(2, int((box.x0 + box.x1) * 1.5 / rect.width)))


def _signal(box, side, predictions):
    labels = _MODEL[side] | {'abandon', 'number'}
    hits = [d for d in predictions if d.label in labels and d.score >= .52 and _overlap(box, d.box) >= .5]
    if hits:
        best = max(hits, key=lambda x: x.score)
        return best.label, round(best.score, 3)
    return '', 0


def _image_key(page, box):
    # A small thumbnail avoids hashing/decoding every full-page scan as a separate image.
    pix = page.get_pixmap(clip=box, matrix=fitz.Matrix(36 / box.width, 12 / box.height),
                          colorspace=fitz.csGRAY, alpha=False, annots=False)
    if not pix.width or not pix.height or min(pix.samples) > 230:
        return None
    return 'img:' + hashlib.sha256(pix.samples).hexdigest()[:20]


def _page_candidates(page, lines, detections, images):
    rect = page.rect
    matrix = page.rotation_matrix
    display = [(text, size, box * matrix & rect) for text, size, box in lines]
    sizes = [s for t, s, b in display if .14 * rect.height < b.y0 < .86 * rect.height and len(t) >= 6]
    normal = statistics.median(sizes) if sizes else 0
    protected = [d for d in detections if d.label in ('table', 'figure_title', 'footnote', 'display_formula',
                                                      'vision_footnote', 'doc_title') and d.score >= .67]
    number = page.number + 1
    for i, (text, size, box) in enumerate(display):
        if box.is_empty or not text.strip() or len(text) > 110:
            continue
        side, y, align = _position(box, rect)
        if not side or box.height > rect.height * .065:
            continue
        norm = _normalized(text)
        value, system, explicit = _number(norm)
        if not norm or (not explicit and _NOTE.match(text.strip())):
            continue
        signal, score = _signal(box, side, detections)
        if any(_overlap(box, d.box) > .65 for d in protected):
            continue
        if normal and size > normal * 1.85 and not explicit:
            continue
        if side == 'bottom' and re.match(r'^\d{1,3}\s+\D', text.strip()) and len(norm) > 12 and not signal:
            continue  # 页脚处编号的注释不可仅因更换编号而成为页脚模板。
        if not value and (text.strip().endswith(('。', '！', '？', '；', '，', ',', ';')) or
                          (len(text) >= 24 and text.rstrip().endswith('.'))):
            continue
        # A body line immediately below/above is contrary evidence even close to the trim.
        gap = min((b.y0 - box.y1 if side == 'top' else box.y0 - b.y1
                   for _, _, b in display if not b.is_empty and
                   (b.y0 >= box.y1 if side == 'top' else b.y1 <= box.y0)), default=rect.height)
        key, counter = _template(text) if value is None else (norm, None)
        small = bool(normal and size <= normal * .93)
        if value is not None and not explicit and not signal:
            # 紧贴其他行内文字的数字可能是列表编号、脚注或表格数据。
            if any(0 <= b.x0 - box.x1 <= 1.4 * size and abs(b.y1 - box.y1) <= size * .45
                   and len(t.strip()) > 5 and b.width > rect.width * .25 for t, _, b in display):
                continue
        yield Candidate(number, i, side, box, text, y, align, key, gap > max(size*.85, rect.height*.012),
                        small, signal, score, value, system, explicit, counter, bool(normal and size > normal * 1.28))

    # Repeated logos / strip images and model-detected raster headers in full scans.
    image_boxes = [(fitz.Rect(im['bbox']) * matrix) & rect for im in images]
    image_boxes.extend(d.box & rect for d in detections if d.label in ('header_image', 'footer_image') and d.score >= .75)
    seen = []
    for box in image_boxes:
        if box.is_empty or box.height > .09 * rect.height or box.width < .012 * rect.width or box.height < 2:
            continue
        side, y, align = _position(box, rect)
        if not side or any(_overlap(box, old) > .65 for old in seen):
            continue
        if any(_overlap(b, box) > .6 for _, _, b in display) or any(_overlap(box, d.box) > .7 for d in protected):
            continue
        seen.append(box)
        key = _image_key(page, box)
        if key:
            signal, score = _signal(box, side, detections)
            yield Candidate(number, None, side, box, '', y, align, key, True, True, signal, score)


class MarginIndex:
    """Gather only edge candidates; compare normalized position within local page runs."""
    def __init__(self):
        self.pages = []
        self.groups = defaultdict(set)

    def _keys(self, c):
        band = round(c.position * 60)
        for i in range(band - 1, band + 2):
            if c.printed is not None:
                yield ('num', c.side, i, c.system, c.printed - c.page)
            else:
                yield ('run', c.side, i, c.align, _normalized(c.text) if c.counter is not None else c.key)
                if c.counter is not None:
                    yield ('mixed', c.side, i, c.key, c.counter - c.page)

    def observe(self, page, lines, detections, images):
        candidates = list(_page_candidates(page, lines, detections, images))
        self.pages.append(candidates)
        for c in candidates:
            for key in self._keys(c):
                self.groups[key].add(c.page)

    def resolve(self):
        groups = {key: sorted(values) for key, values in self.groups.items()}
        results = []
        for candidates in self.pages:
            found = []
            for candidate in candidates:
                decision = self._decision(candidate, groups)
                if decision:
                    found.append(self._as_block(candidate, *decision))
            results.append(sorted(found, key=lambda b: (b['box'].y0, b['box'].x0)))
        return results

    def _decision(self, c, groups):
        keys = [k for k in self._keys(c) if k[2] == round(c.position * 60)]
        key = max(keys, key=lambda k: len(groups[k]))
        group = groups[key]
        hits = len(group)
        start = bisect_left(group, c.page - 6)
        nearby = group[start:bisect_right(group, c.page + 6)]
        parity = [p for p in nearby if (p - c.page) % 2 == 0]
        alternating = len(parity) >= 2 and len(parity) == len(nearby)
        repeated = len(nearby) >= 3 or (len(nearby) >= 2 and (len(self.pages) <= 3 or alternating or c.signal))
        outer = min(c.position, 1 - c.position) < .085
        if c.large and not c.explicit and not (outer and c.isolated and len(nearby) >= 3):
            return None  # 大号标题只有在边缘稳定复现时才作为页眉候选。
        if c.printed is not None:
            if len(nearby) >= 2 and (outer or c.isolated or c.small or c.signal):
                return '连续印刷页码与物理页序一致', hits
            if c.explicit and (outer or c.isolated or c.signal):
                return '明确的页码格式', hits
            if c.signal == 'number' and c.score >= .70 and (outer or c.isolated):
                return '版面模型识别为页码', hits
            if (c.system == 'arabic' and outer and c.isolated and len(_normalized(c.text)) <= 3
                    and (c.small or c.position > .94 or c.signal)):
                return '独立边缘页码', hits
            return None
        if c.index is None:
            if repeated and outer:
                return '固定位置重复图片', hits
            if c.signal in ('header_image', 'footer_image') and c.score >= .8 and outer:
                return '版面模型识别为边缘图片', hits
            return None
        if repeated and (outer or c.small or c.signal) and (c.isolated or c.small or c.signal):
            reason = '奇偶页交替复现' if alternating else '相邻页面固定位置复现'
            return reason, hits, key[0] == 'mixed'
        if c.signal in _MODEL[c.side] and c.score >= .78 and outer and (c.small or c.isolated):
            return '边缘位置与版面模型一致', hits
        return None

    @staticmethod
    def _as_block(c, reason, hits, mixed=False):
        role = 'page_number' if c.printed is not None else ('header' if c.side == 'top' else 'footer')
        printed = c.counter if mixed else c.printed if c.system == 'arabic' else None
        return dict(kind='figure' if c.index is None else 'paragraph', text=c.text, box=c.box,
                    source=role, excluded=True, line_index=c.index, confidence=c.score or None,
                    margin=dict(role=role, side=c.side, reason=reason, hits=hits,
                                printed=printed, system='arabic' if mixed else c.system,
                                label=c.text.strip() if c.system == 'roman' else None))
