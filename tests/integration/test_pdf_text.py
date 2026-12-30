"""PDF 扫描页隐藏文字层：校订导出三模式、清理保护、旋转/中文/行内标记与回读校验。"""
import json
import shutil
from xml.etree import ElementTree as ET

import fitz
import pytest

pytest.importorskip('fastapi')

from ebkit.conversion.pdf_text import (  # noqa: E402
    HiddenTextError, _writer_matrix, raster_hash, rebuild_hidden_text, strip_hidden_text,
    verify_hidden_text)
from ebkit.conversion.pipeline import convert  # noqa: E402
from ebkit.conversion.proof import export_review  # noqa: E402
from ebkit.web.proof_store import ProofStore  # noqa: E402


def _image_png(texts=(), *, plain=False):
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    page.draw_rect(page.rect, color=None, fill=(0.97, 0.97, 0.94))
    if plain:
        page.draw_rect(fitz.Rect(30, 40, 370, 80), color=None, fill=(0.85, 0.88, 0.91))
        page.draw_line((40, 540), (360, 540), color=(0.45, 0.45, 0.45), width=1.5)
        page.draw_circle((335, 495), 24, color=(0.5, 0.55, 0.6), width=1.5)
    else:
        for x, y, text, size in texts:
            page.insert_text((x, y), text, fontsize=size, fontname='china-s', color=(0.1, 0.1, 0.1))
    data = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False).tobytes('png')
    doc.close()
    return data


def _place_hidden(page, entries, font, *, render_mode=3):
    writer = fitz.TextWriter(page.rect)
    for x, y, text, size in entries:
        writer.append((x, y), text, font=font, fontsize=size)
    page.wrap_contents()
    writer.write_text(page, render_mode=render_mode, matrix=_writer_matrix(page))


def _source_book(path):
    doc = fitz.open()
    # 1. 带错字的隐藏层扫描页；链接与隐藏文字重叠，另含注释。
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    for xy, text in [((40, 75), 'The river flows across the valey.'),
                     ((40, 115), 'Wrong wrod is moutain today.'),
                     ((40, 155), 'Third line of the scanned page.'),
                     ((40, 195), 'Fourth line for layout stability.')]:
        p.insert_text(xy, text, fontsize=15, render_mode=3)
    p.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(45, 98, 210, 122),
                   'uri': 'https://example.com/page1'})
    p.insert_link({'kind': fitz.LINK_GOTO, 'from': fitz.Rect(250, 300, 350, 330),
                   'page': 0, 'to': fitz.Point(10, 20)})
    note = p.add_rect_annot(fitz.Rect(250, 120, 330, 160))
    note.set_info(content='note1')
    note.update()
    mark = p.add_highlight_annot(fitz.Rect(60, 98, 200, 122))
    mark.update()
    # 2. 原生可见文字页。
    p = doc.new_page(width=400, height=600)
    p.insert_text((40, 80), 'Native page visible text one.', fontsize=15)
    p.insert_text((40, 120), 'Native page visible text two.', fontsize=15)
    # 3. 旋转 90° 的纯扫描页，隐藏文字按可见坐标写入。
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    p.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(250, 300, 350, 330),
                   'uri': 'https://example.com/rotated'})
    p.set_rotation(90)
    _place_hidden(p, [(40, 80, 'Rotated scan visble line.', 15),
                      (40, 120, 'Second rotated scan line.', 15),
                      (40, 160, 'Third rotated scan line.', 15)], fitz.Font('china-s'))
    # 4. 中文扫描页。
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    for xy, text in [((40, 74), '中文扫描页第一行内容测试'),
                     ((40, 114), '第二行中文内容也在这里'),
                     ((40, 154), '第三行用于搜索验证')]:
        p.insert_text(xy, text, fontsize=18, fontname='china-s', render_mode=3)
    # 5. 原生可见文字 + 隐藏文字混排页，含链接、批注、自由文本与表单控件。
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    p.insert_text((40, 78), 'Mixed page background image', fontsize=15)
    p.insert_text((40, 118), 'With visible native text over it.', fontsize=15)
    p.insert_text((40, 158), 'hidden wrong mixed word', fontsize=15, render_mode=3)
    p.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(45, 145, 210, 170),
                   'uri': 'https://example.com/mixed'})
    note = p.add_rect_annot(fitz.Rect(250, 250, 340, 280))
    note.set_info(content='mixed note')
    note.update()
    free = p.add_freetext_annot(fitz.Rect(250, 190, 350, 220), 'free annot text')
    free.update()
    widget = fitz.Widget()
    widget.field_name = 'field1'
    widget.field_type = fitz.PDF_WIDGET_TYPE_TEXT
    widget.rect = fitz.Rect(250, 300, 350, 330)
    widget.field_value = 'fieldval'
    p.add_widget(widget)
    # 6. 删除块：三行文字，校订稿排除第一块。
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    for xy, text in [((40, 75), 'Delete this block line one.'),
                     ((40, 115), 'Keep this block line two.'),
                     ((40, 155), 'Keep this block line three.')]:
        p.insert_text(xy, text, fontsize=15, render_mode=3)
    # 7. 只有图像/表格区域、没有可写入文字块的扫描页。
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    for xy, text in [((40, 75), 'Table figure old hidden words here.'),
                     ((40, 115), 'Second old hidden table row.'),
                     ((40, 155), 'Third old hidden table row.')]:
        p.insert_text(xy, text, fontsize=15, render_mode=3)
    # 8. 单块扫描页；校订稿明确排除整块后，隐藏层应清空。
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    p.insert_text((40, 75), 'Obsolete hidden text line one.', fontsize=15, render_mode=3)
    doc.set_toc([[1, f'Page {n}', n] for n in range(1, 9)])
    doc.save(path)
    doc.close()


