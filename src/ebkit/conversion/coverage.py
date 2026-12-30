"""扫描页文字层覆盖分析与补字去重。

``assess`` 在文字层分析阶段判断页面是否为整页/分片扫描图、原文字层是否
只覆盖页边、水印或局部正文，并把旋转页的原生行框和图像框统一换算到显示
坐标。只有“已有非空且非乱码的原文字层 + 页面为扫描图 + 正文存在未被文字
层覆盖的可见文字像素”时才建议本地补字；纯原生页、覆盖充分的 OCR 层、
无字页和空图页都直接复用。

``deduplicate`` 比较 OCR 行与原文字层：原生行框按 ``page.rotation_matrix``
换算到显示坐标，相同内容与位置只保留一份；原文字层只覆盖行首/行尾等
局部时只补缺失部分；宽水印或大字号行与正文行只有几何交叠时不得吞掉整行
正文；重复的 OCR 行只保留一条。返回的仍是 ``{[text, box, ...]}`` 行列表，
框为 0..1000 显示坐标。
"""
from __future__ import annotations

import math
import re
from difflib import SequenceMatcher

import fitz

__all__ = ["assess", "deduplicate"]

_SCAN_RATIO = 0.72          # 整页或分片图像合计覆盖率达到该比例即按扫描页处理
_IMAGE_MIN_SHARE = 0.005    # 计入 image_count 的最小图像面积占比
_BODY_TOP = 0.08            # 正文区域上下边界（显示坐标占比），外侧视为页边
_BODY_BOTTOM = 0.92
_BODY_SIDE = 0.04
_RENDER_EDGE = 1200         # 像素分析渲染长边
_COVER_RATIO = 0.55         # 可见文字行被原文字层墨迹覆盖的最低比例
_FULL_COVER_RATIO = 0.90    # 墨迹未完全覆盖时还要核对原文字符量是否完整
_TEXT_MATCH_RATIO = 0.80    # 原文字符估算量低于可见字形量该比例视为残缺
_MIN_LINE_INK = 24          # 认定一行可见文字所需的最少字形墨迹像素
_MIN_LINE_GLYPHS = 3
_WATERMARK_CONTRAST = 22.0  # 低于该对比度的可见行按浅色水印处理，不单独要求补字
_MAX_UNCOVERED_BOXES = 128  # 报告给二次本机识别的疑似缺字区域上限


def _union_area(boxes) -> float:
    if not boxes:
        return 0.0
    xs = sorted({round(b.x0, 2) for b in boxes} | {round(b.x1, 2) for b in boxes})
    total = 0.0
    for left, right in zip(xs, xs[1:]):
        if right <= left:
            continue
        spans = sorted((b.y0, b.y1) for b in boxes if b.x0 < right and b.x1 > left)
        covered = 0.0
        start = end = None
        for y0, y1 in spans:
            if start is None:
                start, end = y0, y1
            elif y0 <= end:
                end = max(end, y1)
            else:
                covered += end - start
                start, end = y0, y1
        if start is not None:
            covered += end - start
        total += (right - left) * covered
    return total


def _display_box(box, matrix, rect):
    try:
        value = fitz.Rect(box) * matrix
    except (TypeError, ValueError, RuntimeError):
        return None
    if not value.is_valid or value.width <= 0 or value.height <= 0:
        return None
    value = value & rect
    if value.is_empty or value.width <= 0 or value.height <= 0:
        return None
    return value


def _render_gray(page):
    long_edge = max(page.rect.width, page.rect.height, 1.0)
    scale = min(_RENDER_EDGE / long_edge, 2.0)
    return page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csGRAY,
                           alpha=False, annots=False)


