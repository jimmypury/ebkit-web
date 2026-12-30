"""扫描页隐藏文字层的安全检查、清理与重建。

隐藏文字层只包含不可见文字（PDF 渲染模式 3 或完全透明）。原生页、混排页以及
无法确认是纯扫描的页面一律保持原样，并在报告里说明原因，避免误删可见文字。
清理时先临时摘下全部注释，再用 redaction 只删除文字（图片、矢量图与原注释
原样保留），因此链接、批注和旋转不需要重新定位。
"""
from __future__ import annotations

import hashlib
import re

import fitz

SCAN_IMAGE_RATIO = 0.72
_HIDDEN_MODE = 3
_VISUAL = ('figure', 'table', 'formula')
_CJK = re.compile(r'[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef\u3000-\u303f]')
_FONT = None


class HiddenTextError(RuntimeError):
    """隐藏文字层未能安全重建；调用方不得发布当前导出结果。"""


def _font():
    global _FONT
    if _FONT is None:
        _FONT = fitz.Font('china-s')
    return _FONT


def _run_text(run):
    return ''.join(chr(c[0]) for c in run.get('chars', ()))


def _hidden_run(run):
    return run.get('type') == _HIDDEN_MODE or run.get('opacity', 1.0) <= 0.0


def _normalize(text):
    return ''.join(text.split())


def raster_hash(page, *, annots=True):
    """按固定尺度栅格化页面并返回像素哈希，用于确认可见外观未改变。"""
    rect = page.rect
    long_side = max(rect.width, rect.height, 1.0)
    scale = min(3.0, 700.0 / long_side)
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csRGB,
                          alpha=False, annots=annots)
    return hashlib.sha256(pix.samples).hexdigest()


def _scan_ratio(page):
    area = page.rect.get_area()
    if area <= 0:
        return 0.0
    total = 0.0
    for info in page.get_image_info():
        try:
            rect = fitz.Rect(info['bbox'])
        except (KeyError, TypeError, ValueError):
            continue
        if rect.is_empty or rect.is_infinite:
            continue
        total += rect.get_area()
    return min(1.0, total / area)


def _is_scan(page, page_no=None, report=None):
    report = report or {}
    if page_no is not None:
        if page_no in set(report.get('ocr_page_numbers') or ()):
            return True
        for item in report.get('coverage_pages') or ():
            if isinstance(item, dict) and item.get('page') == page_no and item.get('scan'):
                return True
    return _scan_ratio(page) >= SCAN_IMAGE_RATIO


def _detach_annotations(doc, page):
    """临时移除页面的 /Annots，返回重新加载的页面和恢复函数。

    PyMuPDF 的 apply_redactions 会删除与清除区相交的链接注释。先摘下所有注释、
    清除后再恢复原始 /Annots 数组，可以原样保留链接、批注和表单控件。
    """
    kind, value = doc.xref_get_key(page.xref, 'Annots')
    if kind == 'null' or (kind == 'array' and not value.strip('[] ')):
        return page, None
    if kind not in ('array', 'xref'):
        raise HiddenTextError('页面的注释结构无法安全读取')
    doc.xref_set_key(page.xref, 'Annots', '[]')
    page = doc.reload_page(page)
    def restore():
        doc.xref_set_key(page.xref, 'Annots', value)
        return doc.reload_page(page)
    return page, restore


def _classify(page):
    traces = page.get_texttrace()
    visible = [_run_text(r) for r in traces
               if not _hidden_run(r) and _run_text(r).strip()]
    hidden = [_run_text(r) for r in traces if _hidden_run(r) and _run_text(r)]
    content = page.get_text().strip()
    return visible, hidden, content


def _unsafe_reason(mixed):
    if mixed:
        return '页面同时包含可见文字与隐藏文字，属原生混排页，保持原文字层'
    return '原生文字页含可见文字，保持原文字层'


def _mixed_text(visible, hidden, content):
    return bool(hidden) or _normalize(content) != _normalize(''.join(visible))