def _features(page):
    return {
        'links': sorted(
            (link['kind'], tuple(round(v, 2) for v in link['from']), link.get('uri'),
             link.get('page'),
             tuple(round(v, 2) for v in link['to']) if link.get('to') is not None else None)
            for link in page.get_links()),
        'annots': sorted(
            (annot.type[0], tuple(round(v, 2) for v in annot.rect),
             str(annot.info.get('content', ''))) for annot in page.annots()),
        'widgets': sorted(
            (widget.field_name, str(widget.field_value), tuple(round(v, 2) for v in widget.rect))
            for widget in page.widgets()),
    }


def _body(epub):
    import zipfile

    with zipfile.ZipFile(epub) as archive:
        return '\n'.join(''.join(ET.fromstring(archive.read(name)).find('.//{*}body').itertext())
                         for name in archive.namelist() if name.startswith('OEBPS/text/'))


@pytest.fixture(scope='module')
def sample(tmp_path_factory):
    root = tmp_path_factory.mktemp('pdf_text_book')
    source = root / 'source.pdf'
    _source_book(source)
    out = root / 'out'
    out.mkdir()
    report = convert(source, out, source.name, {}, lambda *_: None, layout_engine='rules')
    (out / 'report.json').write_text(json.dumps(report, ensure_ascii=False))
    return {'source': source, 'out': out, 'report': report,
            'source_bytes': source.read_bytes(), 'out_bytes': (out / 'book.pdf').read_bytes()}


def _job(tmp_path, sample):
    out = tmp_path / 'output'
    shutil.copytree(sample['out'], out)
    source = tmp_path / 'source.pdf'
    shutil.copy2(sample['source'], source)
    state = ProofStore(tmp_path, {'name': source.name, 'report': sample['report']})
    return state, out, source


def _edit(state, n, mutate):
    page = state.page(n)
    data = {**state.public(state.load()), **page, 'reviewed': True}
    mutate(data['blocks'])
    state.save(data)