def _visual_lines(pix):
    """从页面灰度渲染中找出像文字行的可见行，返回 (行列表, 字形掩码, 对比度)。"""
    import cv2
    import numpy as np

    gray = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.stride)[:, :pix.width]
    gray = np.ascontiguousarray(gray)
    h, w = gray.shape
    if h < 8 or w < 8:
        return [], np.zeros((h, w), bool), None
    sigma = max(2.0, max(h, w) / 80.0)
    background = cv2.GaussianBlur(gray, (0, 0), sigmaX=sigma, sigmaY=sigma)
    diff = background.astype(np.int16) - gray.astype(np.int16)
    sample = diff[::4, ::4]
    noise = float(np.median(np.abs(sample)))
    threshold = max(14.0, 4.0 * noise + 8.0)
    ink = diff > threshold

    count, labels, stats, _ = cv2.connectedComponentsWithStats(ink.astype(np.uint8), connectivity=8)
    long_edge = max(h, w)
    min_h = max(3.0, 0.0045 * long_edge)
    max_h = 0.085 * long_edge
    min_area = max(3.0, 0.0000015 * w * h)
    keep = np.zeros(count, dtype=bool)
    comps = []
    for i in range(1, count):
        x, y, cw, ch, area = (int(v) for v in stats[i])
        if ch < min_h or ch > max_h or cw > 0.22 * long_edge or cw < 1:
            continue
        if max(cw, ch) / max(1.0, min(cw, ch)) > 16:
            continue
        if area < min_area or area / max(1.0, cw * ch) < 0.045:
            continue
        keep[i] = True
        comps.append((x, y, x + cw, y + ch))
    glyph = keep[labels]
    if len(comps) < _MIN_LINE_GLYPHS:
        return [], glyph, diff

    candidates = []
    for fraction in (0.012, 0.020):
        kernel_w = max(5, round(fraction * long_edge)) | 1
        closed = cv2.morphologyEx(
            glyph.astype(np.uint8), cv2.MORPH_CLOSE,
            cv2.getStructuringElement(cv2.MORPH_RECT, (kernel_w, 1)))
        found, _, line_stats, _ = cv2.connectedComponentsWithStats(closed, connectivity=8)
        for i in range(1, found):
            x, y, cw, ch, _ = (int(v) for v in line_stats[i])
            if ch < 0.7 * min_h or ch > 2.6 * max_h:
                continue
            if cw < 1.6 * ch or cw < 0.02 * w:
                continue
            right, bottom = x + cw, y + ch
            inside = [c for c in comps
                      if x <= (c[0] + c[2]) / 2 <= right and y <= (c[1] + c[3]) / 2 <= bottom]
            if len(inside) < _MIN_LINE_GLYPHS:
                continue
            heights = sorted(c[3] - c[1] for c in inside)
            median_h = heights[len(heights) // 2]
            if median_h < 0.8 * min_h or median_h > max_h:
                continue
            consistent = sum(1 for c in inside if 0.45 * median_h <= c[3] - c[1] <= 2.2 * median_h)
            if consistent < 0.65 * len(inside):
                continue
            x0 = min(c[0] for c in inside)
            y0 = min(c[1] for c in inside)
            x1 = max(c[2] for c in inside)
            y1 = max(c[3] for c in inside)
            bw, bh = x1 - x0, y1 - y0
            if bw < 1.6 * bh or bh > 2.6 * median_h:
                continue
            sub = glyph[y0:y1, x0:x1]
            density = float(sub.mean())
            if density < 0.02 or density > 0.70:
                continue
            pixels = sub.shape[0] * sub.shape[1]
            contrast = float(diff[y0:y1, x0:x1][sub].mean()) if pixels else 0.0
            candidates.append(dict(box=(x0, y0, x1, y1), ink=int(sub.sum()),
                                   glyphs=len(inside), contrast=contrast))

    candidates.sort(key=lambda item: -((item['box'][2] - item['box'][0]) *
                                        (item['box'][3] - item['box'][1])))
    lines = []
    for item in candidates:
        x0, y0, x1, y1 = item['box']
        area = (x1 - x0) * (y1 - y0)
        duplicate = False
        for other in lines:
            ox0, oy0, ox1, oy1 = other['box']
            inter = (max(0, min(x1, ox1) - max(x0, ox0)) *
                     max(0, min(y1, oy1) - max(y0, oy0)))
            if inter >= 0.65 * min(area, (ox1 - ox0) * (oy1 - oy0)):
                duplicate = True
                break
        if not duplicate:
            lines.append(item)
    # 中文横画、逗号等细小部件可能被字形过滤丢掉，导致同一行被切成几段。
    # 同一基线上间距不超过一个多行高的片段合并回一行，避免把断裂当缺字。
    lines.sort(key=lambda item: (item['box'][1], item['box'][0]))
    merged = []
    for item in lines:
        x0, y0, x1, y1 = item['box']
        target = None
        for other in merged:
            ox0, oy0, ox1, oy1 = other['box']
            overlap_y = min(y1, oy1) - max(y0, oy0)
            if overlap_y < 0.6 * min(y1 - y0, oy1 - oy0):
                continue
            gap = max(x0 - ox1, ox0 - x1)
            if gap < 0 or gap > 1.3 * max(y1 - y0, oy1 - oy0):
                continue
            target = other
            break
        if target is None:
            merged.append(item)
            continue
        ox0, oy0, ox1, oy1 = target['box']
        old_ink = target['ink']
        total_ink = old_ink + item['ink']
        target['contrast'] = ((target['contrast'] * old_ink +
                               item['contrast'] * item['ink']) / max(1, total_ink))
        target['box'] = (min(ox0, x0), min(oy0, y0), max(ox1, x1), max(oy1, y1))
        target['glyphs'] += item['glyphs']
        target['ink'] = total_ink
    merged.sort(key=lambda item: (item['box'][1], item['box'][0]))
    return merged, glyph, diff


def _in_body(box, body) -> bool:
    cx = (box.x0 + box.x1) / 2
    cy = (box.y0 + box.y1) / 2
    return body.x0 - 0.03 * body.width <= cx <= body.x1 + 0.03 * body.width and body.y0 <= cy <= body.y1


def _normalized_box(box, rect) -> list[float]:
    width = max(rect.width, 1e-6)
    height = max(rect.height, 1e-6)

    def clamp(value, low, high):
        return max(low, min(high, value))

    x0 = clamp((box.x0 - rect.x0) * 1000 / width, 0.0, 1000.0)
    y0 = clamp((box.y0 - rect.y0) * 1000 / height, 0.0, 1000.0)
    x1 = clamp((box.x1 - rect.x0) * 1000 / width, 0.0, 1000.0)
    y1 = clamp((box.y1 - rect.y0) * 1000 / height, 0.0, 1000.0)
    return [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)]


