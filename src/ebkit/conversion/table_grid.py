"""结构化表格的网格校验与本地识别。

编辑器的 ``rows`` 与 ``grid`` 都以表格框的千分比保存：``rows`` 是紧凑行列表
（只记录单元格起点，跨行覆盖的格位不重复），``grid.x`` / ``grid.y`` 是相对
表格框的递增分隔线。本模块只做本地计算：PyMuPDF 取文字与渲染、OpenCV 分析
格线、可选的本地 RapidOCR 填格；不会访问网络，也不写任何文件。
"""
from __future__ import annotations

import bisect
import math
import re
import statistics
import threading
import unicodedata
from pathlib import Path

import fitz

from .reflow import join_text

MAX_ROWS = 200
MAX_COLS = 60
MAX_SLOTS = 5000
MAX_CELL_TEXT = 5000
_GRID_KEYS = frozenset(('x', 'y', 'header_rows'))
_CELL_KEYS = frozenset(('text', 'rowspan', 'colspan'))
_IMAGE_MAX_SIDE = 1800
_IMAGE_MAX_PIXELS = 3_200_000
_EDGE = 3.0           # 距表格框 0.3% 以内的检出线视为边框
_MERGE = 2.0          # 相距 0.2% 以内的分隔线合并为一条
_XML_BAD = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')
_MIN_COLUMN_GAP = 25.0
_MIN_ROW_GAP = 20.0
_ROW_GAP_RATIO = 0.8

_OCR_READER = None
_OCR_LOCK = threading.Lock()


def _clean_number(value):
    number = round(float(value), 4)
    if number == int(number):
        return int(number)
    return number


def _finite(value):
    """True for finite numbers without converting huge integers to float."""
    if type(value) is int:
        return True
    return type(value) is float and math.isfinite(value)


def _merge_intervals(intervals, gap=0.0):
    merged = []
    for start, end in sorted((float(a), float(b)) for a, b in intervals if b > a):
        if merged and start <= merged[-1][1] + gap:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def _axis(value, name, limit):
    if not isinstance(value, (list, tuple)):
        raise ValueError(f'表格 {name} 分隔线必须是数字数组')
    if len(value) < 2:
        raise ValueError(f'表格 {name} 分隔线至少需要两条')
    if len(value) - 1 > limit:
        raise ValueError(f'表格超过限制（最多 {MAX_ROWS} 行、{MAX_COLS} 列）')
    numbers = []
    for item in value:
        if not _finite(item):
            raise ValueError(f'表格 {name} 分隔线只能包含有限数字')
        if item < 0 or item > 1000:
            raise ValueError(f'表格 {name} 分隔线必须在 0 到 1000 之间')
        numbers.append(_clean_number(item))
    if numbers[0] != 0 or numbers[-1] != 1000:
        raise ValueError(f'表格 {name} 分隔线必须从 0 开始、以 1000 结束')
    for left, right in zip(numbers, numbers[1:]):
        if right <= left:
            raise ValueError(f'表格 {name} 分隔线必须严格递增')
    return numbers


def _grid(value):
    if not isinstance(value, dict):
        raise ValueError('表格网格必须是对象')
    missing = _GRID_KEYS - set(value)
    if missing:
        raise ValueError('表格网格缺少字段：' + '、'.join(sorted(missing)))
    extra = set(value) - _GRID_KEYS
    if extra:
        raise ValueError('表格网格包含未知字段：' + '、'.join(sorted(map(str, extra))))
    header = value['header_rows']
    if type(header) is not int or header < 0:
        raise ValueError('表头行数必须是非负整数')
    x = _axis(value['x'], 'x', MAX_COLS)
    y = _axis(value['y'], 'y', MAX_ROWS)
    rows, cols = len(y) - 1, len(x) - 1
    if rows * cols > MAX_SLOTS:
        raise ValueError(f'表格超过限制（最多 {MAX_SLOTS} 个格位）')
    if header > rows:
        raise ValueError('表头行数不能超过表格行数')
    return {'x': x, 'y': y, 'header_rows': header}