def _tree_rects(page, traces):
    """收集待清除文字的范围：隐藏 trace 的文字框，以及页面全部剩余文字行。"""
    rects = []
    for run in traces:
        if _hidden_run(run) and run.get('chars'):
            rect = fitz.Rect(run['bbox'])
            if not rect.is_empty and not rect.is_infinite:
                rects.append(rect + (-1, -1, 1, 1))
    data = page.get_text('dict', flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)
    for block in data.get('blocks', ()):
        for line in block.get('lines', ()):
            spans = line.get('spans', ())
            if not any(str(span.get('text', '')).strip() for span in spans):
                continue
            rect = fitz.Rect(line['bbox'])
            if not rect.is_empty and not rect.is_infinite:
                rects.append(rect + (-1, -1, 1, 1))
    return rects


def _erase_text(page):
    rects = _tree_rects(page, page.get_texttrace())
    if not rects:
        return 0
    for rect in rects:
        page.add_redact_annot(rect, fill=False)
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE,
                          graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                          text=fitz.PDF_REDACT_TEXT_REMOVE)
    return len(rects)


def _clear_text(page, page_no=None):
    for _ in range(3):
        _erase_text(page)
        if not page.get_text().strip() and not any(
                _run_text(r).strip() for r in page.get_texttrace()):
            return
    where = f'第 {page_no} 页' if page_no is not None else '页面'
    raise HiddenTextError(f'{where}的旧隐藏文字层未能完全清除')


def _resolve_text(text, inline, kind):
    for token, spec in sorted((inline or {}).items(), key=lambda pair: len(pair[0]), reverse=True):
        if token not in text:
            continue
        if spec.get('tag') == 'math':
            replacement = ' '
        else:
            replacement = str(spec.get('value', ''))
        text = text.replace(token, replacement)
    text = text.replace('\r\n', '\n').replace('\r', '\n').replace('\t', ' ')
    if kind != 'code':
        text = re.sub(r' {2,}', ' ', text)
    return text


def _sanitize(text, font):
    """只保留当前内置字体能编码的字符，避免提取出乱码或替换字符。"""
    output = []
    dropped = 0
    for char in text:
        if char == '\n':
            output.append(char)
            continue
        code = ord(char)
        if 0xD800 <= code <= 0xDFFF:
            dropped += 1
            continue
        if char == '\u00ad':
            continue
        try:
            supported = bool(font.has_glyph(code))
        except (TypeError, ValueError):
            supported = False
        if supported:
            output.append(char)
        elif char.isspace():
            output.append(' ')
        else:
            dropped += 1
    return ''.join(output), dropped


def _tokens(line):
    tokens, word = [], ''
    for char in line:
        if char.isspace():
            if word:
                tokens.append(word)
                word = ''
            if tokens and tokens[-1] != ' ':
                tokens.append(' ')
        elif _CJK.match(char):
            if word:
                tokens.append(word)
                word = ''
            tokens.append(char)
        else:
            word += char
    if word:
        tokens.append(word)
    return tokens


def _wrap_line(line, font, size, width):
    lines, current = [], ''
    for token in _tokens(line):
        if token == ' ':
            if current and not current.endswith(' '):
                current += ' '
            continue
        candidate = current + token
        if font.text_length(candidate, fontsize=size) <= width + 1e-6:
            current = candidate
            continue
        if current.strip():
            lines.append(current.rstrip())
            current = ''
        if font.text_length(token, fontsize=size) <= width + 1e-6:
            current = token
            continue
        piece = ''
        for char in token:
            if piece and font.text_length(piece + char, fontsize=size) > width + 1e-6:
                lines.append(piece)
                piece = char
            else:
                piece += char
        current = piece
    if current.strip():
        lines.append(current.rstrip())
    return lines