def _merge_uncovered(boxes):
    """同一显示行上相邻的疑似缺字区域合并为一个行框，保持阅读顺序。"""
    merged = []
    for box in sorted(boxes, key=lambda item: (item[1], item[0])):
        x0, y0, x1, y1 = box
        height = max(1.0, y1 - y0)
        target = None
        for other in merged:
            ox0, oy0, ox1, oy1 = other
            overlap_y = min(y1, oy1) - max(y0, oy0)
            other_height = max(1.0, oy1 - oy0)
            if overlap_y < 0.6 * min(height, other_height):
                continue
            gap = max(x0 - ox1, ox0 - x1)
            if gap < 0 or gap > 1.25 * max(height, other_height):
                continue
            target = other
            break
        if target is None:
            merged.append([x0, y0, x1, y1])
            continue
        target[0] = min(target[0], x0)
        target[1] = min(target[1], y0)
        target[2] = max(target[2], x1)
        target[3] = max(target[3], y1)
    merged.sort(key=lambda item: (item[1], item[0]))
    return merged


def _text_weight(text: str) -> float:
    """按可见字形部件数估算原文字符量；中日韩字形通常拆成更多连通部件。"""
    compact = re.sub(r'\s+', '', text)
    cjk = sum(1 for char in compact if '\u3040' <= char <= '\u30ff' or
              '\u3400' <= char <= '\u9fff' or '\uf900' <= char <= '\ufaff')
    return len(compact) + 0.4 * cjk


