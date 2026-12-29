"""跨格式检查，使用当场生成的书页，不依赖个人书库或网络。"""
import hashlib
import zipfile
from xml.etree import ElementTree as ET

import fitz
import pytest

pytest.importorskip('rapidocr_onnxruntime')
pytest.importorskip('httpx')
from ebkit.conversion import models
from ebkit.conversion.pipeline import _join_titles, convert


def _image(title):
    with fitz.open() as doc:
        page = doc.new_page(width=460, height=360)
        page.insert_text((35, 70), title, fontsize=24)
        page.insert_text((35, 135), 'The river flows through the valley.', fontsize=16)
        page.insert_text((35, 195), '春天的故事', fontsize=23, fontname='china-s')
        return page.get_pixmap(matrix=fitz.Matrix(2, 2)).tobytes()


def test_split_ocr_heading_only_joins_nearby_same_line():
    number = ('第十二章', 18, fitz.Rect(10, 10, 95, 34))
    title = ('观察与发现', 18, fitz.Rect(122, 11, 228, 35))
    assert _join_titles([number, title])[0][0] == '第十二章 观察与发现'
    assert len(_join_titles([number, ('下一栏', 18, fitz.Rect(300, 11, 440, 35))])) == 2
    assert len(_join_titles([number, ('下一行', 18, fitz.Rect(122, 50, 228, 74))])) == 2


def test_zip_ocr_and_epub_roundtrip(tmp_path):
    original = tmp_path / '笔记.zip'
    with zipfile.ZipFile(original, 'w') as z:
        z.writestr('pages/10.png', _image('Chapter 2 Rain'))
        z.writestr('pages/2.png', _image('Chapter 1 Sun'))
    before = hashlib.sha256(original.read_bytes()).digest()
    stages = []
    report = convert(original, tmp_path, original.name, {}, lambda pct, stage: stages.append(pct))
    assert stages == sorted(stages)
    assert hashlib.sha256(original.read_bytes()).digest() == before
    assert report['text_pages'] == report['ocr_pages'] == 2
    assert report['vision_calls'] == report['decision_calls'] == 0
    with fitz.open(tmp_path / 'book.pdf') as doc:
        assert '春天' in doc[0].get_text() and 'Sun' in doc[0].get_text()
        assert 'Rain' in doc[1].get_text()
        assert [entry[2] for entry in doc.get_toc()] == [1, 2]
        assert all(item['type'] == 3 for item in doc[0].get_texttrace())
    with zipfile.ZipFile(tmp_path / 'book.epub') as z:
        assert z.testzip() is None
        nav = ET.fromstring(z.read('OEBPS/nav.xhtml'))
        hrefs = [a.get('href') for a in nav.findall('.//{*}a')]
        assert len(hrefs) == 2
        for word, href in zip(('Sun', 'Rain'), hrefs):
            assert word in z.read('OEBPS/' + href.split('#')[0]).decode()


def test_mixed_rotated_scan_and_existing_outline(tmp_path, monkeypatch):
    source = tmp_path / 'mixed.pdf'
    with fitz.open() as d:
        d.new_page().insert_text((40, 50), 'Native text must not be duplicated.')
        scan = d.new_page(width=360, height=460)
        scan.insert_image(scan.rect, stream=_image('Chapter 2 River'), rotate=90)
        scan.set_rotation(90)
        d.set_toc([[1, 'Start', 1], [1, 'River', 2]])
        d.save(source)
    def failed(*args):
        raise models.ModelError('模拟识图失败')
    monkeypatch.setattr(models, 'recognize', failed)
    cfg = {'model': 'test'}
    report = convert(source, tmp_path, source.name, {'vision': cfg, 'decision': cfg}, lambda *_: None)
    assert report['ocr_page_numbers'] == [2] and report['vision_calls'] == 1
    assert report['vision_attempted_pages'] == [2] and not report['vision_page_numbers']
    assert report['decision_calls'] == 0
    assert any('本地 OCR' in warning for warning in report['warnings'])
    with fitz.open(tmp_path / 'book.pdf') as doc:
        assert doc[0].get_text().count('Native text') == 1
        assert 'River' in doc[1].get_text()
        assert doc.get_toc() == [[1, 'Start', 1], [1, 'River', 2]]


def test_two_model_routes_with_generated_data(tmp_path, monkeypatch):
    data = tmp_path / 'two.zip'
    with zipfile.ZipFile(data, 'w') as arc:
        for i in (1, 2):
            arc.writestr(f'{i}.png', _image(f'Chapter {i} River'))
    calls = []

    def fake(cfg, task, image=None):
        calls.append(cfg['model'])
        if image:
            assert image.startswith(b'\xff\xd8')
            return {'lines': [{'text': f'Chapter {len(calls)}', 'box': [70, 101, 450, 200]},
                              {'text': 'River', 'box': [480, 100, 700, 200]}]}
        return {'items': [{'page': i, 'level': 1, 'title': f'Chapter {i} River'} for i in [1, 2]]}

    monkeypatch.setattr(models, 'chat', fake)
    report = convert(data, tmp_path, data.name, {role: {'model': role} for role in ['vision', 'decision']}, lambda *_: None)
    assert calls == ['vision', 'vision', 'decision']
    assert report['bookmarks'] == report['text_pages'] == 2
    assert report['outline'] == [[1, 'Chapter 1 River', 1], [1, 'Chapter 2 River', 2]]
    assert report['vision_page_numbers'] == [1, 2]