def _edit_all(state):
    def first(blocks):
        target = next(block for block in blocks if 'valey' in block['text'])
        target['text'] = (target['text'].replace('valey', 'valley')
                          .replace('wrod', 'word').replace('moutain', 'mountain'))
    _edit(state, 1, first)

    def rotated(blocks):
        target = next(block for block in blocks if 'visble' in block['text'])
        target['text'] = target['text'].replace('visble', 'visible')
    _edit(state, 3, rotated)

    def chinese(blocks):
        target = next(block for block in blocks if '搜索验证' in block['text'])
        target['text'] = '第三行已校订新词'
    _edit(state, 4, chinese)

    def delete_block(blocks):
        target = next(block for block in blocks if 'Delete this block' in block['text'])
        target['excluded'] = True
    _edit(state, 6, delete_block)

    def figure_only(blocks):
        blocks[:] = [{'id': 'p7-b1', 'kind': 'figure', 'text': '', 'box': [0, 0, 1000, 1000],
                      'level': 1, 'excluded': False, 'break_before': False}]
    _edit(state, 7, figure_only)

    def exclude_all(blocks):
        target = next(block for block in blocks if 'Obsolete hidden' in block['text'])
        target['excluded'] = True
    _edit(state, 8, exclude_all)


def test_export_modes_rebuild_hidden_layer_and_protect_pages(tmp_path, sample):
    state, out, source = _job(tmp_path, sample)
    _edit_all(state)
    # 在待重建的中文页补上自由文本批注与表单控件，验证重建时一并保护。
    with fitz.open(out / 'book.pdf') as doc:
        page = doc[3]
        free = page.add_freetext_annot(fitz.Rect(250, 250, 360, 290), 'side note p4')
        free.update()
        widget = fitz.Widget()
        widget.field_name = 'page4field'
        widget.field_type = fitz.PDF_WIDGET_TYPE_TEXT
        widget.rect = fitz.Rect(250, 310, 360, 340)
        widget.field_value = 'page4val'
        page.add_widget(widget)
        patched = out / 'patched.pdf'
        doc.save(patched, garbage=3, deflate=True)
    patched.replace(out / 'book.pdf')
    before_out = (out / 'book.pdf').read_bytes()
    report = sample['report']
    total = report['pages']
    targets = {}
    for mode in ('preserve', 'edited', 'all'):
        target = tmp_path / f'export-{mode}'
        target.mkdir()
        export_review(out, target, {**state.load(), 'pdf_mode': mode}, lambda *_: None)
        targets[mode] = target
    # 原书、原转换结果均未被修改；EPUB 始终使用校订正文。
    assert (source).read_bytes() == sample['source_bytes']
    assert (out / 'book.pdf').read_bytes() == before_out
    for mode, target in targets.items():
        assert (target / 'book.pdf').is_file() and (target / 'book.epub').is_file()
        text = _body(target / 'book.epub')
        assert 'valley' in text and 'mountain' in text and 'visible' in text and '校订新词' in text
        assert 'valey' not in text and 'wrod' not in text and 'moutain' not in text
        assert 'visble' not in text and '搜索验证' not in text and 'Delete this block line one.' not in text
        assert 'Keep this block line two.' in text and 'Obsolete hidden text line one.' not in text
    assert (targets['preserve'] / 'book.pdf').read_bytes() != (targets['edited'] / 'book.pdf').read_bytes()

    with fitz.open(out / 'book.pdf') as original:
        original_pages = {n: original[n - 1] for n in range(1, total + 1)}
        original_text = {n: page.get_text() for n, page in original_pages.items()}
        original_features = {n: _features(page) for n, page in original_pages.items()}
        original_hashes = {n: raster_hash(page, annots=False) for n, page in original_pages.items()}
        original_annots_hashes = {n: raster_hash(page, annots=True)
                                  for n, page in original_pages.items()}

    # preserve：原文字层完全保留，只更新目录/书目与 EPUB。
    manifest = json.loads((targets['preserve'] / 'report.json').read_bytes())
    assert manifest['pdf_mode'] == 'preserve'
    assert manifest['pdf'] == {'mode': 'preserve', 'rebuilt_pages': [],
                               'kept_pages': list(range(1, total + 1)), 'skipped': []}
    with fitz.open(targets['preserve'] / 'book.pdf') as doc:
        assert doc.page_count == total and doc.get_toc() == report['outline']
        for n in range(1, total + 1):
            assert doc[n - 1].get_text() == original_text[n]
            assert raster_hash(doc[n - 1], annots=True) == original_annots_hashes[n]
        assert 'valey' in doc[0].get_text() and '搜索验证' in doc[3].get_text()
        assert 'Delete this block line one.' in doc[5].get_text()

    expected = {
        'edited': {'rebuilt': [1, 3, 4, 6, 8], 'kept': [2, 5], 'skipped': [7]},
        'all': {'rebuilt': [1, 3, 4, 6, 8], 'kept': [], 'skipped': [2, 5, 7]},
    }
    for mode in ('edited', 'all'):
        manifest = json.loads((targets[mode] / 'report.json').read_bytes())
        assert manifest['pdf_mode'] == mode
        summary = manifest['pdf']
        assert summary['mode'] == mode
        assert summary['rebuilt_pages'] == expected[mode]['rebuilt']
        assert summary['kept_pages'] == expected[mode]['kept']
        skipped = summary['skipped']
        assert [item['page'] for item in skipped] == expected[mode]['skipped']
        assert all(item['reason'] for item in skipped)
        if mode == 'edited':
            assert '没有可写入的文字块' in skipped[0]['reason']
            assert '保留原隐藏文字层' in skipped[0]['reason']
            assert any('1 页无法安全重建' in warning for warning in manifest['warnings'])
        else:
            reasons = {item['page']: item['reason'] for item in skipped}
            assert '原生文字页' in reasons[2]
            assert '混排' in reasons[5]
            assert '没有可写入的文字块' in reasons[7]
            assert any('3 页无法安全重建' in warning for warning in manifest['warnings'])
        pages = expected[mode]['rebuilt'] + expected[mode]['kept'] + expected[mode]['skipped']
        assert sorted(pages) == list(range(1, total + 1))
        assert not (set(expected[mode]['rebuilt']) & set(expected[mode]['kept']))

        with fitz.open(targets[mode] / 'book.pdf') as doc:
            assert doc.page_count == total and doc.get_toc() == report['outline']
            # 原生页与混排页保持原样，旧隐藏层与注释未动。
            for n in (2, 5):
                assert doc[n - 1].get_text() == original_text[n]
                assert _features(doc[n - 1]) == original_features[n]
            assert 'hidden wrong mixed word' in doc[4].get_text()
            # 没有可写入文字块的扫描页不得静默清空旧隐藏文字。
            page7 = doc[6]
            assert page7.get_text() == original_text[7]
            assert 'Table figure old hidden words here.' in page7.get_text()
            assert raster_hash(page7, annots=False) == original_hashes[7]
            # 明确排除整块后隐藏层清空，旧字消失。
            page8 = doc[7]
            assert page8.get_text() == ''
            assert not page8.get_texttrace()
            assert raster_hash(page8, annots=False) == original_hashes[8]
            # 英文新词可搜索，旧词消失；链接/注释/外观保留。
            page1 = doc[0]
            text1 = page1.get_text()
            assert 'valley' in text1 and 'mountain' in text1 and 'word' in text1
            assert 'valey' not in text1 and 'wrod' not in text1 and 'moutain' not in text1
            assert page1.search_for('valley') and page1.search_for('mountain')
            assert not page1.search_for('valey') and not page1.search_for('wrod')
            assert all(run['type'] == 3 for run in page1.get_texttrace())
            assert _features(page1) == original_features[1]
            assert raster_hash(page1, annots=False) == original_hashes[1]
            assert raster_hash(page1, annots=True) == original_annots_hashes[1]
            # 中文新词可搜索，旧词消失。
            page4 = doc[3]
            assert '校订新词' in page4.get_text() and '搜索验证' not in page4.get_text()
            assert page4.search_for('校订新词') and not page4.search_for('搜索验证')
            assert _features(page4) == original_features[4]
            assert raster_hash(page4, annots=False) == original_hashes[4]
            assert raster_hash(page4, annots=True) == original_annots_hashes[4]
            # 删除块：被排除的块消失，其余保留。
            page6 = doc[5]
            assert 'Delete this block' not in page6.get_text()
            assert 'Keep this block line two.' in page6.get_text()
            assert 'Keep this block line three.' in page6.get_text()
            assert all(run['type'] == 3 for run in page6.get_texttrace())
            assert raster_hash(page6, annots=False) == original_hashes[6]
            # 旋转页：旋转保留，新词可搜索，位置仍在原文字块框内。
            page3 = doc[2]
            assert page3.rotation == 90
            text3 = page3.get_text()
            assert 'visible' in text3 and 'visble' not in text3
            hits = page3.search_for('visible')
            assert hits
            snapshot = json.loads((out / 'semantic' / '3.json').read_bytes())
            block_box = fitz.Rect(next(block['box'] for block in snapshot['blocks']
                                       if 'visble' in block['text']))
            block_box = fitz.Rect(block_box.x0 * page3.rect.width / 1000,
                                  block_box.y0 * page3.rect.height / 1000,
                                  block_box.x1 * page3.rect.width / 1000,
                                  block_box.y1 * page3.rect.height / 1000)
            assert any((hit * page3.rotation_matrix) in block_box for hit in hits)
            assert all(run['type'] == 3 for run in page3.get_texttrace())
            assert _features(page3) == original_features[3]
            assert raster_hash(page3, annots=False) == original_hashes[3]