def _layout_block(box, text, font):
    """在阅读块的框内按行排布文字，尽量贴近原行数与行宽。"""
    paragraphs = text.split('\n')
    line_factor = font.ascender - font.descender
    width = max(box.width, 0.1)

    def layout(size):
        line_height = size * line_factor
        lines = []
        for paragraph in paragraphs:
            if not paragraph.strip():
                lines.append('')
            else:
                lines.extend(_wrap_line(paragraph, font, size, width))
        height = len(lines) * line_height
        widest = max((font.text_length(line, fontsize=size) for line in lines if line), default=0.0)
        return lines, line_height, height, widest

    maximum = min(max(box.height / line_factor, 0.01), 400.0)
    lower = min(1.0, maximum)
    lines, _, height, widest = layout(lower)
    if height <= box.height + 1e-3 and widest <= width + 1e-3:
        best = lower
        low, high = lower, maximum
        for _ in range(20):
            mid = (low + high) / 2
            candidate, _, h, w = layout(mid)
            if h <= box.height + 1e-3 and w <= width + 1e-3:
                best, lines = mid, candidate
                low = mid
            else:
                high = mid
        size = best
    else:
        size = lower
    step = size * line_factor
    baseline = box.y0 + font.ascender * size
    return [(box.x0, baseline + index * step, line, size)
            for index, line in enumerate(lines) if line]


def _is_margin(item):
    return bool(item.get('margin')) or item.get('source') in ('header', 'footer', 'page_number')


def _layout_cell(box, text, font):
    """Keep identifiers and numeric values searchable across tall merged cells."""
    lines = text.split('\n')
    factor = font.ascender - font.descender
    width = max(font.text_length(line, fontsize=1) for line in lines)
    size = min(box.height * .88 / (factor * len(lines)), box.width * .95 / max(.01, width), 400)
    if size < 1:
        return _layout_block(box, text, font)
    y = (box.y0 + box.y1 - len(lines) * factor * size) / 2 + font.ascender * size
    return [(box.x0 + .025 * box.width, y + i * factor * size, line, size)
            for i, line in enumerate(lines) if line.strip()]


def _plan_lines(items, inline, rect, font):
    output = []
    unsupported = 0
    explicit_delete = False
    for item in items or ():
        if not isinstance(item, dict):
            continue
        kind = item.get('kind')
        if kind in _VISUAL:
            continue
        if item.get('excluded'):
            # 自动排除的页眉页脚不算人工删除；正文块被明确排除时才允许清空旧层。
            if not _is_margin(item):
                explicit_delete = True
            continue
        text = item.get('text')
        if not isinstance(text, str):
            continue
        text = _resolve_text(text, inline or {}, kind)
        text, dropped = _sanitize(text, font)
        unsupported += dropped
        if not text.strip():
            continue
        try:
            x0, y0, x1, y1 = (float(value) for value in item['box'])
        except (KeyError, TypeError, ValueError):
            raise HiddenTextError('文字块坐标无效') from None
        box = fitz.Rect(x0 * rect.width / 1000, y0 * rect.height / 1000,
                        x1 * rect.width / 1000, y1 * rect.height / 1000)
        if box.is_empty or box.is_infinite:
            raise HiddenTextError('文字块坐标为空，无法写入隐藏文字层')
        box = box & rect
        if box.is_empty:
            raise HiddenTextError('文字块位于页面之外，无法写入隐藏文字层')
        layout = _layout_cell if kind == 'cell' else _layout_block
        output.extend(layout(box, text, font))
    return output, unsupported, explicit_delete


def _with_table_cells(items):
    """Use explicitly edited table geometry for searchable cells on pure scans."""
    from .table_export import placed_cells

    for item in items:
        if (item.get('kind') != 'table' or not item.get('grid') or not item.get('rows')
                or item.get('excluded') or not any(c['text'].strip() for row in item['rows'] for c in row)):
            yield item
            continue
        left, top, right, bottom = item['box']
        x = [left + pos * (right - left) / 1000 for pos in item['grid']['x']]
        y = [top + pos * (bottom - top) / 1000 for pos in item['grid']['y']]
        for r, c, cell in placed_cells(item['rows'], len(x) - 1):
            if cell['text'].strip():
                yield dict(kind='cell', text=cell['text'],
                           box=[x[c], y[r], x[c + cell['colspan']], y[r + cell['rowspan']]])


