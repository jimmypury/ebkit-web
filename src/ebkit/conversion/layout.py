"""将物理页转换成 EPUB 阅读块。原生页、扫描页均保留图表和公式位置。"""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import fitz

from .reflow import compose_blocks, join_text
from .region_fusion import fuse, text_hints

_MATH_FONT = re.compile(r'^(?:CM(?:MI|SY|EX|R|B|S)[A-Z]*\d|MT(?:MI|SY|EX)|MS[AB]M\d)|math|symbol', re.I)


def _inline_math(spans):
    """仅截取一行普通正文中连续的复杂数学字体片段，独立算式交给整块检测。"""
    flags = [bool(_MATH_FONT.search(s['font'])) for s in spans]
    if not any(flags) or sum(len(s['text'].strip()) for s, math in zip(spans, flags) if not math) < 6:
        return {}
    groups = {}
    i = 0
    while i < len(spans):
        start = i
        if not flags[i]:
            i += 1
            continue
        while i < len(spans) and flags[i]:
            i += 1
        group = spans[start:i]
        text = ''.join(s['text'] for s in group)
        if len(group) < 3 or not re.search(r'[=∑∫√≈≠≤≥∈→±∏∞]|[\x00-\x1f\ufffd]', text):
            continue
        box = fitz.Rect(group[0]['bbox'])
        for s in group[1:]:
            box |= fitz.Rect(s['bbox'])
        if not box.is_empty:
            groups[start] = (i, text, box)
    return groups


def native_line(spans: list[dict], scripts: dict | None) -> str:
    """只标记同一基线附近明显缩小、短小的上标下标，保留原字符。"""
    if scripts is None or len(spans) < 2:
        return ''.join(s['text'] for s in spans).strip()
    base = max(spans, key=lambda s: s['size'])
    groups = _inline_math(spans)
    result = []
    skip = 0
    for index, span in enumerate(spans):
        if index < skip:
            continue
        if index in groups and len(scripts) < 0x1800:
            skip, text, box = groups[index]
            marker = chr(0xe000 + len(scripts))
            scripts[marker] = ('math', {'box': box, 'text': text.strip(), 'size': base['size']})
            result.append((' ' if text[:1].isspace() else '') + marker + (' ' if text[-1:].isspace() else ''))
            continue
        value = span['text']
        dy = (span['origin'][1] - base['origin'][1]) / max(base['size'], 0.1)
        if (len(scripts) < 0x1800 and 0 < len(value.strip()) <= 12
                and span['size'] <= 0.92 * base['size'] and 0.1 <= abs(dy) <= 0.9):
            marker = chr(0xe000 + len(scripts))
            scripts[marker] = ('sup' if dy < 0 else 'sub', value)
            result.append(marker)
        else:
            result.append(value)
    return ''.join(result).strip()


def _verified_rows(page, table, box):
    """按字形中心复核原生表格，只有完整覆盖所有格位的矩形网格才允许合并。"""
    raw = page.get_text('rawdict', clip=box + (-3, -3, 3, 3),
                        flags=fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES)
    chars = [(c['c'], fitz.Rect(c['bbox'])) for b in raw['blocks'] for line in b.get('lines', [])
             for span in line['spans'] for c in span['chars'] if c['c'].strip()]
    bounds = fitz.Rect(table.bbox)
    xs = sorted({round(c[0], 1) for c in table.cells} | {round(bounds.x1, 1)})
    ys = sorted({round(c[1], 1) for c in table.cells} | {round(bounds.y1, 1)})
    if len(xs) != table.col_count + 1 or len(ys) != table.row_count + 1:
        return None
    used = set()
    result = []
    assigned = 0
    for r, (row, expected) in enumerate(zip(table.rows, table.extract(), strict=True)):
        output = []
        for col, (cell, value) in enumerate(zip(row.cells, expected, strict=True)):
            if not cell:
                if (r, col) not in used:
                    return None
                continue
            rect = fitz.Rect(cell)
            if round(rect.x0, 1) != xs[col] or round(rect.y0, 1) != ys[r]:
                return None
            right, bottom = xs.index(round(rect.x1, 1)), ys.index(round(rect.y1, 1))
            slots = {(i, j) for i in range(r, bottom) for j in range(col, right)}
            if not slots or used & slots:
                return None
            used.update(slots)
            value = value or ''
            if len(value) > 320 or re.search(r'[\ufffd∑∫√∏≈≠≤≥]', value):
                return None
            actual = ''.join(c for c, b in chars if rect.contains((b.tl + b.br) * .5))
            assigned += len(actual)
            if actual != ''.join(value.split()):
                return None
            content = ''
            for part in value.splitlines():
                # 连字符、数字和单位在表格中可能有特殊含义，不删除符号。
                content = content + part.strip() if content.endswith('-') else join_text(content, part)
            output.append({'text': content, 'rowspan': bottom-r, 'colspan': right-col})
        if not output:
            return None
        result.append(output)
    if assigned != sum(box.contains((b.tl + b.br) * .5) for _, b in chars):
        return None
    return result if len(used) == table.row_count * table.col_count else None


