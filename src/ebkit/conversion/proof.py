"""本地校订的可移植页面快照及导出。只保存几何信息，不信任客户端文件路径。"""
from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

import fitz

from ebkit.infra.jsonio import atomic_write_text
from .document import native_rows, page_snapshot
from .layout import _crop, page_layout
from .formula import FormulaBook, public_formula
from .layout_model import LayoutReader
from .pdf_text import raster_hash, rebuild_hidden_text, verify_hidden_text
from .semantics import recover_semantics


VISUAL = ('figure', 'table', 'formula')
TYPES = (*VISUAL, 'heading', 'paragraph', 'caption', 'list', 'code', 'footnote', 'quote')


def _normal(box, rect):
    clip = fitz.Rect(box) & rect
    if clip.is_empty or clip.is_infinite:
        return [0, 0, 1000, 1000]
    return [max(0, min(1000, round(v * 1000 / dim, 4)))
            for v, dim in zip(clip, (rect.width, rect.height) * 2)]


def _points(coords, rect):
    return fitz.Rect(*(v * dim / 1000 for v, dim in zip(coords, (rect.width, rect.height) * 2))) & rect


def snapshot(folder, page, blocks, *, source='pdf', warnings=(), margins=(), rows=()):
    """将阅读顺序、原始区域、脚注与数学片段保存成可恢复的数据。"""
    n = page.number + 1
    rect = page.rect
    items = []
    inline = {}
    top = [b for b in margins if b['margin']['side'] == 'top']
    bottom = [b for b in margins if b['margin']['side'] == 'bottom']
    for i, block in enumerate([*top, *blocks, *bottom]):
        text = block.get('text', block.get('alt', ''))
        inline_formulas = []
        for marker, (tag, data) in sorted(block.get('scripts', {}).items()):
            if marker not in text:
                continue
            if tag == 'math':
                token = f'⟦公式{len(inline)+1}⟧'
                spec = {'tag': tag, 'box': _normal(data['box'] * page.rotation_matrix, rect), 'em': data['em']}
                record = {'token': token, 'box': spec['box']}
                if data.get('formula'):
                    record['formula'] = public_formula(data['formula'])
                inline_formulas.append(record)
            else:
                label = '上标' if tag == 'sup' else '下标'
                token = f'⟦{label}{len(inline)+1}·{data}⟧'
                spec = {'tag': tag, 'value': data}
            inline[token] = spec
            text = text.replace(marker, token)
        item = dict(id=f'p{n}-b{i+1}', kind=block['kind'], text=text,
                    box=_normal(block['box'], rect), level=block.get('level', 2 if block['kind']=='heading' else 1),
                    excluded=bool(block.get('excluded')), break_before=bool(block.get('new_paragraph')),
                    source=block.get('source', source), confidence=block.get('confidence'))
        if 'margin' in block:
            item['margin'] = block['margin']
            item['break_before'] = True
        if block.get('rows'):
            item['rows'] = block['rows']
        if block.get('formula'):
            item['formula'] = public_formula(block['formula'])
        if inline_formulas:
            item['inline_formulas'] = inline_formulas
        items.append(item)
    data = page_snapshot(page, items, inline, warnings, rows)
    atomic_write_text(folder / f'{n}.json', json.dumps(data, ensure_ascii=False, allow_nan=False))
    return data


def recover_page(output, page, report, detector, temp):
    """旧任务按需重建当前页，直接使用已产出 PDF 的文字层，不调用远程服务。"""
    from .pipeline import _headings, _join_titles, _native, _render

    n = page.number + 1
    folder = output / 'semantic'
    path = folder / f'{n}.json'
    if path.is_file():
        return json.loads(path.read_bytes())
    raw = _join_titles(_native(page))
    scan = (not raw or n in report.get('ocr_page_numbers', []) or
            any(fitz.Rect(info['bbox']).get_area() >= .72 * page.rect.get_area() for info in page.get_image_info()))
    scripts = {}
    display = raw
    if not scan and not any(re.search('[\ue000-\uf8ff]', t) for t, _, _ in raw):
        display = _join_titles(_native(page, scripts))
    predictions = detector.detect(page, _render)
    blocks, _ = page_layout(page, display, _headings(raw), scripts, temp, n, scan, _render, raw,
                            detections=predictions)
    recover_semantics(blocks, toc=report['outline'], page_no=n, page_rect=page.rect)
    return snapshot(folder, page, blocks, source='ocr' if scan else 'pdf', warnings=detector.warnings,
                    rows=native_rows(page, raw))