def _with_visual_text(page, items):
    """Retain original searchable labels that belong exclusively to image regions."""
    if not any(b.get('kind') in ('table', 'figure') and not b.get('excluded') for b in items):
        return items
    if not any(b['kind'] not in _VISUAL and b.get('text') and not b.get('excluded') for b in items):
        return items  # An image-only page can keep its entire original layer.
    regions = []
    protected = []
    for i, block in enumerate(items):
        if block.get('excluded') or block['kind'] not in ('table', 'figure'):
            protected.append(fitz.Rect(block['box']))
        else:
            regions.append((i, fitz.Rect(block['box'])))
    matrix = page.rotation_matrix * fitz.Matrix(1000/page.rect.width, 1000/page.rect.height)
    data = page.get_text('dict', flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES, sort=True)
    extra = {}
    for source in data['blocks']:
        for line in source.get('lines', ()):
            rect = fitz.Rect(line['bbox']) * matrix
            area = rect.get_area()
            if not area or any((rect & b).get_area() >= .25 * area for b in protected):
                continue
            for index, box in regions:
                if (rect & box).get_area() >= .75 * area:
                    text = ''.join(span['text'] for span in line['spans'])
                    extra.setdefault(index, []).append(dict(kind='paragraph', box=list(rect), text=text))
                    break
    return [part for i, item in enumerate(items) for part in (item, *extra.get(i, ()))]


def _writer_matrix(page):
    """TextWriter 在旋转页上不会自动换算坐标；此矩阵把可见页面坐标映射回页面坐标。"""
    width, height = page.rect.width, page.rect.height
    box = page.mediabox
    crop = page.cropbox_position
    delta = width - height if page.rotation in (90, 270) else 0
    a, b, c, d, e, f = page.derotation_matrix
    return fitz.Matrix(a, -b, -c, d, c * height + e,
                       box.height - d * height - f - 2 * crop.y - box.y0 - delta)


def _write_lines(page, lines, font):
    if not lines:
        return 0
    writer = fitz.TextWriter(page.rect)
    for x, y, text, size in lines:
        writer.append((x, y), text, font=font, fontsize=size)
    page.wrap_contents()
    writer.write_text(page, render_mode=_HIDDEN_MODE, matrix=_writer_matrix(page))
    return len(lines)


def _check_content(page, expected, page_no):
    traces = page.get_texttrace()
    visible = [_run_text(run) for run in traces
               if not _hidden_run(run) and _run_text(run).strip()]
    if visible:
        raise HiddenTextError(f'第 {page_no} 页重建后的隐藏文字层出现可见文字')
    text = page.get_text()
    if _normalize(text) != expected:
        raise HiddenTextError(f'第 {page_no} 页重建后的可提取文字与校订内容不一致')
    if re.search('[\ue000-\uf8ff]', text):
        raise HiddenTextError(f'第 {page_no} 页重建后的文字层含无效占位符')


