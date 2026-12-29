"""一份上传生成一套独立成品。坐标在 OCR 输入与 PDF 之间以千分比传递。"""
from __future__ import annotations

import posixpath
import re
import statistics
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import fitz

from . import models, ocr
from .epub import write_epub
from .formula import FormulaBook
from .ingest import InputError, open_book
from .layout import native_line, page_layout, prepare_flow
from .layout_model import LayoutReader
from .margins import MarginIndex
from .outline import build_outline


class LocalReader:
    engine = None

    def __call__(self, image: bytes, width: int, height: int) -> list[dict]:
        if self.engine is None:
            from rapidocr_onnxruntime import RapidOCR

            self.engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
        results, _ = self.engine(image)
        lines = []
        for corners, text, confidence in results or []:
            xs, ys = zip(*corners)
            if text.strip() and confidence >= 0.50:
                lines.append({'text': text.strip(), 'box': [
                    min(xs)*1000/width, min(ys)*1000/height,
                    max(xs)*1000/width, max(ys)*1000/height,
                ]})
        return lines


def _native(page, scripts=None):
    data = page.get_text('dict', flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES, sort=True)
    lines = []
    for block in data['blocks']:
        for line in block.get('lines', []):
            text = native_line(line['spans'], scripts)
            if text:
                lines.append((text, max(s['size'] for s in line['spans']), fitz.Rect(line['bbox'])))
    return lines


def _join_titles(lines):
    """识别器常把同一行的章节编号和名称切开。仅合并同基线、间距较小的短标题。"""
    result = []
    normal = statistics.median(s for _, s, _ in lines) if lines else 0
    prefix = re.compile(r'(?:第[零一二三四五六七八九十百千万两〇0-9]+[章节卷部篇]|(?:chapter|part|book)\s+[\divxlcdm]+|(?:图|表|figure|fig\.?|table)\s*\d+(?:[.-]\d+)*)', re.I)
    for text, size, box in lines:
        # OCR 偶尔消掉章节号与题名间的空格。只在显著的大号短标题中恢复。
        chapter = prefix.match(text)
        if (chapter and size >= normal * 1.2 and len(text) <= 40 and
                re.fullmatch('[\u3400-\u9fff]+', text[chapter.end():])):
            text = text[:chapter.end()] + ' ' + text[chapter.end():]
        if result and len(text) <= 64:
            previous, font_size, left = result[-1]
            height = max(left.height, box.height)
            if (prefix.fullmatch(previous) and abs(left.y1 - box.y1) < height * 0.4
                    and min(box.height, left.height) >= height * 0.6
                    and -height * 0.1 <= box.x0 - left.x1 <= height * 3):
                result[-1] = (previous + ' ' + text, max(font_size, size), left | box)
                continue
        result.append((text, size, box))
    return result


def _headings(lines):
    if not lines:
        return []
    normal = statistics.median(x[1] for x in lines)
    return [text for text, size, _ in lines[:10] if size >= normal*1.18 and 2 <= len(text) <= 100
            and not re.search(r'[。！？；，]$', text)][:4]


def _outline_input(page, lines, blocks):
    """目录证据仍使用逐行原文，但图中标注、表格数字与公式不能充当章节。"""
    regions = [b['box'] for b in blocks if b['kind'] in ('figure', 'formula', 'table')]
    if regions:
        matrix = page.rotation_matrix
        lines = [(t, s, box) for t, s, box in lines if not any(
            ((box * matrix) & area).get_area() >= box.get_area() * .5 for area in regions)]
    return {'text': '\n'.join(t for t, _, _ in lines), 'headings': _headings(lines)}


def _render(page, edge):
    size = max(page.rect.width, page.rect.height)
    if not 1 <= size <= 50000 or min(page.rect.width, page.rect.height) < size / 40:
        raise InputError('页面尺寸异常，请检查源文件或将超长图片分成多页')
    scale = min(edge / size, 5.0)
    return page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csRGB, alpha=False)