def load_page(output: Path, n: int, image: bool):
    from .pipeline import _render

    with fitz.open(output / 'book.pdf') as book:
        page = book[n-1]
        if image:
            return _render(page, 1750).tobytes('jpeg', jpg_quality=90)
        report = json.loads((output / 'report.json').read_bytes())
        with tempfile.TemporaryDirectory(dir=output) as tmp:
            return recover_page(output, page, report, LayoutReader(report.get('layout_engine', 'auto'), []), Path(tmp))


def extract_region(output, n, coords, mode, config=None):
    """按用户确认的引擎分析选区，旧请求只在本地运行，不直接写入校订稿。"""
    from .ocr import Reader
    from .pipeline import LocalReader
    from .reflow import join_text

    with fitz.open(output / 'book.pdf') as book:
        page = book[n-1]
        clip = _points(coords, page.rect)
        if min(clip.width, clip.height) < 1:
            raise ValueError('区域过小')
        if mode == 'pdf':
            text = page.get_text('text', clip=clip * page.derotation_matrix, sort=True)
            lines = text.splitlines()
        else:
            scale = min(6, 2000 / max(clip.width, clip.height))
            pix = page.get_pixmap(clip=clip, matrix=fitz.Matrix(scale, scale), alpha=False,
                                  colorspace=fitz.csRGB, annots=False)
            with Reader(config or {}, LocalReader()) as reader:
                image = pix.tobytes('png') if reader.engine == 'rapidocr' else pix.tobytes('jpeg', jpg_quality=94)
                return reader.crop(image, pix.width, pix.height)
        text = ''
        for line in lines:
            text = join_text(text, line)
        return {'text': text, 'mode': mode}


def _restore(page, items, inline, temp):
    """根据最终框坐标重新裁切。只有原始快照可以提供行内资源信息。"""
    n = page.number + 1
    blocks, texts = [], []
    serial = 0
    for j, item in enumerate(items):
        if item['excluded']:
            continue
        box = _points(item['box'], page.rect)
        kind, text = item['kind'], item['text']
        block = dict(kind=kind, box=box, new_paragraph=item['break_before'], level=item['level'])
        if item.get('source') in ('header', 'footer', 'page_number'):
            block.update(new_paragraph=True, running_matter=True)
        if kind in VISUAL:
            if text:
                block['alt'] = text
            if kind == 'table' and item.get('rows'):
                block['rows'] = item['rows']
                if item.get('continue_table'):
                    block['continue_table'] = True
                if item.get('grid'):
                    block['grid'] = item['grid']
            else:
                suffix = 'jpg' if kind == 'figure' else 'png'
                image = temp / f'{n}-{j}.{suffix}'
                _crop(page, box, image, graphic=kind == 'figure')
                block.update(image=image, ratio=box.width / page.rect.width)
                if kind == 'formula' and item.get('formula'):
                    block['formula_edit'] = item['formula']
        else:
            scripts = {}
            for token, meta in inline.items():
                if token not in text:
                    continue
                marker = chr(0xe000 + serial)
                serial += 1
                text = text.replace(token, marker)
                if meta['tag'] == 'math':
                    clip = _points(meta['box'], page.rect)
                    image = temp / f'inline-{n}-{serial}.png'
                    scale = min(6, 1200 / max(clip.width, clip.height))
                    page.get_pixmap(clip=clip, matrix=fitz.Matrix(scale, scale), annots=False).save(image)
                    edit = next((v['formula'] for v in item.get('inline_formulas', [])
                                 if v['token'] == token and v.get('formula')), {})
                    scripts[marker] = ('math', {'image': image, 'em': meta['em'], 'formula_edit': edit})
                else:
                    scripts[marker] = (meta['tag'], meta['value'])
            block.update(text=text, scripts=scripts)
            texts.append(text)
        blocks.append(block)
    return {'text': '\n'.join(texts), 'blocks': blocks}