def _simple_table(page, box):
    """无法验证的网格、插图混排及数学表格保留原始裁图。"""
    if page.rotation:
        return None
    try:
        candidates = page.find_tables(clip=box + (-2, -2, 2, 2)).tables
        if len(candidates) != 1:
            return None
        table = candidates[0]
        if not (2 <= table.col_count <= 6 and 2 <= table.row_count <= 80):
            return None
        if (fitz.Rect(table.bbox) & box).get_area() < 0.78 * box.get_area():
            return None
        if any((fitz.Rect(img['bbox']) & box).get_area() > 0 and max(img['width'], img['height']) > 2
               for img in page.get_image_info()):
            return None
        return _verified_rows(page, table, box)
    except (RuntimeError, ValueError, IndexError, TypeError, AttributeError):
        return None


def _scan_exponents(pix, rect, lines, scripts):
    """回查扫描行末字母后的数字。只有像素确实高于正文基线时才标为上标。"""
    import numpy as np

    pixels = np.frombuffer(pix.samples_mv, np.uint8).reshape(pix.height, pix.width, pix.n)
    scale = fitz.Matrix(pix.width / rect.width, pix.height / rect.height)
    output = []
    for text, size, box in lines:
        match = re.search(r'(?<=[a-zA-Z])([0-9])(?=[.,，。;；:]?$)', text)
        if match and len(scripts) < 0x1800 and not re.search('[\ue000-\uf8ff]', text):
            x0, y0, x1, y1 = (box * scale).irect
            h = y1 - y0
            if h >= 16 and x1 - x0 > h:
                # 按列投影合并同一数字的断笔，排除句点等很小的标点。
                ink = pixels[max(0, y0-3):y1+3, max(0, x0):x1+4, 1] < 145
                edges = np.flatnonzero(np.diff(np.r_[False, ink.any(axis=0), False]))
                chars = []
                for left, right in edges.reshape(-1, 2)[::-1]:
                    ys = np.flatnonzero(ink[:, left:right].any(axis=1))
                    if ys[-1] - ys[0] > h * .18:
                        chars.append((left, right, ys[0], ys[-1]))
                    if len(chars) == 3:
                        break
                if len(chars) >= 2:
                    digit, base = chars[:2]
                    if (0 < digit[0] - base[1] < h * .3 and digit[1] - digit[0] < h * .55
                            and digit[2] < base[2] - h * .1 and digit[3] < base[3] - h * .2
                            and digit[3] - digit[2] < 1.1 * (base[3] - base[2])):
                        marker = chr(0xe000 + len(scripts))
                        scripts[marker] = ('sup', match[1])
                        text = text[:match.start()] + marker + text[match.end():]
        output.append((text, size, box))
    return output


def _crop(page, box, path, *, graphic):
    # 保留细小上标、分数线和图例，按区域渲染，避免在小公式中重复嵌入整页。
    pad = min(box.width, box.height) * 0.045
    pad = min(pad, max(page.rect) * 0.006)
    clip = (box + (-pad, -pad, pad, pad)) & page.rect
    zoom = min(5, 1800 / max(clip.width, clip.height), 2200 / max(page.rect))
    if not graphic:
        zoom = min(6, 1800 / max(clip.width, clip.height))
    pix = page.get_pixmap(clip=clip, matrix=fitz.Matrix(zoom, zoom), alpha=False, annots=False)
    if graphic:
        pix.save(path, output='jpeg', jpg_quality=92)
    else:
        pix.save(path, output='png')


def _margin_key(text):
    return re.sub(r'\d+', '#', ''.join(text.split()).lower())


def _full_bleed(pix, rect, lines):
    """带少量标题的满版照片可能没有可供分割的纸边，检查文字以外的纹理。"""
    if sum(len(t) for t, _, _ in lines) > 180:
        return False
    import cv2
    import numpy as np

    rgb = np.frombuffer(pix.samples_mv, np.uint8).reshape(pix.height, pix.width, pix.n)
    thumb = cv2.resize(rgb, (192, 192), interpolation=cv2.INTER_AREA)
    # 24 × 24 的块内色差，排除纯色纸面和稀疏的小标题。
    texture = thumb.reshape(8, 24, 8, 24, 3).std(axis=(1, 3)).max(axis=2) > 13
    scale = fitz.Matrix(8 / rect.width, 8 / rect.height)
    valid = np.ones((8, 8), dtype=bool)
    for _, _, box in lines:
        x, y, right, bottom = (box * scale).irect
        valid[max(0, y):bottom, max(0, x):right] = False
    return valid.sum() >= 20 and texture[valid].mean() > .55