def _line_evidence(line, native_px, glyph):
    """单个可见行被同位置、同字号原文字层行框覆盖的墨迹比例与字符估算量。"""
    import numpy as np

    bx0, by0, bx1, by1 = line['box']
    height = max(1, by1 - by0)
    center = (by0 + by1) / 2
    total = int(glyph[by0:by1, bx0:bx1].sum())
    if total <= 0:
        return 0.0, 0.0
    covered = np.zeros((by1 - by0, bx1 - bx0), dtype=bool)
    weight = 0.0
    for raw in native_px:
        rx0, ry0, rx1, ry1, text = raw
        x0, y0, x1, y1 = (int(round(value)) for value in (rx0, ry0, rx1, ry1))
        nh = max(1, y1 - y0)
        if not 0.45 <= nh / height <= 2.2:
            continue
        if abs((y0 + y1) / 2 - center) > 0.45 * max(height, nh):
            continue
        if x1 <= bx0 or x0 >= bx1:
            continue
        pad_x = max(2, int(round(0.20 * height)))
        pad_y = max(2, int(round(0.12 * height)))
        left = max(bx0, x0 - pad_x)
        right = min(bx1, x1 + pad_x)
        top = max(by0, y0 - pad_y)
        bottom = min(by1, y1 + pad_y)
        if right > left and bottom > top:
            weight += _text_weight(text)
            covered[top - by0:bottom - by0, left - bx0:right - bx0] = True
    ratio = float((glyph[by0:by1, bx0:bx1] & covered).sum()) / total
    return ratio, weight


def _aligns_with_visual(body_lines, native_box) -> bool:
    """原文字层行框是否与某条可见正文行同位置、同字号（用于区分水印和局部残缺）。"""
    x0, y0, x1, y1 = native_box[:4]
    height = max(1.0, y1 - y0)
    center = (y0 + y1) / 2
    for line in body_lines:
        lx0, ly0, lx1, ly1 = line['box']
        lh = max(1.0, ly1 - ly0)
        if not 0.45 <= height / lh <= 2.2:
            continue
        if abs(center - (ly0 + ly1) / 2) > 0.45 * max(height, lh):
            continue
        if x1 <= lx0 or x0 >= lx1:
            continue
        return True
    return False