def _join_tables(pages, warnings):
    """Join only adjacent, explicitly linked tables in the EPUB view of the draft.

    Retain every row (including repeated headings) and anchor the source page
    inside its first cell. The PDF, saved grids and their OCR coordinates stay local.
    """
    previous = None
    joined = []
    for n, record in enumerate(pages, 1):
        blocks = record['blocks']
        continued = False
        for index, block in enumerate(blocks):
            if not block.get('continue_table'):
                continue
            if index or not previous or not previous.get('rows') or not block.get('rows'):
                warnings.append(f'第 {n} 页未能接续表格，需将两张结构表格排在相邻页的页尾和页首。')
                continue
            if sum(c['colspan'] for c in previous['rows'][0]) != sum(c['colspan'] for c in block['rows'][0]):
                warnings.append(f'第 {n} 页表格与上页列数不同，已保留两张独立表格。')
                continue
            previous.setdefault('continuations', []).append((n, block))
            joined.append(n)
            continued = True
        if continued:
            record['continued_table'] = True
            blocks.pop(0)
            if not blocks:
                continue
        previous = blocks[-1] if blocks and blocks[-1]['kind'] == 'table' else None
    return joined


def _page_features(page):
    """回读校验用的链接、注释与表单控件摘要，忽略对象编号变化。"""
    def norm(value):
        if value is None:
            return ''
        if isinstance(value, str):
            return value
        if isinstance(value, (list, tuple, fitz.Point, fitz.Rect)):
            return [round(float(item), 2) for item in value]
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return round(float(value), 2)
        return str(value)

    links = sorted(
        ([norm(link.get(key)) for key in
          ('kind', 'from', 'uri', 'page', 'to', 'file', 'nameddest', 'zoom')]
         for link in page.get_links()),
        key=repr)
    annots = sorted(
        ([norm(annot.type[0]), norm(annot.rect), norm(annot.info.get('content')),
          norm(annot.info.get('name'))] for annot in page.annots()),
        key=repr)
    widgets = sorted(
        ([norm(widget.field_name), norm(widget.field_value), norm(widget.rect)]
         for widget in page.widgets()),
        key=repr)
    return {'links': links, 'annots': annots, 'widgets': widgets}