def _validate_rows(rows, nrows, ncols):
    if not isinstance(rows, (list, tuple)):
        raise ValueError('表格行必须是数组')
    if len(rows) != nrows:
        raise ValueError('表格行数与网格不一致')
    occupied = [[False] * ncols for _ in range(nrows)]
    placed = []
    output = []
    for r, raw_row in enumerate(rows):
        if not isinstance(raw_row, (list, tuple)):
            raise ValueError(f'第 {r + 1} 行必须是单元格数组')
        out_row = []
        col = 0
        for raw_cell in raw_row:
            if not isinstance(raw_cell, dict):
                raise ValueError(f'第 {r + 1} 行包含不是对象的单元格')
            extra = set(raw_cell) - _CELL_KEYS
            if extra:
                raise ValueError('单元格只允许 text、rowspan、colspan 字段')
            text = raw_cell.get('text', '')
            if not isinstance(text, str):
                raise ValueError('单元格 text 必须是字符串')
            if len(text) > MAX_CELL_TEXT:
                raise ValueError(f'单元格 text 不能超过 {MAX_CELL_TEXT} 个字符')
            if _XML_BAD.search(text):
                raise ValueError('单元格 text 包含非法 XML 字符')
            rowspan = raw_cell.get('rowspan', 1)
            colspan = raw_cell.get('colspan', 1)
            if type(rowspan) is not int or rowspan < 1:
                raise ValueError('单元格 rowspan 必须是正整数')
            if type(colspan) is not int or colspan < 1:
                raise ValueError('单元格 colspan 必须是正整数')
            while col < ncols and occupied[r][col]:
                col += 1
            if col >= ncols or col + colspan > ncols:
                raise ValueError(f'第 {r + 1} 行的单元格超出网格范围')
            if r + rowspan > nrows:
                raise ValueError(f'第 {r + 1} 行的单元格超出网格范围')
            for rr in range(r, r + rowspan):
                slots = occupied[rr]
                for cc in range(col, col + colspan):
                    if slots[cc]:
                        raise ValueError('单元格相互重叠或超出网格范围')
                    slots[cc] = True
            cell = {'text': text, 'rowspan': rowspan, 'colspan': colspan}
            out_row.append(cell)
            placed.append((r, col, cell))
            col += colspan
        if not all(occupied[r]):
            raise ValueError(f'第 {r + 1} 行存在未覆盖的格位')
        output.append(out_row)
    return output, placed


def _header_ok(header, nrows, placed):
    if header > nrows:
        raise ValueError('表头行数不能超过表格行数')
    for r, _, cell in placed:
        if r < header < r + cell['rowspan']:
            raise ValueError('合并单元格不能跨越表头与表体')


def validate_table(rows, grid):
    """校验结构化表格并返回规范化结果；任何非法输入都抛出中文 ValueError。"""
    canonical = _grid(grid)
    x, y = canonical['x'], canonical['y']
    canonical_rows, placed = _validate_rows(rows, len(y) - 1, len(x) - 1)
    _header_ok(canonical['header_rows'], len(y) - 1, placed)
    return {'rows': canonical_rows, 'grid': canonical}


# --- 页面与文字 ---------------------------------------------------------------
def _display_box(value):
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError('表格区域 box 必须是 [左, 上, 右, 下] 四个数字')
    if not all(_finite(v) for v in value):
        raise ValueError('表格区域坐标必须是有限数字')
    if not all(0 <= v <= 1000 for v in value):
        raise ValueError('表格区域坐标必须在 0 到 1000 之间')
    if not (value[0] < value[2] and value[1] < value[3]):
        raise ValueError('表格区域坐标必须在 0 到 1000 之间且左上小于右下')
    return fitz.Rect(*(float(v) for v in value))


def _points(box, rect):
    return fitz.Rect(box.x0 * rect.width / 1000, box.y0 * rect.height / 1000,
                     box.x1 * rect.width / 1000, box.y1 * rect.height / 1000)


def _to_display(box, clip):
    return fitz.Rect(clip.x0 + box[0] * clip.width / 1000,
                     clip.y0 + box[1] * clip.height / 1000,
                     clip.x0 + box[2] * clip.width / 1000,
                     clip.y0 + box[3] * clip.height / 1000)


def _render(page, clip):
    side = max(clip.width, clip.height)
    zoom = min(6.0, _IMAGE_MAX_SIDE / max(side, 1e-6),
               math.sqrt(_IMAGE_MAX_PIXELS / max(clip.width * clip.height, 1e-6)))
    return page.get_pixmap(clip=clip, matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csRGB,
                           alpha=False, annots=False)


def _image_array(pix):
    import numpy as np

    return np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)[:, :, :3]