def page_layout(page, lines, headings, scripts, work: Path, page_no: int, scan: bool, render,
                source_lines=None, *, detections=()):
    """在未旋转坐标上找原生对象，在显示坐标上排版和取图。"""
    rect = page.rect
    native = []
    if not scan:
        from .native_regions import detect_native

        native = detect_native(page, source_lines or lines)
    if page.rotation:
        matrix = page.rotation_matrix
        lines = [(txt, size, b * matrix) for txt, size, b in lines]
        native = [(kind, b * matrix) for kind, b in native]
    if scan and lines:
        from .scan_regions import detect_scan

        pix = render(page, 1600)
        found = detect_scan(pix, rect, lines)
        if not found and _full_bleed(pix, rect, lines):
            found = [('figure', rect)]
        lines = _scan_exponents(pix, rect, lines, scripts)
    elif not lines:
        found = [('figure', rect)]
    else:
        found = native

    regions = []
    merged = fuse(found, detections, rect, lines, scan) if lines else [('figure', rect, 'page', None)]
    filtered, headings, text_regions = text_hints(lines, detections, rect, headings)
    if filtered or merged:
        lines = filtered
    for j, (kind, area, source, score) in enumerate(merged):
        box = fitz.Rect(area) & rect
        if box.is_empty:
            continue
        region = {'kind': kind, 'box': box, 'source': source, 'confidence': score}
        if kind == 'figure' and box == rect:
            region['alt'] = ' '.join(t for t, _, _ in lines)[:180]
        has_script = any(scripts and any(c in scripts for c in t) and (b & box).get_area()
                         for t, _, b in lines) if kind == 'table' else False
        if kind == 'table' and not scan and not has_script:
            region['rows'] = _simple_table(page, box)
        if not region.get('rows'):
            suffix = 'jpg' if kind == 'figure' else 'png'
            path = work / f'p{page_no:04d}-{kind}-{j:03d}.{suffix}'
            _crop(page, box, path, graphic=kind == 'figure')
            region['image'] = path
            region['ratio'] = box.width / rect.width
        regions.append(region)

    # 版面算法保留行内上下标占位，写入 XHTML 时再恢复字符。
    blocks = compose_blocks(lines, regions, rect, headings, text_regions=text_regions, capture_bounds=True)
    for block in blocks:
        if 'bounds' in block:
            block['box'] = block.pop('bounds')
    if blocks and blocks[0]['kind'] == 'paragraph' and lines:
        # 不把有明确首行缩进、居中的新段或标题接到前一页的末尾。
        first = min(lines, key=lambda line: (line[2].y0, line[2].x0))
        body = [b.x0 for t, _, b in lines if b.width >= rect.width * .48 and len(t) >= 12]
        if body and first[2].x0 - min(body) >= first[1]*1.3:
            blocks[0]['new_paragraph'] = True
    for block in blocks:
        if 'text' in block and scripts:
            block['scripts'] = {c: scripts[c] for c in set(block['text']) if c in scripts}
            for marker, (tag, meta) in block['scripts'].items():
                if tag != 'math':
                    continue
                clip = (meta['box'] * page.rotation_matrix) & rect
                if clip.is_empty:
                    block['text'] = block['text'].replace(marker, meta['text'])
                    continue
                path = work / f'inline-{page_no}-{ord(marker)}.png'
                scale = min(6, 1200 / max(clip.width, clip.height))
                page.get_pixmap(clip=clip, matrix=fitz.Matrix(scale, scale), annots=False).save(path)
                meta.update(image=path, em=round(clip.width / max(1, meta['size']), 2))
    edges = {'top': set(), 'bottom': set()}
    for txt, _, b in lines:
        if len(txt) <= 90:
            if b.y1 <= rect.height * .10:
                edges['top'].add(txt)
            elif b.y0 >= rect.height * .90:
                edges['bottom'].add(txt)
    return blocks, edges


def prepare_flow(pages):
    """删去重复的页眉页脚，避免把章序和正文中的数字视为页码。"""
    repetitions = Counter()
    for page in pages:
        for side, texts in page['edges'].items():
            repetitions.update({(side, _margin_key(t)) for t in texts})
    counts = Counter(figure=0, table=0, formula=0, text_tables=0, scripts=0, inline_math=0, margins=0)
    for page in pages:
        edges = page.pop('edges')
        kept = []
        for block in page['blocks']:
            kind = block['kind']
            value = block.get('text', '').strip()
            if value and kind not in ('heading', 'code') and any(
                value in texts and (re.fullmatch(r'[-—· ]*\d{1,5}[-—· ]*', value)
                                    or repetitions[side, _margin_key(value)] >= max(3, len(pages)*.32))
                for side, texts in edges.items()
            ):
                counts['margins'] += 1
                continue
            if kind in ('figure', 'formula', 'table'):
                counts[kind] += 1
                counts['text_tables'] += int(bool(block.get('rows')))
            for tag, _ in block.get('scripts', {}).values():
                counts['inline_math' if tag == 'math' else 'scripts'] += 1
            kept.append(block)
        page['blocks'] = kept
    return dict(counts)