def export_review(output: Path, target: Path, draft: dict, progress):
    from .epub import write_epub
    from .ingest import InputError
    from .pipeline import _verify_epub, _verify_pdf

    report = json.loads((output / 'report.json').read_bytes())
    mode = draft.get('pdf_mode', 'preserve')
    if mode not in ('preserve', 'edited', 'all'):
        raise ValueError('不支持的 PDF 导出模式')
    pages, warnings = [], []
    rebuilt_pages, kept_pages, skipped, checks = [], [], [], {}
    unsupported_chars = 0
    margin_counts = {'excluded': 0, 'restored': 0}
    formulas = FormulaBook()
    detector = None
    toc = draft['toc']
    title, author = draft['title'], draft['author']
    with fitz.open(output / 'book.pdf') as book, tempfile.TemporaryDirectory(dir=target) as tmp:
        temp = Path(tmp)
        total = book.page_count
        edited = set(map(int, draft['changes']))
        candidates = (set(range(1, total + 1)) if mode == 'all'
                      else edited if mode == 'edited' else set())
        for n in range(1, total + 1):
            page = book[n - 1]
            progress(int(85 * (n - 1) / total), f'整理校订内容 {n} / {total}')
            path = output / 'semantic' / f'{n}.json'
            if not path.is_file() and detector is None:
                detector = LayoutReader(report.get('layout_engine', 'auto'), warnings)
            data = recover_page(output, page, report, detector, temp)
            items = draft['changes'].get(str(n), data['blocks'])
            for item in items:
                if item.get('source') in ('header', 'footer', 'page_number'):
                    margin_counts['excluded' if item['excluded'] else 'restored'] += 1
            record = _restore(page, items, data['inline'], temp)
            formulas.process(record['blocks'], n,
                             lambda: progress(int(85 * (n - 1) / total), f'回验公式 · 第 {n} 页'))
            pages.append(record)
            if n in candidates:
                features = _page_features(page)
                info = rebuild_hidden_text(book, page, items, data['inline'],
                                           page_no=n, report=report)
                if info['status'] == 'rebuilt':
                    rebuilt_pages.append(n)
                    unsupported_chars += info.get('unsupported', 0)
                    checks[n] = {'expected': info['expected'], 'hash': info['before_hash'],
                                 'features': features}
                else:
                    skipped.append({'page': n, 'reason': info['reason']})
            else:
                kept_pages.append(n)
        progress(86, '写入校订书签')
        if book.get_toc() != toc:
            book.set_toc(toc)
        book.set_metadata({**(book.metadata or {}), 'title': title, 'author': author})
        verify_pdf = target / '.book.verify.pdf'
        verify_pdf.unlink(missing_ok=True)
        try:
            book.save(verify_pdf, garbage=3, deflate=True)
            progress(89, '回读验证 PDF 文字层')
            _verify_pdf(verify_pdf, total, toc, [])
            if checks:
                with fitz.open(verify_pdf) as saved:
                    for number, info in sorted(checks.items()):
                        page = saved[number - 1]
                        if raster_hash(page, annots=False) != info['hash']:
                            raise InputError(f'第 {number} 页导出后的可见外观与转换结果不一致')
                        if _page_features(page) != info['features']:
                            raise InputError(f'第 {number} 页导出后的链接、注释或表单控件与原页不一致')
                        verify_hidden_text(saved, page, info['expected'], page_no=number)
            verify_pdf.replace(target / 'book.pdf')
        except Exception:
            verify_pdf.unlink(missing_ok=True)
            raise
        progress(92, '生成校订版 EPUB')
        joined_tables = _join_tables(pages, warnings)
        lang = 'zh' if any(re.search('[\u4e00-\u9fff]', p['text']) for p in pages[:50]) else 'und'
        write_epub(target / 'book.epub', title=title, author=author, pages=pages, toc=toc, language=lang)
        formula_report = formulas.finish(target, warnings)
        progress(98, '验证目录、页码和资源')
        _verify_epub(target / 'book.epub', total, toc, formula_report['formula_summary']['mathml'])
    if skipped:
        warnings.append(f'{len(skipped)} 页无法安全重建 PDF 隐藏文字层，已保持原样，原因见报告 pdf.skipped。')
    if unsupported_chars:
        warnings.append(f'PDF 隐藏文字层省略了 {unsupported_chars} 个内置字体不支持的字符，这些字符无法通过 PDF 搜索。')
    if mode == 'preserve':
        note = '校订版 EPUB 采用校订正文和区域。PDF 保留原版面和文字层，仅修改书目信息及目录。'
    elif rebuilt_pages:
        shown = '、'.join(map(str, rebuilt_pages[:20])) + (' 等' if len(rebuilt_pages) > 20 else '')
        tail = '；其余页面保持原文字层，原因见 pdf.skipped。' if skipped else '。'
        note = f'校订版 EPUB 采用校订正文和区域。PDF 保留原版面，已按校订内容重建第 {shown} 页的隐藏文字层{tail}'
    else:
        note = '校订版 EPUB 采用校订正文和区域。PDF 保留原版面和文字层（本次没有可安全重建的扫描页）。'
    summary = dict(revision=draft['revision'], title=title, author=author, pages=total, outline=toc,
                   edited_pages=sorted(map(int, draft['changes'])), reviewed_pages=draft['reviewed_pages'],
                   warnings=warnings, remote_calls=0, margins=margin_counts, **formula_report,
                   pdf_mode=mode, continued_table_pages=joined_tables,
                   pdf={'mode': mode, 'rebuilt_pages': rebuilt_pages, 'kept_pages': kept_pages,
                        'skipped': skipped},
                   note=note)
    atomic_write_text(target / 'report.json', json.dumps(summary, ensure_ascii=False, indent=2))