def _native_text(page, clip):
    """一次提取框内全部字符，避免逐格重复读取整页文字。返回 (有文字, 行列表)。"""
    flags = fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES
    raw = page.get_text('rawdict', clip=clip * page.derotation_matrix, flags=flags, sort=True)
    matrix = page.rotation_matrix
    lines = []
    has_text = False
    for block in raw.get('blocks', []):
        for line in block.get('lines', []):
            chars = []
            for span in line.get('spans', []):
                for char in span.get('chars', []):
                    text = char.get('c', '')
                    if not isinstance(text, str) or not text:
                        continue
                    box = fitz.Rect(char['bbox']) * matrix
                    center = (box.tl + box.br) * 0.5
                    if text.isspace():
                        chars.append({'text': text, 'box': box})
                    elif not box.is_empty and clip.contains(center):
                        chars.append({'text': text, 'box': box})
                        has_text = True
            if any(not char['text'].isspace() for char in chars):
                lines.append(chars)
    return has_text, lines


def _native_units(lines, clip):
    units = []
    for chars in lines:
        for char in chars:
            if char['text'].isspace():
                continue
            box = char['box'] & clip
            if not box.is_empty:
                units.append({'text': char['text'], 'box': box})
    return units


def _native_line_boxes(lines, clip):
    boxes = []
    for chars in lines:
        union = fitz.Rect()
        for char in chars:
            if char['text'].isspace():
                continue
            box = char['box'] & clip
            if not box.is_empty:
                union |= box
        if not union.is_empty:
            boxes.append(union)
    return boxes


def _wide(char):
    return unicodedata.east_asian_width(char) in ('W', 'F')


def _needs_space(previous, current, left, right):
    if not left or not right:
        return False
    height = max(previous.height, current.height, 1.0)
    if current.x0 - previous.x1 <= height * 0.2:
        return False
    return not (_wide(left[-1]) or _wide(right[0]))


def _note(notes, message):
    if message not in notes:
        notes.append(message)


def _clean_text(value, notes):
    if _XML_BAD.search(value):
        value = _XML_BAD.sub('', value)
        _note(notes, '部分单元格包含非法 XML 字符，已移除，请人工确认。')
    value = value.strip()
    if len(value) > MAX_CELL_TEXT:
        value = value[:MAX_CELL_TEXT]
        _note(notes, f'部分单元格文字超过 {MAX_CELL_TEXT} 个字符，已截断，请人工确认。')
    return value


def _local_ocr(image: bytes, width: int, height: int) -> list[dict]:
    """按需加载本地 RapidOCR，并串行化调用以限制并发开销。"""
    from .pipeline import LocalReader

    global _OCR_READER
    with _OCR_LOCK:
        if _OCR_READER is None:
            _OCR_READER = LocalReader()
        return _OCR_READER(image, width, height)


def _read_ocr(pix, clip):
    try:
        rows = _local_ocr(pix.tobytes('png'), pix.width, pix.height)
    except Exception:
        return None
    return _ocr_records(rows, clip)


def _ocr_box(value, clip):
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    if not all(_finite(v) and 0 <= v <= 1000 for v in value):
        return None
    rect = _to_display(value, clip)
    return rect if not rect.is_empty else None


def _ocr_records(rows, clip):
    records = []
    for row in rows or []:
        text = row.get('text')
        box = _ocr_box(row.get('box'), clip)
        if not isinstance(text, str) or not text.strip() or box is None:
            continue
        chars = []
        for char in row.get('characters') or []:
            ctext = char.get('text')
            cbox = _ocr_box(char.get('box'), clip)
            if isinstance(ctext, str) and cbox is not None:
                chars.append({'text': ctext, 'box': cbox})
        records.append({'text': text.strip(), 'box': box, 'characters': chars})
    records.sort(key=lambda record: (record['box'].y0, record['box'].x0))
    return records


def _ocr_units(records):
    units = []
    for record in records:
        if record['characters']:
            units.extend(record['characters'])
        else:
            units.append({'text': '', 'box': record['box']})
    return units


# --- 横纵格线 ----------------------------------------------------------------
def _kernel_length(line_len, text_px):
    length = round(1.4 * text_px) if text_px and text_px > 0 else round(0.035 * line_len)
    return int(max(5, min(length, max(5, round(line_len * 0.12)))))


