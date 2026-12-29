"""Combine model classifications with exact PDF bounds and visible ruling lines."""
from __future__ import annotations

from collections import Counter

import fitz

from .layout_model import Detection


KINDS = {'image': 'figure', 'chart': 'figure', 'table': 'table', 'display_formula': 'formula'}


def coverage(a, b):
    return (a & b).get_area() / max(a.get_area(), 1e-6)


def _margin(box, rect):
    return box.y0 >= .89 * rect.height or box.y1 <= .09 * rect.height


def _edge_strip(box, rect):
    return (_margin(box, rect) and box.height < rect.height * .058 and box.width > box.height * 5)


def _many_cells(box, lines):
    """A form or a framed paragraph can have a high table score but no columns."""
    cols = Counter()
    for text, _, b in lines:
        if coverage(b, box) > .6 and b.width < box.width * .56 and len(text) < 42:
            cols[round(b.x0 / max(5, box.width / 24))] += 1
    return sum(v >= 2 for v in cols.values()) >= 2


def _interior_text(box, lines):
    return sum(1 for t, _, b in lines if len(t.strip()) > 20 and coverage(b, box) > .8
               and b.width >= .6 * box.width)


def _merge_box(kind, box, local, scan):
    if local is None:
        return box
    old_kind, old = local
    # Native cell verification needs the actual rules, not a detector's padded rectangle.
    if old_kind == kind == 'table' and coverage(box, old) >= .88:
        return old
    if old_kind == kind == 'formula':
        return box | old
    if old_kind == kind == 'figure' and not scan and coverage(box, old) > .91 and coverage(old, box) > .9:
        return old
    if coverage(box, old) > .76 and coverage(old, box) > .65:
        return old | box
    return box


def fuse(regions, detections: list[Detection], rect, lines, scan):
    """Return disjoint display blocks, source and confidence. Never transcribe text from detections."""
    if not detections:
        return [(k, b, 'geometry', None) for k, b in regions]
    labels = [p.box for p in detections if p.label in ('text', 'paragraph_title', 'figure_title', 'doc_title')
              and p.score >= .58]
    footers = [p.box for p in detections if p.label in ('footer', 'footer_image', 'header_image', 'abandon')
               and _margin(p.box, rect)]
    credible = []
    for d in detections:
        kind = KINDS.get(d.label)
        if not kind or d.score < (.57 if kind == 'formula' else .60):
            continue
        box = d.box
        if (kind == 'figure' and _edge_strip(box, rect)) or min(box.width, box.height) < 3:
            continue
        if kind == 'figure' and coverage(rect, box) > .88 and len(labels) > 1:
            continue
        if any(coverage(box, b) > .82 for b in labels) and d.score < .85:
            continue
        candidates = [(k, b) for k, b in regions if coverage(b, box) > .55 or coverage(box, b) > .65]
        if kind == 'table' and not candidates and not scan and not _many_cells(box, lines):
            continue
        if kind == 'table' and _interior_text(box, lines) >= 4 and not _many_cells(box, lines):
            continue
        if kind == 'figure' and _interior_text(box, lines) >= 5 and not candidates:
            continue
        credible.append((kind, d, candidates))

    selected = []
    used = set()
    for kind, d, candidates in sorted(credible, key=lambda item: -item[1].score):
        # One coarse image may contain multiple separate plots. Do not re-expand each
        # child to the full width of that coarse image.
        matches = []
        for key, old in candidates:
            if any(other is not d and coverage(other.box, old) > .72 and coverage(other.box, d.box) < .15
                   for _, other, _ in credible):
                used.add(id(old))
                continue
            matches.append((key, old))
        match = max(matches, key=lambda item: coverage(d.box, item[1]) + coverage(item[1], d.box), default=None)
        box = _merge_box(kind, d.box, match, scan)
        if any(max(coverage(box, other), coverage(other, box)) > .68 for _, other, _, _ in selected):
            continue
        if match and match[0] == 'table' and kind == 'figure' and d.score < .8:
            kind = 'table'
        selected.append((kind, box, 'combined' if match else 'model', round(d.score, 3)))
        used.update(id(b) for _, b in candidates)

    for kind, box in regions:
        if id(box) in used or (kind == 'figure' and _edge_strip(box, rect)) or any(coverage(box, b) > .6 for b in footers):
            continue
        if any(coverage(box, b) > .52 for _, b, _, _ in selected):
            continue
        if kind in ('table', 'figure') and _interior_text(box, lines) >= 4 and not _many_cells(box, lines):
            continue
        if kind == 'table' and sum(coverage(label, box) > .85 for label in labels) >= 3:
            continue  # 多组独立段落或封面键值字段不合并为整块截图。
        if kind != 'formula' and any(coverage(box, b) >= .7 for b in labels):
            continue
        if scan and kind == 'figure':
            if (box.y1 > .96 * rect.height and box.width > .88 * rect.width
                    and any(coverage(label, box) > .85 for label in labels)):
                # 扫描黑边有时与整行页脚相连，闭运算形成覆盖正文的巨大伪图。
                continue
            # Scans often leave thin vertical strips at the binding or a fragment
            # after the last OCR word. A seal is intentionally kept as an image.
            seal = any(p.label == 'seal' and coverage(box, p.box) > .45 for p in detections)
            if not seal and (box.width < rect.width * .08 or box.height < rect.height * .043
                             or (box.width < .13 * rect.width and (box.x0 < .015 * rect.width or box.x1 > .985 * rect.width))):
                continue
        selected.append((kind, box, 'geometry', None))
    return sorted(selected, key=lambda item: (item[1].y0, item[1].x0))


def text_hints(lines, detections, rect, headings, *, filter_margins=True):
    """The full-book pass handles margins; isolated legacy pages only have model hints."""
    paragraphs, titles, margins = [], [], []
    for d in detections:
        if d.label == 'text' and d.score >= .40:
            paragraphs.append(d.box)
        elif (d.label in ('paragraph_title', 'doc_title') or
              (d.label == 'header' and d.box.y0 > .1 * rect.height)) and d.score >= .66:
            titles.append(d.box)
        elif d.label in ('footer', 'number', 'abandon') and d.score >= .53 and _margin(d.box, rect):
            margins.append(d.box)
    keep, hints = [], list(headings)
    for text, size, box in lines:
        if (len(text) <= 4 and (box.x0 > .968 * rect.width or box.x1 < .032 * rect.width)
                and len(paragraphs) >= 3 and not any(coverage(box, b) > .5 for b in paragraphs)):
            continue
        if filter_margins and len(text) <= 50 and _margin(box, rect) and any(coverage(box, m) >= .55 for m in margins):
            continue
        keep.append((text, size, box))
        if any(coverage(box, t) >= .65 for t in titles) and 2 <= len(text) <= 78:
            hints.append(text)
    return keep, list(dict.fromkeys(hints)), paragraphs