def _overlay(page, rows, native, font):
    writer = fitz.TextWriter(page.rect)
    added = []
    for row in rows:
        text = ''.join(c for c in row['text'] if c.isprintable() or c == '\u3000').strip()
        x, y, right, bottom = row['box']
        box = fitz.Rect(x*page.rect.width/1000, y*page.rect.height/1000,
                        right*page.rect.width/1000, bottom*page.rect.height/1000) & page.rect
        if not text or box.is_empty or any(
                (box & rect).get_area() > 0.45 * min(box.get_area(), rect.get_area())
                for _, _, rect in native):
            continue
        size = min(box.height / (font.ascender - font.descender),
                   box.width / max(font.text_length(text, fontsize=1), 0.1))
        if size <= 0:
            continue
        writer.append((box.x0, box.y0 + font.ascender * size), text, font=font, fontsize=size)
        added.append((text, size, box))
    if added:
        # 旋转归一化或源页的 cm 变换不能传递给新写入的文字层。
        page.wrap_contents()
        writer.write_text(page, render_mode=3)
    return added


def _verify_pdf(path, count, toc, added_pages):
    with fitz.open(path) as check:
        actual = check.get_toc()
        if (check.page_count != count or not actual or len(actual) != len(toc)
                or any(not 1 <= dest[2] <= count or dest[2] != expected[2]
                       for dest, expected in zip(actual, toc))):
            raise InputError('导出 PDF 的页数或书签目标未通过回读检查')
        for page_no in added_pages:
            if not check[page_no-1].get_text().strip():
                raise InputError(f'第 {page_no} 页的文字层未通过回读检查')


def _verify_epub(path, count, toc, expected_math=None):
    with zipfile.ZipFile(path) as z:
        files = set(z.namelist())
        package = ET.fromstring(z.read('META-INF/container.xml')).find('.//{*}rootfile')
        opf = package.attrib['full-path']
        root = ET.fromstring(z.read(opf))
        folder = Path(opf).parent
        items = {item.attrib['id']: item.attrib['href'] for item in root.findall('./{*}manifest/{*}item')}
        spine = [items[node.attrib['idref']] for node in root.findall('./{*}spine/{*}itemref')]
        nav = ET.fromstring(z.read((folder / items['nav']).as_posix()))
        targets = [a.attrib['href'] for a in nav.findall('.//{*}nav//{*}a')]
        ncx = ET.fromstring(z.read((folder / items['ncx']).as_posix()))
        legacy = [node.attrib['src'] for node in ncx.findall('.//{*}content')]
        positions = []
        heading_targets = set()
        images = set()
        declared = set(items.values())
        math_docs = {node.get('href') for node in root.findall('./{*}manifest/{*}item')
                     if 'mathml' in node.get('properties', '').split()}
        math_count = 0
        for href in spine:
            body = ET.fromstring(z.read((folder / href).as_posix()))
            math = body.findall('.//{http://www.w3.org/1998/Math/MathML}math')
            if bool(math) != (href in math_docs) or any(not x.findtext(
                    './{*}semantics/{*}annotation[@encoding="application/x-tex"]') for x in math):
                raise InputError('EPUB 数学公式与 LaTeX 注解不完整')
            math_count += len(math)
            start = len(positions)
            for node in body.iter():
                anchor = node.get('id', '')
                if node.get('role') == 'doc-pagebreak':
                    if anchor != f'page-{len(positions)+1:04d}':
                        raise InputError('EPUB 原页码标记顺序不正确')
                    positions.append(href if start == len(positions) else href + '#' + anchor)
                elif anchor.startswith('heading-') and re.fullmatch('h[1-6]', node.tag.split('}')[-1]):
                    heading_targets.add((len(positions), href + '#' + anchor))
            for img in body.findall('.//{*}img'):
                path = posixpath.normpath(posixpath.join(posixpath.dirname(href), img.attrib['src']))
                images.add(path)
                if path not in declared or z.getinfo((folder / path).as_posix()).file_size == 0:
                    raise InputError('EPUB 中的正文图片未写入')
        if expected_math is not None and math_count != expected_math:
            raise InputError('EPUB 数学公式数量与回验报告不匹配')
        if (len(positions) != count or targets != legacy or len(targets) != len(toc)
                or any(not 1 <= page <= count or
                       (target != positions[page-1] and (page, target) not in heading_targets)
                       for target, (_, _, page) in zip(targets, toc))
                or images != {name for name in items.values() if name.startswith('images/')}
                or any((folder / href).as_posix() not in files for href in items.values())):
            raise InputError('EPUB 页面或目录链接未通过回读检查')


