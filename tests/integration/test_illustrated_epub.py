"""实际图文、重排、数学和导航。测试材料从原始图形生成，不读开发者书库。"""
import zipfile
from xml.etree import ElementTree as ET

import fitz
import pytest

pytest.importorskip('rapidocr_onnxruntime')
pytest.importorskip('httpx')
from ebkit.conversion.epub import write_epub
from ebkit.conversion.layout import native_line, page_layout
from ebkit.conversion.pipeline import _verify_epub, convert
from tests.fixtures.illustrated import illustrated_book


def _content(out):
    with zipfile.ZipFile(out / 'book.epub') as z:
        docs = [ET.fromstring(z.read(n)) for n in sorted(z.namelist()) if n.startswith('OEBPS/text/')]
        assert all(not d.findall('.//{*}br') for d in docs)
        return docs


def _run(src, out):
    out.mkdir()
    return convert(src, out, src.name, {}, lambda *_: None)


def test_native_images_tables_math_and_wrapping(tmp_path):
    pdf, _ = illustrated_book(tmp_path)
    out = tmp_path / 'native'
    report = _run(pdf, out)
    assert report['ocr_pages'] == 0
    assert report['epub_layout']['figure'] == 1
    assert report['epub_layout']['formula'] == 1
    assert report['epub_layout']['text_tables'] == 1
    first, second = _content(out)
    assert first.find('.//{*}figure[@class="figure"]/{*}img') is not None
    text = ''.join(first.itertext())
    assert '沿着桥面把河道切开' in text
    assert 'how the depth changes' in text
    assert len(second.findall('.//{*}table//{*}tr')) == 4
    assert ''.join(second.itertext()).count('测量次数') == 1
    assert second.find('.//{*}figure[@class="formula"]/{*}img').get('src').endswith('.png')
    assert second.findtext('.//{*}sup') == '2'
    assert '15 s' not in ''.join(second.itertext())
    with fitz.open(out / 'book.epub') as doc:
        assert len(doc.get_toc()) == 2
        assert any(b[6] == 1 for b in doc[0].get_text('blocks', flags=fitz.TEXT_PRESERVE_IMAGES))


def test_scans_with_and_without_existing_text(tmp_path):
    _, scans = illustrated_book(tmp_path)
    src = scans
    for index in range(2):
        out = tmp_path / f'pass-{index}'
        report = _run(src, out)
        assert report['ocr_pages'] == (2 if index == 0 else 0)
        first, second = _content(out)
        assert first.find('.//{*}figure[@class="figure"]/{*}img') is not None
        assert second.find('.//{*}figure[@class="table"]/{*}img') is not None
        assert second.find('.//{*}figure[@class="formula"]/{*}img') is not None
        assert second.findtext('.//{*}sup') == '2'
        assert report['bookmarks'] == 2
        formula, = [r['box'] for r in report['epub_regions'] if r['kind'] == 'formula']
        # 必须覆盖左侧 v、分子和分母，不能只保留等号右侧。
        assert formula[0] < 480 and formula[1] < 1410 and formula[2] > 1110 and formula[3] > 1515
        assert all(r['box'][3] - r['box'][1] < 1200 for r in report['epub_regions'])
        assert '河道' in ''.join(first.itertext())
        src = out / 'book.pdf'


def test_cross_page_continuation_keeps_nav_anchors(tmp_path):
    path = tmp_path / 'book.epub'
    pages = [{'text': text, 'blocks': [{'kind': 'paragraph', 'text': text}]} for text in
             ('This paragraph continues across', 'the old page boundary.', '新的段落。')]
    toc = [[1, 'Chapter A', 1], [2, 'Section B', 2], [1, 'Chapter C', 3]]
    write_epub(path, title='Example', author='', pages=pages, toc=toc)
    _verify_epub(path, 3, toc)
    first, _ = _content(tmp_path)
    assert len(first.findall('.//{*}p')) == 1
    assert 'across the old page' in ''.join(first.itertext())
    with zipfile.ZipFile(path) as z:
        assert 'page-0001.xhtml#page-0002' in z.read('OEBPS/nav.xhtml').decode()
        assert 'page-0001.xhtml#page-0002' in z.read('OEBPS/toc.ncx').decode()