def assess(page, native, images) -> dict:
    """分析页面图像占比、原文字层位置与未覆盖的可见正文像素。

    返回可直接序列化的字典，字段固定为 ``supplement``、``reason``、
    ``code``、``scan``、``image_ratio``、``image_count``、``text_chars``、
    ``body_coverage``、``uncovered_lines``、``ink_evidence``、
    ``uncovered_boxes``。其中 ``uncovered_boxes`` 为显示方向 0..1000 的
    疑似缺字行区域（最多 128 个，同一行相邻片段已合并），供本机二次识别。
    """
    rect = fitz.Rect(page.rect)
    width, height = max(rect.width, 1e-6), max(rect.height, 1e-6)
    area = width * height
    matrix = page.rotation_matrix

    image_boxes = []
    for item in images or ():
        try:
            value = _display_box(item['bbox'], matrix, rect)
        except (KeyError, TypeError):
            continue
        if value is not None:
            image_boxes.append(value)
    image_ratio = _union_area(image_boxes) / area
    image_count = sum(1 for box in image_boxes if box.get_area() >= _IMAGE_MIN_SHARE * area)

    native_lines = []
    for entry in native or ():
        try:
            text, _size, box = entry
        except (TypeError, ValueError):
            continue
        text = str(text or '').strip()
        if not text:
            continue
        value = _display_box(box, matrix, rect)
        if value is not None:
            native_lines.append((text, value))

    joined = '\n'.join(text for text, _ in native_lines)
    compact = re.sub(r'\s+', '', joined)
    text_chars = len(compact)
    garbled = bool(joined) and joined.count('\ufffd') > len(joined) * 0.1
    scan = bool(image_ratio >= _SCAN_RATIO or not native_lines)
    result = dict(supplement=False, reason='', code='', scan=scan,
                  image_ratio=round(image_ratio, 3), image_count=image_count,
                  text_chars=text_chars, body_coverage=0.0,
                  uncovered_lines=0, ink_evidence=0.0, uncovered_boxes=[])

    if not native_lines or text_chars == 0:
        result.update(code='no_text', reason='页面没有可提取文字')
        return result
    if garbled:
        result.update(code='bad', reason='原文字层疑似乱码，交由常规识别处理')
        return result
    if not scan:
        result.update(code='native', reason='纯原生页，保留原文字层', body_coverage=1.0)
        return result

    body = fitz.Rect(rect.x0 + _BODY_SIDE * width, rect.y0 + _BODY_TOP * height,
                     rect.x1 - _BODY_SIDE * width, rect.y1 - (1 - _BODY_BOTTOM) * height)
    body_native = []
    for text, box in native_lines:
        cy = (box.y0 + box.y1) / 2
        if body.y0 <= cy <= body.y1:
            body_native.append((text, box))

    pix = _render_gray(page)
    lines, glyph, _ = _visual_lines(pix)
    if not lines:
        result.update(code='image_only', reason='页面图像中未检测到正文文字')
        return result
    sx, sy = pix.width / width, pix.height / height
    native_px = []
    for text, box in native_lines:
        native_px.append(((box.x0 - rect.x0) * sx, (box.y0 - rect.y0) * sy,
                          (box.x1 - rect.x0) * sx, (box.y1 - rect.y0) * sy, text))

    body_lines = []
    for line in lines:
        x0, y0, x1, y1 = line['box']
        page_box = fitz.Rect(rect.x0 + x0 / sx, rect.y0 + y0 / sy,
                             rect.x0 + x1 / sx, rect.y0 + y1 / sy)
        if not _in_body(page_box, body):
            continue
        if line['ink'] < _MIN_LINE_INK or line['glyphs'] < _MIN_LINE_GLYPHS:
            continue
        ratio, weight = _line_evidence(line, native_px, glyph)
        body_lines.append({**line, 'page_box': page_box, 'coverage': ratio,
                           'native_weight': weight})

    if not body_lines:
        result.update(code='image_only', reason='页面图像中未检测到正文文字')
        return result

    strong = [line for line in body_lines if line['contrast'] >= _WATERMARK_CONTRAST]
    signal = strong or body_lines
    total_ink = sum(line['ink'] for line in signal)
    covered_ink = sum(line['ink'] * line['coverage'] for line in signal)
    uncovered = []
    for line in signal:
        partial = (line['coverage'] < _FULL_COVER_RATIO and
                   line['native_weight'] < _TEXT_MATCH_RATIO * line['glyphs'])
        if line['coverage'] < _COVER_RATIO or partial:
            uncovered.append(line)
    uncovered_ink = sum(line['ink'] for line in uncovered)
    body_coverage = covered_ink / total_ink if total_ink else 0.0
    ink_evidence = uncovered_ink / total_ink if total_ink else 0.0
    result.update(body_coverage=round(body_coverage, 3),
                  uncovered_lines=len(uncovered),
                  ink_evidence=round(ink_evidence, 3))

    if uncovered:
        boxes = _merge_uncovered([_normalized_box(line['page_box'], rect) for line in uncovered])
        result['uncovered_boxes'] = boxes[:_MAX_UNCOVERED_BOXES]
        if not body_native:
            code, reason = ('header_only',
                            f'文字层仅有页边文字（{text_chars} 字符），正文缺少可提取文字')
        else:
            aligned = 0
            for _text, box in body_native:
                native_body_px = ((box.x0 - rect.x0) * sx, (box.y0 - rect.y0) * sy,
                                  (box.x1 - rect.x0) * sx, (box.y1 - rect.y0) * sy)
                if _aligns_with_visual(body_lines, native_body_px):
                    aligned += 1
            if aligned:
                code = 'partial'
                reason = f'正文文字层不完整，{len(uncovered)} 行可见正文未被文字层覆盖'
            else:
                code = 'watermark'
                reason = '文字层疑似仅有水印等非正文文字，正文缺少可提取文字'
        result.update(supplement=True, code=code, reason=reason)
    else:
        result.update(code='complete', reason='可见正文已由原文字层覆盖')
    return result