def convert(source: Path, out: Path, name: str, config: dict, progress, *, layout_engine='auto') -> dict:
    warnings = []
    counts = {'vision_calls': 0, 'decision_calls': 0}
    missed, added_pages, remote_pages, attempted = [], [], [], []
    reader = ocr.Reader(config, LocalReader())
    formulas = FormulaBook()
    font = None
    pages = []
    outline_pages = []
    layout_stats = []

    def on_image(i, total):
        progress(1 + int(i * 9 / total), f'整理图片 {i} / {total}')

    def decide(candidates):
        counts['decision_calls'] += 1
        return models.decide(config['decision'], candidates)

    progress(1, '检查源文件')
    with tempfile.TemporaryDirectory(dir=out) as work, open_book(source, on_image) as doc:
        total = doc.page_count
        meta = doc.metadata or {}
        title = (meta.get('title') or '').strip()[:300] or Path(name).stem
        author = (meta.get('author') or '').strip()[:300]
        existing = doc.get_toc()
        detector = LayoutReader(layout_engine, warnings)
        index = MarginIndex()
        pending = []
        for i, page in enumerate(doc, 1):
            pct = 10 + int(44 * (i-1) / total)
            progress(pct, f'提取文字 {i} / {total}')
            native = _native(page)
            text = '\n'.join(x[0] for x in native)
            area = max(page.rect.get_area(), 1)
            images = page.get_image_info()
            largest = max((fitz.Rect(img['bbox']).get_area()/area for img in images), default=0)
            sparse = len(re.sub(r'\s+', '', text)) < 16
            bad = text.count('\ufffd') > len(text) * 0.1
            needs = not text or bad or (sparse and largest > 0.55)
            lines = native
            if needs:
                if page.rotation:
                    page.remove_rotation()
                    native = _native(page)
                    lines = native
                    images = page.get_image_info()
                progress(pct, f'{ocr.NAMES["rapidocr" if reader.disabled else reader.engine]} 识别页面 {i} / {total}')
                pix = _render(page, 2000)
                jpeg = pix.tobytes('jpeg', jpg_quality=91)
                try:
                    rows = reader.page(jpeg, pix.width, pix.height, i, warnings)
                except models.ModelError as error:
                    raise InputError(str(error)) from None
                if reader.remote and reader.events[-1]['attempted']:
                    counts['vision_calls'] += 1
                    attempted.append(i)
                    if reader.events[-1]['engine'] == 'remote':
                        remote_pages.append(i)
                if font is None:
                    font = fitz.Font('china-s')
                added = _overlay(page, rows, [] if bad else native, font)
                if added:
                    added_pages.append(i)
                    # OCR 已给出阅读顺序，同一行右侧文本框可能比左侧高出一两个像素。
                    lines = added if bad or not native else sorted(native + added, key=lambda line: line[2].y0)
                elif not text or bad:
                    missed.append(i)
                    lines = []
                if bad:
                    warnings.append(f'第 {i} 页原有文字疑似乱码，PDF 中仍可能保留原乱码。')
                del pix, jpeg
            # 有 OCR 层的扫描 PDF 仍需视觉版面分割。是否需要补字与是否有图互相独立。
            scan = largest >= .72 or source.suffix.lower() == '.zip' or not native
            progress(pct, f'分析版面 {i} / {total}')
            detections = detector.detect(page, _render)
            index.observe(page, lines, detections, images)
            pending.append((lines, detections, scan, needs))
            if i % 25 == 0:
                fitz.TOOLS.store_shrink(75)

        progress(54, '核对全书页眉、页脚和印刷页码')
        for i, margins in enumerate(index.resolve(), 1):
            pct = 55 + int(27 * (i-1) / total)
            progress(pct, f'重建阅读顺序 {i} / {total}')
            page = doc[i-1]
            raw, detections, scan, needs = pending[i-1]
            pending[i-1] = None
            omitted = {item['line_index'] for item in margins if item['line_index'] is not None}
            lines = _join_titles([line for j, line in enumerate(raw) if j not in omitted])
            hints = _headings(lines)
            scripts = {}
            display_lines = lines
            if not scan and not needs and not any(re.search('[\ue000-\uf8ff]', t) for t, _, _ in lines):
                display_lines = _join_titles([line for j, line in enumerate(_native(page, scripts)) if j not in omitted])
            blocks, _ = page_layout(page, display_lines, hints, scripts, Path(work), i, scan,
                                    _render, lines, detections=detections, margins=margins)
            def on_formula():
                progress(pct, f'数学公式识别与回验 · 第 {i} 页')

            formulas.process(blocks, i, on_formula)
            layout_stats.append({'page': i, 'text_regions': sum(d.label == 'text' and d.score >= .4 for d in detections),
                                 'input_lines': len(raw), 'margins': len(margins),
                                 'paragraphs': sum(b['kind'] == 'paragraph' for b in blocks)})
            candidates = {b['margin']['printed'] for b in margins if b['margin']['printed'] is not None}
            outline_pages.append({**_outline_input(page, lines, blocks),
                                  'printed': next(iter(candidates)) if len(candidates) == 1 else None})
            pages.append({'text': '\n'.join(x[0] for x in lines), 'headings': hints,
                          'blocks': blocks, 'margins': margins})
            if i % 25 == 0:
                fitz.TOOLS.store_shrink(75)
        if remote_pages:
            warnings.append('识图模型生成的文字与坐标未逐字校对，引用前请对照原页。')
        if missed:
            warnings.append(f'{len(missed)} 页未识别到文字，已保留原图。请检查空白页或图版，页码见报告。')
        progress(83, '核对章节与跳转页码')
        toc, origin, notes = build_outline(outline_pages, existing, decide if 'decision' in config else None)
        warnings.extend(notes)
        progress(87, '写入 PDF 文字层与书签')
        if toc != existing:
            doc.set_toc(toc)
        if not meta.get('title'):
            doc.set_metadata({**meta, 'title': title})
        pdf = out / 'book.pdf'
        doc.save(pdf, garbage=3, deflate=True)
        progress(92, '重排段落，生成图文 EPUB 与导航目录')
        layout = prepare_flow(pages)
        from .proof import snapshot
        from .semantics import recover_semantics

        roles = {}
        recognized = set(added_pages)
        for n, record in enumerate(pages, 1):
            page = doc[n-1]
            recover_semantics(record['blocks'], toc=toc, page_no=n, page_rect=page.rect)
            snapshot(out / 'semantic', page, record['blocks'], source='ocr' if n in recognized else 'pdf',
                     margins=record['margins'])
            for block in record['blocks']:
                roles[block['kind']] = roles.get(block['kind'], 0) + 1
        formula_report = formulas.finish(out, warnings)
        sample = ''.join(p['text'][:400] for p in pages[:50])
        lang = 'zh' if re.search('[\u4e00-\u9fff]', sample) else 'und'
        write_epub(out / 'book.epub', title=title, author=author, pages=pages, toc=toc, language=lang)
        progress(98, '回读验证成品')
        _verify_pdf(pdf, total, toc, added_pages)
        _verify_epub(out / 'book.epub', total, toc, formula_report['formula_summary']['mathml'])
        return dict(pages=total, ocr_pages=len(added_pages), bookmarks=len(toc),
                    warnings=warnings, outline_source=origin, **counts,
                    title=title, author=author, outline=toc, pages_without_text=missed,
                    epub_layout=layout, layout_engine=detector.engine, semantic_blocks=roles,
                    layout_model_pages=detector.pages, layout_pages=layout_stats,
                    margin_items=[dict(page=n, **b['margin'], box=[round(x, 2) for x in b['box']],
                                       kind=b['kind'], confidence=b['confidence'])
                                  for n, p in enumerate(pages, 1) for b in p['margins']],
                    epub_regions=[{'page': n, 'kind': b['kind'],
                                   'box': [round(x, 2) for x in b['box']],
                                   'format': 'html' if b.get('rows') else 'image',
                                   'source': b['source'], 'confidence': b['confidence']}
                                  for n, p in enumerate(pages, 1) for b in p['blocks']
                                  if b['kind'] in ('figure', 'table', 'formula')],
                    text_pages=sum(bool(p['text']) for p in pages),
                    ocr_page_numbers=added_pages, vision_page_numbers=remote_pages,
                    vision_attempted_pages=attempted,
                    models={role: cfg['model'] for role, cfg in config.items() if role in ('vision', 'decision')},
                    **reader.report(), **formula_report)