def test_subscript_and_superscript_roundtrip(tmp_path):
    source = tmp_path / 'scripts.pdf'
    with fitz.open() as doc:
        p = doc.new_page()
        x = 40
        for t, size, delta in [('Water is H', 16, 0), ('2', 10, 4), ('O. Area uses m', 16, 0),
                               ('2', 10, -6), (' in this example.', 16, 0)]:
            p.insert_text((x, 90 + delta), t, fontsize=size)
            x += fitz.get_text_length(t, fontsize=size)
        doc.save(source)
    out = tmp_path / 'inline'
    _run(source, out)
    page, = _content(out)
    assert page.findtext('.//{*}sub') == page.findtext('.//{*}sup') == '2'


def test_complex_inline_math_keeps_surrounding_prose(tmp_path):
    # 模拟 PDF 为数学表达式使用多段 TeX 字体，同时保持正文可重排。
    with fitz.open() as doc:
        p = doc.new_page()
        x = 60
        spans = []
        for token, font in [('Observe ', 'Times'), ('x', 'CMMI10'), ('=', 'CMR10'),
                            ('y', 'CMMI10'), (' in this sentence.', 'Times')]:
            p.insert_text((x, 100), token, fontsize=13)
            end = x + fitz.get_text_length(token, fontsize=13)
            spans.append(dict(text=token, size=13, origin=(x, 100), font=font, bbox=(x, 86, end, 105)))
            x = end
        scripts = {}
        line = native_line(spans, scripts)
        blocks, _ = page_layout(p, [(line, 13, fitz.Rect(60, 86, x, 105))], [], scripts,
                                tmp_path, 1, False, None)
        target = tmp_path / 'inline.epub'
        write_epub(target, title='Inline', author='', pages=[{'blocks': blocks, 'text': line}],
                   toc=[[1, 'Test', 1]])
        _verify_epub(target, 1, [[1, 'Test', 1]])
    with zipfile.ZipFile(target) as z:
        para = ET.fromstring(z.read('OEBPS/text/page-0001.xhtml')).find('.//{*}p')
        image = para.find('{*}img')
        assert image.get('class') == 'math-inline'
        assert para.text.strip() == 'Observe' and image.tail.strip() == 'in this sentence.'
        assert '\ue000' not in ''.join(para.itertext())


def test_long_book_preserves_physical_markers_without_hard_page_breaks(tmp_path):
    source = tmp_path / 'long.pdf'
    with fitz.open() as doc:
        for i in range(85):
            pg = doc.new_page()
            pg.insert_text((54, 36), f'Field Notes / {i+1}', fontsize=10)
            pg.insert_text((54, 100), f'This paragraph describes observation {i+1} across the original', fontsize=14)
            pg.insert_text((54, 120), 'printed line boundary. It should reflow on small screens.', fontsize=14)
        doc.save(source)
    out = tmp_path / 'flow'
    report = _run(source, out)
    docs = _content(out)
    assert len(docs) < 85 and report['bookmarks'] == 85
    assert report['epub_layout']['margins'] == 85
    assert sum(''.join(d.itertext()).count('original printed') for d in docs) == 85
    assert sum(len(d.findall('.//{*}span[@role="doc-pagebreak"]')) for d in docs) == 85


def test_baseline_digits_are_not_exponents():
    from ebkit.conversion.layout import _scan_exponents
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=200)
        page.insert_text((45, 95), 'A model named R2.', fontsize=20)
        pix = page.get_pixmap(matrix=fitz.Matrix(3, 3))
        lines = [('A model named R2.', 20, fitz.Rect(page.get_text('blocks')[0][:4]))]
        scripts = {}
        assert _scan_exponents(pix, page.rect, lines, scripts) == lines
        assert not scripts


def test_full_bleed_picture_with_short_title(tmp_path):
    import numpy as np

    src = tmp_path / 'cover.pdf'
    with fitz.open() as d:
        values = np.random.default_rng(4321).integers(50, 220, size=(520, 360, 3), dtype=np.uint8)
        photo = fitz.Pixmap(fitz.csRGB, 360, 520, values.tobytes(), False)
        page = d.new_page(width=360, height=520)
        page.insert_image(page.rect, stream=photo.tobytes('jpeg'))
        page.insert_text((20, 60), 'Field notes on the water', fontsize=24)
        d.save(src)
    dest = tmp_path / 'cover'
    report = _run(src, dest)
    assert report['epub_layout']['figure'] == 1
    doc, = _content(dest)
    assert 'Field notes' in doc.find('.//{*}img').get('alt')