# ---------------------------------------------------------------------------
# OCR 行去重


def _compact(text: str) -> tuple[str, list[int]]:
    """去除空白并小写化，返回紧凑文本及每个字符在原字符串中的下标。"""
    chars, positions = [], []
    for index, char in enumerate(text):
        if not char.isspace():
            chars.append(char.lower())
            positions.append(index)
    return ''.join(chars), positions


def _row_geometry(box):
    try:
        left, top, right, bottom = (float(v) for v in box)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(left) and math.isfinite(top) and math.isfinite(right)
            and math.isfinite(bottom)):
        return None
    if right <= left or bottom <= top:
        return None
    return left, top, right, bottom


def _line_relation(row_box, native_box):
    """返回两行几何关系：v_overlap、h_overlap、尺寸比与是否同行。"""
    rx0, ry0, rx1, ry1 = row_box
    nx0, ny0, nx1, ny1 = native_box
    ox = min(rx1, nx1) - max(rx0, nx0)
    oy = min(ry1, ny1) - max(ry0, ny0)
    if ox <= 0 or oy <= 0:
        return None
    rw, rh = rx1 - rx0, ry1 - ry0
    nw, nh = nx1 - nx0, ny1 - ny0
    v_ratio = oy / max(1e-9, min(rh, nh))
    h_ratio_min = ox / max(1e-9, min(rw, nw))
    h_row = ox / max(1e-9, rw)
    r_center = (ry0 + ry1) / 2
    n_center = (ny0 + ny1) / 2
    same_line = (v_ratio >= 0.35 and abs(r_center - n_center) <= 0.5 * max(rh, nh)
                 and h_ratio_min >= 0.25)
    return dict(ox=ox, oy=oy, v_ratio=v_ratio, h_ratio_min=h_ratio_min, h_row=h_row,
                width_ratio=nw / max(1e-9, rw), height_ratio=nh / max(1e-9, rh),
                same_line=same_line)


def _comparable(relation, *, strict=False) -> bool:
    if relation is None or not relation['same_line']:
        return False
    width = relation['width_ratio']
    height = relation['height_ratio']
    if strict:
        return 0.45 <= width <= 1.8 and 0.45 <= height <= 2.2
    return 0.30 <= width <= 2.0 and 0.40 <= height <= 2.4


def _pick_occurrence(compact, target, row_box, native_box):
    """在紧凑文本中挑出位置最接近原文字层框的匹配位置。"""
    start = compact.find(target)
    if start < 0:
        return None
    rx0, _, rx1, _ = row_box
    nx0, _, nx1, _ = native_box
    center_frac = ((nx0 + nx1) / 2 - rx0) / max(1e-9, rx1 - rx0)
    length = max(1, len(compact))
    best = None
    index = compact.find(target)
    while index >= 0:
        mid = (index + (len(target) - 1) / 2 + 0.5) / length
        score = abs(mid - center_frac)
        if best is None or score < best[0]:
            best = (score, index)
        index = compact.find(target, index + 1)
    if best is None:
        return None
    return best[1]