def test_strip_hidden_text_cleans_only_pure_scans_and_supports_overlay(tmp_path):
    source = tmp_path / 'source.pdf'
    doc = fitz.open()
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    p.insert_text((40, 75), 'Old hidden wrong words one.', fontsize=15, render_mode=3)
    p.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(45, 68, 210, 90),
                   'uri': 'https://example.com/one'})
    annot = p.add_rect_annot(fitz.Rect(250, 120, 330, 160))
    annot.set_info(content='annot1')
    annot.update()
    p = doc.new_page(width=400, height=600)
    p.insert_text((40, 80), 'Native visible text only here.', fontsize=15)
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    p.insert_text((40, 80), 'Visible native text on mixed page.', fontsize=15)
    p.insert_text((40, 130), 'Old hidden on mixed page.', fontsize=15, render_mode=3)
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    p.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(250, 300, 350, 330),
                   'uri': 'https://example.com/four'})
    p.set_rotation(90)
    _place_hidden(p, [(40, 80, 'Old rotated wrong words.', 15)], fitz.Font('china-s'))
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    doc.set_toc([[1, f'Page {n}', n] for n in range(1, 6)])
    doc.save(source)
    doc.close()
    source_bytes = source.read_bytes()

    doc = fitz.open(source)
    before_hashes = [raster_hash(doc[i], annots=True) for i in range(5)]
    before_texts = {n: doc[n - 1].get_text() for n in (2, 3)}
    before_features = {n: _features(doc[n - 1]) for n in (1, 2, 3, 4)}
    result = strip_hidden_text(doc, [1, 2, 3, 4, 5])
    assert result['stripped'] == [1, 4]
    assert result['unchanged'] == [5]
    assert [item['page'] for item in result['skipped']] == [2, 3]
    assert '原生文字页' in result['skipped'][0]['reason']
    assert '混排' in result['skipped'][1]['reason']
    # 幂等：已经清理过的页面不再报告为 stripped。
    again = strip_hidden_text(doc)
    assert again['stripped'] == [] and again['unchanged'] == [1, 4, 5]
    assert [item['page'] for item in again['skipped']] == [2, 3]
    for n in (1, 4, 5):
        assert doc[n - 1].get_text() == ''
    for n in (2, 3):
        assert doc[n - 1].get_text() == before_texts[n]
    assert doc[3].rotation == 90
    for n in (1, 2, 3, 4):
        assert _features(doc[n - 1]) == before_features[n]
    for i in range(5):
        assert raster_hash(doc[i], annots=True) == before_hashes[i]

    # 模拟流水线：strip 后直接重新取 doc[n-1] 叠入新隐藏文字。
    page1 = doc[0]
    _place_hidden(page1, [(40, 75, 'New recognized words 新词', 15)], fitz.Font('china-s'))
    page4 = doc[3]
    _place_hidden(page4, [(40, 80, 'New rotated words 新词', 15)], fitz.Font('china-s'))
    assert 'New recognized words 新词' in doc[0].get_text()
    assert 'Old hidden wrong words' not in doc[0].get_text()
    assert 'New rotated words 新词' in doc[3].get_text()
    output = tmp_path / 'out.pdf'
    doc.save(output, garbage=3, deflate=True)
    doc.close()
    assert source.read_bytes() == source_bytes
    with fitz.open(output) as check:
        assert check[0].get_text().strip() == 'New recognized words 新词'
        assert check[0].search_for('新词') and not check[0].search_for('Old hidden')
        assert _features(check[0]) == before_features[1]
        assert check[3].rotation == 90
        assert 'New rotated words 新词' in check[3].get_text()
        assert not check[3].search_for('Old rotated')
        assert _features(check[3]) == before_features[4]
        assert check[1].get_text() == before_texts[2]
        assert check[2].get_text() == before_texts[3]
    with pytest.raises(ValueError):
        strip_hidden_text(fitz.open(source), [0])
    with pytest.raises(ValueError):
        strip_hidden_text(fitz.open(source), [6])