def _line_candidates(image, text_px):
    import cv2

    height, width = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
    smallest = min(width, height)
    block = max(3, min(31, (smallest // 2) * 2 - 1 if smallest >= 4 else 3))
    ink = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                cv2.THRESH_BINARY_INV, block, 12)
    result = {}
    for horizontal in (True, False):
        axis_len = height if horizontal else width
        line_len = width if horizontal else height
        kernel_len = _kernel_length(line_len, text_px)
        kernel = cv2.getStructuringElement(
            cv2.MORPH_RECT, (kernel_len, 1) if horizontal else (1, kernel_len))
        opened = cv2.morphologyEx(ink, cv2.MORPH_OPEN, kernel)
        count, _, stats, _ = cv2.connectedComponentsWithStats(opened, 8)
        max_thickness = max(6.0, 0.02 * min(width, height))
        segments = []
        for index in range(1, count):
            x, y, w, h, _area = stats[index]
            long_side, short_side = (w, h) if horizontal else (h, w)
            if long_side < kernel_len or short_side > max_thickness:
                continue
            pos = y + h / 2 if horizontal else x + w / 2
            start, end = (x, x + w) if horizontal else (y, y + h)
            segments.append((float(pos), int(start), int(end), int(long_side)))
        segments.sort()
        tolerance = max(2.0, min(5.0, 0.002 * axis_len))
        groups = []
        for segment in segments:
            if groups and segment[0] - groups[-1]['last'] <= tolerance:
                groups[-1]['items'].append(segment)
                groups[-1]['last'] = segment[0]
            else:
                groups.append({'items': [segment], 'last': segment[0]})
        clusters = []
        gap = max(2.0, 0.002 * line_len)
        for group in groups:
            items = group['items']
            intervals = _merge_intervals([(item[1], item[2]) for item in items], gap)
            coverage = sum(end - start for start, end in intervals) / line_len
            if coverage < 0.10:
                continue
            total = sum(item[3] for item in items) or 1
            clusters.append({'pos': sum(item[0] * item[3] for item in items) / total,
                             'intervals': intervals, 'coverage': coverage, 'source': 'image'})
        result['y' if horizontal else 'x'] = clusters
    return result


def _normalize_lines(lines, horizontal, image):
    height, width = image.shape[:2]
    axis = height if horizontal else width
    other = width if horizontal else height
    output = []
    for line in lines:
        pos = line['pos'] / axis * 1000
        intervals = _merge_intervals([(a / other * 1000, b / other * 1000)
                                      for a, b in line['intervals']])
        output.append({'pos': pos, 'intervals': intervals, 'source': 'image'})
    return output


def _text_gap_intervals(units, clip, axis, minimum):
    intervals = []
    for unit in units:
        box = unit['box']
        if axis == 'x':
            start = (box.x0 - clip.x0) / clip.width * 1000
            end = (box.x1 - clip.x0) / clip.width * 1000
        else:
            start = (box.y0 - clip.y0) / clip.height * 1000
            end = (box.y1 - clip.y0) / clip.height * 1000
        start, end = max(0.0, start), min(1000.0, end)
        if end > start:
            intervals.append((start, end))
    merged = _merge_intervals(intervals)
    gaps = []
    for (_, previous_end), (next_start, _) in zip(merged, merged[1:]):
        start = max(previous_end, _EDGE)
        end = min(next_start, 1000 - _EDGE)
        if end - start >= minimum:
            gaps.append((start, end))
    return gaps


def _text_positions(units, clip, axis, minimum, existing):
    positions = []
    for start, end in _text_gap_intervals(units, clip, axis, minimum):
        if any(start - _MERGE <= pos <= end + _MERGE for pos in existing):
            continue
        positions.append((start + end) / 2)
    return positions


def _final_axis(image_lines, text_positions):
    lines = [{'pos': 0.0, 'intervals': [], 'source': 'frame'},
             {'pos': 1000.0, 'intervals': [], 'source': 'frame'}]
    lines.extend(image_lines)
    lines.extend({'pos': float(pos), 'intervals': [], 'source': 'text'}
                 for pos in text_positions)
    lines.sort(key=lambda line: line['pos'])
    merged = []
    for line in lines:
        if merged and line['pos'] - merged[-1]['pos'] <= _MERGE:
            current = merged[-1]
            current['intervals'] = _merge_intervals(current['intervals'] + line['intervals'])
            if line['source'] == 'image':
                current['source'] = 'image'
            current['pos'] = (current['pos'] + line['pos']) / 2
        else:
            merged.append({'pos': float(line['pos']), 'intervals': list(line['intervals']),
                           'source': line['source']})
    return merged


def _positions(lines):
    values = [_clean_number(line['pos']) for line in lines]
    for left, right in zip(values, values[1:]):
        if right <= left:
            raise ValueError('检测到的表格线间距过小，无法可靠识别，请手动调整。')
    if values[0] != 0 or values[-1] != 1000:
        raise ValueError('检测到的格线超出表格框，请重新选择表格区域。')
    return values


def _coverage(intervals, start, end):
    if end <= start:
        return 0.0
    covered = 0.0
    for left, right in intervals:
        a, b = max(left, start), min(right, end)
        if b > a:
            covered += b - a
    return covered / (end - start)


def _components(nrows, ncols, x_edges, y_edges):
    parent = list(range(nrows * ncols))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left, right):
        a, b = find(left), find(right)
        if a != b:
            parent[b] = a

    for r in range(nrows):
        for c in range(1, ncols):
            if not x_edges[c][r]:
                union(r * ncols + c - 1, r * ncols + c)
    for r in range(1, nrows):
        for c in range(ncols):
            if not y_edges[r][c]:
                union((r - 1) * ncols + c, r * ncols + c)
    groups = {}
    for r in range(nrows):
        for c in range(ncols):
            groups.setdefault(find(r * ncols + c), []).append((r, c))
    return list(groups.values())


def _default_header(rows):
    count = len(rows)
    if count <= 1:
        return 0
    header = 1
    while header < count and any(
            r < header < r + cell['rowspan']
            for r, row in enumerate(rows) for cell in row):
        header = max(r + cell['rowspan'] for r, row in enumerate(rows)
                     if r < header for cell in row)
    return header if header < count else 0


# --- 填格 --------------------------------------------------------------------
def _locator(grid, clip, placed):
    nrows, ncols = len(grid['y']) - 1, len(grid['x']) - 1
    at = [[None] * ncols for _ in range(nrows)]
    for index, (r, c, cell) in enumerate(placed):
        for rr in range(r, r + cell['rowspan']):
            for cc in range(c, c + cell['colspan']):
                at[rr][cc] = index
    x, y = grid['x'], grid['y']

    def locate(point):
        nx = (point.x - clip.x0) / clip.width * 1000
        ny = (point.y - clip.y0) / clip.height * 1000
        if not (0 <= nx <= 1000 and 0 <= ny <= 1000):
            return None
        col = min(max(bisect.bisect_right(x, nx) - 1, 0), ncols - 1)
        row = min(max(bisect.bisect_right(y, ny) - 1, 0), nrows - 1)
        return at[row][col]

    return locate, len(placed)


def _apply_text(cell, text, notes):
    """只覆盖有可靠结果的格子；识别为空时保留人工内容并提示确认。"""
    if text:
        cell['text'] = text
    elif cell['text']:
        _note(notes, '部分格子没有可靠的原文字，已保留已有内容，请人工确认。')


def _join_fragments(fragments):
    text = ''
    for fragment in sorted(fragments, key=lambda item: (round(item['box'].y0, 2),
                                                        round(item['box'].x0, 2))):
        text = join_text(text, fragment['text'])
    return text


def _fill_native(lines, clip, grid, placed, notes):
    locate, count = _locator(grid, clip, placed)
    parts = [[] for _ in range(count)]
    for chars in lines:
        fragments = {}
        last_cell = None
        last_box = None
        last_text = None
        space_before = False
        for char in chars:
            text = char['text']
            if text.isspace():
                if last_cell is not None:
                    space_before = True
                continue
            if char['box'].is_empty:
                continue
            index = locate((char['box'].tl + char['box'].br) * 0.5)
            if index is None:
                last_cell, last_box, last_text, space_before = None, None, None, False
                continue
            fragment = fragments.get(index)
            if fragment is None:
                fragment = {'text': '', 'box': char['box']}
                fragments[index] = fragment
            if last_cell == index:
                if space_before:
                    fragment['text'] += ' '
                elif last_box is not None and _needs_space(last_box, char['box'], last_text, text):
                    fragment['text'] += ' '
            fragment['text'] += text
            fragment['box'] |= char['box']
            last_cell, last_box, last_text = index, char['box'], text
            space_before = False
        for index, fragment in fragments.items():
            parts[index].append(fragment)
    for index, (_, _, cell) in enumerate(placed):
        _apply_text(cell, _clean_text(_join_fragments(parts[index]), notes), notes)


def _fill_ocr(records, clip, grid, placed, notes):
    locate, count = _locator(grid, clip, placed)
    parts = [[] for _ in range(count)]
    for record in records:
        if record['characters']:
            added = {}
            for char in record['characters']:
                index = locate((char['box'].tl + char['box'].br) * 0.5)
                if index is not None and char['text']:
                    fragment = added.setdefault(index, {'text': '', 'box': char['box']})
                    fragment['text'] += char['text']
                    fragment['box'] |= char['box']
            if added:
                for index, fragment in added.items():
                    fragment['text'] = fragment['text'].strip()
                    if fragment['text']:
                        parts[index].append(fragment)
                continue
        index = locate((record['box'].tl + record['box'].br) * 0.5)
        if index is not None:
            parts[index].append({'text': record['text'], 'box': record['box']})
    for index, (_, _, cell) in enumerate(placed):
        _apply_text(cell, _clean_text(_join_fragments(parts[index]), notes), notes)


# --- detect / recognize ------------------------------------------------------
def _detect(page, clip):
    notes = []
    pix = _render(page, clip)
    image = _image_array(pix)
    records = None
    has_native, native_lines = _native_text(page, clip)
    if has_native:
        units = _native_units(native_lines, clip)
        line_boxes = _native_line_boxes(native_lines, clip)
    else:
        records = _read_ocr(pix, clip)
        if records is None:
            _note(notes, '本地 OCR 不可用，未识别到文字，请人工填写或确认。')
            units = []
            line_boxes = []
        else:
            if records:
                _note(notes, '已使用本地 RapidOCR 识别文字，请人工核对。')
            else:
                _note(notes, '未识别到文字，请人工填写。')
            units = _ocr_units(records)
            line_boxes = [record['box'] for record in records]
    thicknesses = [min(box.width, box.height) for box in line_boxes
                   if box.width > 0 and box.height > 0]
    thickness = statistics.median(thicknesses) if thicknesses else 0.0
    text_px = thickness * pix.height / clip.height
    raw = _line_candidates(image, text_px)
    if not raw['x'] and not raw['y']:
        raise ValueError('未检测到表格线，无法可靠识别表格结构，请手动添加分隔线。')
    image_x = [line for line in _normalize_lines(raw['x'], False, image)
               if _EDGE < line['pos'] < 1000 - _EDGE]
    image_y = [line for line in _normalize_lines(raw['y'], True, image)
               if _EDGE < line['pos'] < 1000 - _EDGE]
    text_x = [] if image_x else _text_positions(units, clip, 'x', _MIN_COLUMN_GAP, [])
    minimum_row_gap = max(_MIN_ROW_GAP, _ROW_GAP_RATIO * thickness / clip.height * 1000)
    text_y = _text_positions(units, clip, 'y', minimum_row_gap,
                             [line['pos'] for line in image_y])
    x_lines = _final_axis(image_x, text_x)
    y_lines = _final_axis(image_y, text_y)
    x = _positions(x_lines)
    y = _positions(y_lines)
    nrows, ncols = len(y) - 1, len(x) - 1
    if nrows > MAX_ROWS or ncols > MAX_COLS or nrows * ncols > MAX_SLOTS:
        raise ValueError('检测到的表格超过支持范围（最多 200 行、60 列、5000 个格位），请手动调整。')
    if len(x) == 2 and len(y) == 2:
        raise ValueError('未检测到内部表格线，无法可靠识别表格结构，请手动添加分隔线。')
    if not image_x:
        if text_x:
            _note(notes, '未检测到纵向格线，已根据文字位置推断列分隔线，请人工确认。')
        else:
            _note(notes, '未检测到纵向格线，请确认是否需要添加列分隔线。')
    if not image_y:
        if text_y:
            _note(notes, '未检测到横向格线，已根据文字位置推断行分隔线，请人工确认。')
        else:
            _note(notes, '未检测到横向格线，请确认是否需要添加行分隔线。')
    elif text_y:
        _note(notes, '未检测到完整的横向格线，已根据文字位置补充行分隔线，请人工确认。')
    x_edges = [[True] * nrows for _ in range(ncols + 1)]
    for c in range(1, ncols):
        if x_lines[c]['source'] == 'text':
            continue
        for r in range(nrows):
            x_edges[c][r] = _coverage(x_lines[c]['intervals'], y[r], y[r + 1]) >= 0.5
    y_edges = [[True] * ncols for _ in range(nrows + 1)]
    for r in range(1, nrows):
        if y_lines[r]['source'] == 'text':
            continue
        for c in range(ncols):
            y_edges[r][c] = _coverage(y_lines[r]['intervals'], x[c], x[c + 1]) >= 0.5
    components = []
    fallback = False
    for group in _components(nrows, ncols, x_edges, y_edges):
        rows_in = [r for r, _ in group]
        cols_in = [c for _, c in group]
        top, left = min(rows_in), min(cols_in)
        height, width = max(rows_in) - top + 1, max(cols_in) - left + 1
        if len(group) != height * width:
            fallback = True
            break
        components.append((top, left, height, width))
    if fallback:
        components = [(r, c, 1, 1) for r in range(nrows) for c in range(ncols)]
        _note(notes, '检测到无法用矩形表示的合并关系，已保留完整网格，请人工确认合并单元格。')
    rows = [[] for _ in range(nrows)]
    for top, left, height, width in sorted(components):
        rows[top].append({'text': '', 'rowspan': height, 'colspan': width})
    rows, placed = _validate_rows(rows, nrows, ncols)
    grid = {'x': x, 'y': y, 'header_rows': 0}
    grid['header_rows'] = _default_header(rows)
    _header_ok(grid['header_rows'], nrows, placed)
    if has_native:
        _fill_native(native_lines, clip, grid, placed, notes)
    elif records:
        _fill_ocr(records, clip, grid, placed, notes)
    result = validate_table(rows, grid)
    return {'rows': result['rows'], 'grid': result['grid'], 'notes': notes}


def _recognize(page, clip, body):
    notes = []
    grid = _grid(body.get('grid'))
    nrows, ncols = len(grid['y']) - 1, len(grid['x']) - 1
    rows, placed = _validate_rows(body.get('rows'), nrows, ncols)
    _header_ok(grid['header_rows'], nrows, placed)
    has_native, native_lines = _native_text(page, clip)
    if has_native:
        _fill_native(native_lines, clip, grid, placed, notes)
    else:
        pix = _render(page, clip)
        records = _read_ocr(pix, clip)
        if records is None:
            _note(notes, '本地 OCR 不可用，已保留原有文字，请人工填写或确认。')
        elif not records:
            _note(notes, '未识别到文字，已保留原有内容，请人工确认。')
        else:
            _note(notes, '已使用本地 RapidOCR 识别文字，请人工核对。')
            _fill_ocr(records, clip, grid, placed, notes)
    result = validate_table(rows, grid)
    return {'rows': result['rows'], 'grid': result['grid'], 'notes': notes}


def analyze(output: Path, n: int, body: dict) -> dict:
    """分析 ``output / 'book.pdf'`` 显示页上的表格区域。

    ``body['action']`` 为 ``detect``（分析格线并填格）或 ``recognize``（按给定
    rows/grid 填格），``box`` 为显示页 [左, 上, 右, 下] 千分比。返回
    ``{'rows': ..., 'grid': ..., 'notes': [...]}``；结构不可靠时抛中文 ValueError
    或在 notes 中提示人工确认。所有处理均在本地完成。
    """
    if not isinstance(body, dict):
        raise ValueError('表格请求必须是对象')
    action = body.get('action')
    if action not in ('detect', 'recognize'):
        raise ValueError('未知的表格操作')
    if type(n) is not int or n < 1:
        raise ValueError('页码无效')
    box = _display_box(body.get('box'))
    try:
        output = Path(output)
    except TypeError as error:
        raise ValueError('输出目录无效') from error
    path = output / 'book.pdf'
    if not path.is_file():
        raise ValueError('找不到导出 PDF，无法分析表格')
    try:
        book = fitz.open(path)
    except Exception as error:
        raise ValueError('无法读取导出 PDF 以分析表格') from error
    with book:
        if not book.is_pdf:
            raise ValueError('导出文件不是 PDF，无法分析表格')
        if n > book.page_count:
            raise ValueError('页码超出导出 PDF 范围')
        page = book[n - 1]
        clip = _points(box, page.rect) & page.rect
        if clip.width < 2 or clip.height < 2:
            raise ValueError('表格区域过小')
        if action == 'detect':
            return _detect(page, clip)
        return _recognize(page, clip, body)