def _remaining_pieces(row, row_box, removals, original):
    """按原文字符区间切分 OCR 行，返回缺失部分的文本与收窄后的行框。"""
    rx0, ry0, rx1, ry1 = row_box
    rw = max(1e-9, rx1 - rx0)
    length = max(1, len(original))
    intervals = []
    for start, end, native_box in sorted(removals):
        if intervals and start <= intervals[-1][1]:
            previous = intervals[-1]
            intervals[-1] = (previous[0], max(previous[1], end), previous[2])
        else:
            intervals.append((start, end, native_box))
    pieces = []
    cursor = 0
    previous_native = None
    for start, end, native_box in intervals:
        if start > cursor:
            pieces.append((cursor, start, previous_native, native_box))
        cursor = max(cursor, end)
        previous_native = native_box
    if cursor < len(original):
        pieces.append((cursor, len(original), previous_native, None))

    output = []
    for start, end, left_removal, right_removal in pieces:
        text = original[start:end].strip()
        if not text:
            continue
        # 去掉首尾空白后按实际内容重新定位区间。
        raw = original[start:end]
        offset = len(raw) - len(raw.lstrip())
        start += offset
        end -= len(raw) - len(raw.rstrip())
        if left_removal is not None:
            # 左侧被原文字层覆盖，剩余部分从原生片段右边界开始。
            natural_left = left_removal[2]
            left = max(rx0, min(natural_left, rx1))
        elif start == 0:
            left = rx0
        else:
            left = rx0 + rw * start / length
        if right_removal is not None:
            # 右侧被原文字层覆盖，剩余部分到原生片段左边界结束。
            natural_right = right_removal[0]
            right = max(rx0, min(natural_right, rx1))
        elif end >= len(original):
            right = rx1
        else:
            right = rx0 + rw * end / length
        if right - left < 1.0:
            left = rx0 + rw * start / length
            right = max(left + 1.0, rx0 + rw * end / length)
        if right <= left:
            continue
        # The original candidate and character offsets belong to the untrimmed line.
        piece = {k: v for k, v in row.items() if k not in ('candidate', 'candidate_engine',
                                                            'original_text', 'characters')}
        output.append(dict(piece, text=text, box=[round(left, 2), round(ry0, 2),
                                                 round(min(right, rx1), 2), round(ry1, 2)]))
    return output


def _confidence(row) -> float:
    try:
        return float(row.get('confidence') or 0)
    except (TypeError, ValueError):
        return 0.0


def _trim_row(row, row_box, original, compact, positions, native_entries):
    """尝试删去原文字层已覆盖的连续片段；无法对齐时返回 None。"""
    removals = []
    for native in native_entries:
        target = native['compact']
        if not target:
            continue
        index = _pick_occurrence(compact, target, row_box, native['box'])
        if index is None:
            continue
        start = positions[index]
        end = positions[index + len(target) - 1] + 1
        removals.append((start, end, native['box']))
    if not removals:
        return None
    return _remaining_pieces(row, row_box, removals, original)