def test_rebuild_resolves_inline_markers_and_keeps_unwritable_pages(tmp_path):
    path = tmp_path / 'scan.pdf'
    doc = fitz.open()
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    p.insert_text((40, 75), 'old hidden words to replace', fontsize=15, render_mode=3)
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    p.insert_text((40, 75), 'preserved old hidden layer', fontsize=15, render_mode=3)
    p = doc.new_page(width=400, height=600)
    p.insert_text((40, 80), 'Native visible text stays untouched.', fontsize=15)
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    p.insert_text((40, 80), 'Visible native text on mixed page.', fontsize=15)
    p.insert_text((40, 130), 'Hidden text on mixed page.', fontsize=15, render_mode=3)
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    p.insert_text((40, 75), 'old hidden text to delete', fontsize=15, render_mode=3)
    p = doc.new_page(width=400, height=600)
    p.insert_image(p.rect, stream=_image_png(plain=True))
    p.insert_text((40, 75), 'old hidden annotated page', fontsize=15, render_mode=3)
    free = p.add_freetext_annot(fitz.Rect(250, 300, 360, 340), 'free note page six')
    free.update()
    doc.save(path)
    doc.close()
    doc = fitz.open(path)

    inline = {'⟦上标1·2⟧': {'tag': 'sup', 'value': '2'},
              '⟦下标2·x⟧': {'tag': 'sub', 'value': 'x'},
              '⟦公式1⟧': {'tag': 'math', 'box': [0, 0, 1, 1], 'em': 1}}
    items = [
        {'kind': 'paragraph', 'box': [100, 100, 700, 220],
         'text': 'H⟦上标1·2⟧O 水⟦下标2·x⟧ and ⟦公式1⟧ end', 'excluded': False},
        {'kind': 'paragraph', 'box': [100, 250, 700, 320],
         'text': 'Emoji 😀 dropped and kept', 'excluded': False},
        {'kind': 'paragraph', 'box': [100, 350, 700, 420],
         'text': 'deleted marker block', 'excluded': True},
        {'kind': 'code', 'box': [100, 450, 700, 520],
         'text': 'code line one\ncode line two', 'excluded': False},
        {'kind': 'figure', 'box': [100, 540, 700, 580],
         'text': 'figure alt ignored', 'excluded': False},
    ]
    page = doc[0]
    before = raster_hash(page, annots=True)
    info = rebuild_hidden_text(doc, page, items, inline, page_no=1)
    assert info['status'] == 'rebuilt'
    assert info['unsupported'] == 1
    assert 'old hidden words' in info['old_text']
    page = doc[0]
    text = page.get_text()
    assert 'H2O' in text and '水x' in text and 'and' in text and 'end' in text
    assert '⟦' not in text and '⟧' not in text and '\ue000' not in text
    assert 'deleted marker block' not in text and 'figure alt ignored' not in text
    assert 'old hidden words' not in text and '😀' not in text
    assert 'Emoji dropped and kept' in text
    assert 'code line one' in text and 'code line two' in text
    assert info['expected'] == ''.join(text.split())
    assert all(run['type'] == 3 for run in page.get_texttrace())
    verify_hidden_text(doc, page, info['expected'], page_no=1)
    assert raster_hash(page, annots=True) == before

    # 只有图像/表格区域、没有可写入文字块的扫描页：保留旧隐藏层并报告原因。
    figure_only = [{'kind': 'table', 'box': [0, 0, 1000, 1000], 'text': '',
                    'excluded': False}]
    kept = rebuild_hidden_text(doc, doc[1], figure_only, {}, page_no=2)
    assert kept['status'] == 'skipped'
    assert '没有可写入的文字块' in kept['reason'] and '保留原隐藏文字层' in kept['reason']
    assert doc[1].get_text().strip() == 'preserved old hidden layer'
    # 原生页与混排页保持原样。
    native = rebuild_hidden_text(doc, doc[2], items, {}, page_no=3)
    assert native['status'] == 'skipped' and '原生文字页' in native['reason']
    assert doc[2].get_text().strip() == 'Native visible text stays untouched.'
    mixed = rebuild_hidden_text(doc, doc[3], items, {}, page_no=4)
    assert mixed['status'] == 'skipped' and '混排' in mixed['reason']
    assert 'Hidden text on mixed page.' in doc[3].get_text()
    # 明确人工排除整页文字块：允许清空旧隐藏层。
    deleted = rebuild_hidden_text(doc, doc[4], [
        {'kind': 'paragraph', 'box': [100, 100, 700, 220],
         'text': 'old hidden text to delete', 'excluded': True}], {}, page_no=5)
    assert deleted['status'] == 'rebuilt' and deleted['expected'] == ''
    assert doc[4].get_text() == '' and not doc[4].get_texttrace()
    # 批注外观里的文字不算页面可见正文；重建只替换旧隐藏层并保留批注。
    annotated = rebuild_hidden_text(doc, doc[5], [
        {'kind': 'paragraph', 'box': [100, 100, 700, 220],
         'text': 'new annotated text', 'excluded': False}], {}, page_no=6)
    assert annotated['status'] == 'rebuilt'
    page6 = doc[5]
    verify_hidden_text(doc, page6, annotated['expected'], page_no=6)
    page6 = doc[5]
    normalized = ''.join(page6.get_text().split())
    assert 'newannotatedtext' in normalized
    assert 'oldhiddenannotatedpage' not in normalized
    assert 'freenotepagesix' in normalized
    assert any(annot.type[0] == 2 and 'free note page six' in annot.info.get('content', '')
               for annot in page6.annots())


def test_failed_verification_does_not_publish(tmp_path, sample, monkeypatch):
    state, out, _ = _job(tmp_path, sample)
    _edit(state, 1, lambda blocks: blocks[0].update(
        text=blocks[0]['text'].replace('valey', 'valley')))
    target = tmp_path / 'export'
    target.mkdir()

    def broken(*args, **kwargs):
        raise HiddenTextError('模拟回读校验失败')

    monkeypatch.setattr('ebkit.conversion.proof.verify_hidden_text', broken)
    with pytest.raises(HiddenTextError):
        export_review(out, target, {**state.load(), 'pdf_mode': 'edited'}, lambda *_: None)
    assert not (target / 'book.pdf').exists()
    assert not (target / 'book.epub').exists()
    assert not (target / 'report.json').exists()
    assert not (target / '.book.verify.pdf').exists()
    with pytest.raises(ValueError):
        export_review(out, target, {**state.load(), 'pdf_mode': 'unknown'}, lambda *_: None)