def rebuild_hidden_text(doc, page, items, inline, *, page_no=None, report=None, font=None):
    """重建一页的隐藏文字层；不适合安全清理的页面原样保留并返回原因。

    调用方需保证 ``items`` 是该校订稿的页面内容块，坐标是 0..1000 的页面比例。
    成功返回 ``{'status': 'rebuilt', 'expected': 规范化文字, 'before_hash': 内容栅格哈希, ...}``；
    跳过返回 ``{'status': 'skipped', 'reason': ...}``；校验异常抛出 :class:`HiddenTextError`。
    """
    font = font or _font()
    number = page_no if page_no is not None else page.number + 1
    page, restore = _detach_annotations(doc, page)
    result = None
    try:
        visible, hidden, content = _classify(page)
        if visible:
            result = dict(status='skipped', page=number,
                          reason=_unsafe_reason(_mixed_text(visible, hidden, content)))
        elif not _is_scan(page, number, report):
            result = dict(status='skipped', page=number,
                          reason='未检测到占主体的扫描图像，无法确认是纯扫描页')
        else:
            content_items = list(_with_table_cells(items))
            lines, unsupported, explicit_delete = _plan_lines(
                _with_visual_text(page, content_items), inline, page.rect, font)
            expected = _normalize(''.join(line[2] for line in lines))
            has_old = bool(content or hidden)
            if not lines and not has_old:
                result = dict(status='skipped', page=number,
                              reason='页面没有旧隐藏文字层，也没有可写入的文字块')
            elif not lines and not explicit_delete:
                # 扫描表格、整页图片或未识别出文字的页面没有可写块；不能静默清空旧字。
                result = dict(status='skipped', page=number,
                              reason='页面没有可写入的文字块（仅有图像、表格或未识别文字），保留原隐藏文字层')
            else:
                before_hash = raster_hash(page, annots=False)
                _clear_text(page, number)
                _write_lines(page, lines, font)
                _check_content(page, expected, number)
                if raster_hash(page, annots=False) != before_hash:
                    raise HiddenTextError(f'第 {number} 页隐藏文字层重建后可见外观发生变化')
                result = dict(status='rebuilt', page=number, expected=expected,
                              before_hash=before_hash, lines=len(lines),
                              old_text=''.join(hidden) + content, unsupported=unsupported)
    finally:
        if restore is not None:
            page = restore()
    return result


def verify_hidden_text(doc, page, expected, *, page_no=None):
    """回读校验导出的隐藏文字层：全部文字不可见且可提取内容与预期一致。"""
    number = page_no if page_no is not None else page.number + 1
    page, restore = _detach_annotations(doc, page)
    try:
        _check_content(page, expected, number)
    finally:
        if restore is not None:
            restore()


def strip_hidden_text(doc, pages=None, *, report=None):
    """在已打开的文档上清除指定纯扫描页的旧隐藏文字层。

    ``pages`` 为 1-based 页号；缺省处理全部页面。纯扫描页被原地清理（不改旋转、
    可见内容、链接与注释）；原生页、混排页和非扫描页保持原样。
    返回 ``{'stripped': [...], 'unchanged': [...], 'skipped': [{'page': n, 'reason': ...}]}``。
    清理后校验可见外观与文字残留，失败时抛出 :class:`HiddenTextError`。
    """
    total = doc.page_count
    if pages is None:
        selected = list(range(1, total + 1))
    else:
        selected = []
        for value in pages:
            if type(value) is not int or not 1 <= value <= total:
                raise ValueError('页码必须是 1 至总页数之间的整数')
            if value not in selected:
                selected.append(value)
        selected.sort()
    stripped, unchanged, skipped = [], [], []
    for number in selected:
        page = doc[number - 1]
        page, restore = _detach_annotations(doc, page)
        action, reason = 'skipped', ''
        try:
            visible, hidden, content = _classify(page)
            if visible:
                action, reason = 'skipped', _unsafe_reason(
                    _mixed_text(visible, hidden, content))
            elif not _is_scan(page, number, report):
                action, reason = 'skipped', '未检测到占主体的扫描图像，无法确认是纯扫描页'
            elif not hidden and not content:
                action, reason = 'unchanged', '没有旧隐藏文字层'
            else:
                before_hash = raster_hash(page, annots=False)
                _clear_text(page, number)
                if page.get_text().strip() or any(
                        _run_text(run).strip() for run in page.get_texttrace()):
                    raise HiddenTextError(f'第 {number} 页的旧隐藏文字层未能完全清除')
                if raster_hash(page, annots=False) != before_hash:
                    raise HiddenTextError(f'第 {number} 页清理旧隐藏文字层后可见外观发生变化')
                action = 'stripped'
        finally:
            if restore is not None:
                restore()
        if action == 'stripped':
            stripped.append(number)
        elif action == 'unchanged':
            unchanged.append(number)
        else:
            skipped.append({'page': number, 'reason': reason})
    return {'stripped': stripped, 'unchanged': unchanged, 'skipped': skipped}