def deduplicate(page, rows, native) -> list[dict]:
    """过滤与保留中的原文字层重复、部分重叠或互相重复的 OCR 行。

    ``native`` 为 ``_native(page)`` 的行 ``(text, size, fitz.Rect)``，可位于
    未旋转页坐标（由本函数按 ``page.rotation_matrix`` 换算到显示坐标）；
    ``rows`` 为 OCR 行 ``{'text', 'box', ...}``（框为 0..1000 显示坐标）。
    返回保留/补齐后的 OCR 行列表，不修改入参。
    """
    rect = fitz.Rect(page.rect)
    width, height = max(rect.width, 1e-6), max(rect.height, 1e-6)
    matrix = page.rotation_matrix

    native_entries = []
    for entry in native or ():
        try:
            text, _size, box = entry
        except (TypeError, ValueError):
            continue
        text = str(text or '').strip()
        if not text:
            continue
        value = _display_box(box, matrix, rect)
        if value is None:
            continue
        nbox = [(value.x0 - rect.x0) * 1000 / width, (value.y0 - rect.y0) * 1000 / height,
                (value.x1 - rect.x0) * 1000 / width, (value.y1 - rect.y0) * 1000 / height]
        compact, _ = _compact(text)
        if not compact:
            continue
        native_entries.append(dict(text=text, box=nbox, compact=compact))

    rows = list(rows or ())
    accepted = []
    accepted_compact = []
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        text = str(raw.get('text') or '')
        row_box = _row_geometry(raw.get('box'))
        compact, positions = _compact(text)
        if row_box is None or not compact:
            accepted.append(raw)
            accepted_compact.append('')
            continue

        duplicate = False
        conflict = False
        native_removals = []
        for native in native_entries:
            relation = _line_relation(row_box, native['box'])
            if relation is None:
                continue
            target = native['compact']
            if not relation['same_line']:
                continue
            height_ok = 0.45 <= relation['height_ratio'] <= 2.2
            strict = _comparable(relation, strict=True)
            if target == compact and height_ok:
                # 内容与位置一致：保留原文字层这一份即可。
                duplicate = True
                break
            if compact in target and height_ok:
                if strict and relation['width_ratio'] <= 1.5:
                    duplicate = True
                    break
                # OCR 行只是原文字层的一部分（左对齐、原文字层向右延伸）才判重复；
                # 两侧都超出 OCR 行的宽水印/大框原文字层不吞掉正文行。
                rx0, _, rx1, _ = row_box
                nx0, _, nx1, _ = native['box']
                row_width = max(1e-9, rx1 - rx0)
                if rx0 - nx0 <= 0.10 * row_width and nx1 - rx1 >= -0.05 * row_width:
                    duplicate = True
                    break
                continue
            if target in compact and height_ok:
                # 原文字层只覆盖 OCR 行的一部分（行首/行尾或中间片段），只补缺失部分；
                # 远宽于正文行的原文字层按水印处理，既不裁剪也不吞掉整行。
                if relation['width_ratio'] <= 1.5:
                    native_removals.append(native)
                continue
            if strict:
                # 同一行、几何相近但文本不同：保留可靠原文，避免同位置重复。
                # 宽水印/大字号行不满足 strict 条件，不会吞掉正文行。
                if (relation['width_ratio'] <= 1.4 or
                        SequenceMatcher(None, compact, target).ratio() >= 0.55):
                    conflict = True
                    break
        if duplicate:
            continue
        if conflict:
            continue
        if native_removals:
            trimmed = _trim_row(raw, row_box, text, compact, positions, native_removals)
            if trimmed is not None:
                for item in trimmed:
                    accepted.append(item)
                    accepted_compact.append(_compact(item['text'])[0])
                continue

        # 与已接受的 OCR 行之间去重：同内容/包含且同行重叠只留一条。
        merged = False
        for index, previous in enumerate(accepted):
            previous_box = _row_geometry(previous.get('box'))
            if previous_box is None or not accepted_compact[index]:
                continue
            relation = _line_relation(row_box, previous_box)
            if relation is None or not _comparable(relation, strict=True):
                continue
            previous_text = accepted_compact[index]
            if previous_text == compact:
                if _confidence(raw) > _confidence(accepted[index]):
                    accepted[index] = raw
                merged = True
                break
            if compact in previous_text:
                merged = True
                break
            if previous_text in compact:
                accepted[index] = raw
                accepted_compact[index] = compact
                merged = True
                break
            # 同一行高重叠但内容不同：保留更长的一条（同时优先有置信度的行）。
            if (relation['v_ratio'] >= 0.6 and relation['h_ratio_min'] >= 0.6):
                previous_raw = accepted[index]
                confidence = _confidence(raw)
                previous_confidence = _confidence(previous_raw)
                keep_new = (len(compact) > len(previous_text) or
                            (len(compact) == len(previous_text) and confidence > previous_confidence))
                if keep_new:
                    accepted[index] = raw
                    accepted_compact[index] = compact
                merged = True
                break
        if merged:
            continue
        accepted.append(raw)
        accepted_compact.append(compact)
    return accepted
