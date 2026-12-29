"""Verify lossless source handling and reversible running matter in native and raster books."""
import json
import zipfile
from xml.etree import ElementTree as ET

import fitz
import pytest

pytest.importorskip('rapidocr_onnxruntime')
pytest.importorskip('fastapi')

from ebkit.conversion.pipeline import convert
from ebkit.conversion.proof import export_review
from ebkit.web.proof_store import ProofStore


def make_book(folder, scanned=False):
    src = folder / ('pages.zip' if scanned else 'pages.pdf')
    with fitz.open() as doc:
        for n in range(1, 7):
            p = doc.new_page(width=500, height=700)
            p.insert_text((42 if n % 2 else 345, 36), 'Channel Atlas' if n % 2 else 'Chapter 8 Wind', fontsize=11)
            if n in (1, 4):
                p.insert_text((42, 110), 'Chapter 1 Rivers' if n == 1 else 'Chapter 2 Lakes', fontsize=24)
            p.insert_text((42, 205), f'The river flows across the valley near station {n}.', fontsize=15)
            p.insert_text((42, 568), 'Water level and depth are recorded here.', fontsize=14)
            p.insert_text((42, 630), '[1] Check the measuring scale.', fontsize=10)
            p.insert_text((42, 675), 'Survey edition', fontsize=11)
            p.insert_text((372, 675), f'Page {n} of 6', fontsize=11)
        if scanned:
            with zipfile.ZipFile(src, 'w') as z:
                for i, pg in enumerate(doc):
                    z.writestr(f'{i}.png', pg.get_pixmap(matrix=fitz.Matrix(2, 2)).tobytes())
        else:
            doc.save(src)
    return src


def body(epub):
    with zipfile.ZipFile(epub) as z:
        return '\n'.join(''.join(ET.fromstring(z.read(name)).find('.//{*}body').itertext())
                         for name in z.namelist() if name.startswith('OEBPS/text/'))


def test_running_matter_outside_body_and_outline_and_reversible(tmp_path):
    source = make_book(tmp_path)
    before = source.read_bytes()
    out = tmp_path / 'output'
    out.mkdir()
    report = convert(source, out, source.name, {}, lambda *_: None, layout_engine='rules')
    (out / 'report.json').write_text(json.dumps(report))
    assert source.read_bytes() == before
    assert report['outline'] == [[1, 'Chapter 1 Rivers', 1], [1, 'Chapter 2 Lakes', 4]]
    assert [report['epub_layout'][k] for k in ('headers', 'footers', 'page_numbers', 'margins')] == [6,6,6,18]
    text = body(out / 'book.epub')
    assert all(s not in text for s in ['Survey edition', 'Channel Atlas', 'Wind', 'Page 2 of 6'])
    assert text.count('Check the measuring scale.') == 6
    with fitz.open(out / 'book.pdf') as doc:
        assert 'Channel Atlas' in doc[0].get_text() and 'Page 1 of 6' in doc[0].get_text()
    state = ProofStore(tmp_path, {'name': source.name, 'report': report})
    data = {**state.public(state.load()), **state.page(2)}
    margins = [b for b in data['blocks'] if 'margin' in b]
    assert len(margins)==3 and all(b['excluded'] for b in margins)
    for b in margins:
        b['excluded'] = False
        b['margin']['reason'] = 'tampered'
    state.save(data)
    assert all(b['margin']['reason']!='tampered' for b in state.page(2)['blocks'] if 'margin' in b)
    export = tmp_path / 'export'
    export.mkdir()
    export_review(out, export, state.load(), lambda *_: None)
    updated = body(export/'book.epub')
    assert updated.count('Survey edition') == updated.count('Chapter 8 Wind') == 1
    assert updated.count('Page 2 of 6') == 1 and 'Page 1 of 6' not in updated
    assert json.loads((export/'report.json').read_bytes())['margins'] == {'excluded': 15, 'restored': 3}
    state.save({'revision':1,'page':2}, reset=True)
    assert all(b['excluded'] for b in state.page(2)['blocks'] if 'margin' in b)


def test_scan_recognizes_recurring_footer_and_page_number(tmp_path):
    source = make_book(tmp_path, scanned=True)
    folder = tmp_path / 'out'
    folder.mkdir()
    report = convert(source, folder, source.name, {}, lambda *_:None, layout_engine='rules')
    assert report['ocr_pages']==6
    assert report['epub_layout']['footers'] >= 5 and report['epub_layout']['page_numbers'] >= 5
    assert report['epub_layout']['headers'] >= 5
    assert 'valley' in body(folder/'book.epub')


def test_recurring_logo_is_recoverable_but_body_illustration_stays(tmp_path):
    src = tmp_path / 'logos.pdf'
    with fitz.open() as doc, fitz.open() as art:
        tile = art.new_page(width=100, height=25)
        tile.draw_rect(tile.rect, color=None, fill=(.2, .3, .4))
        tile.insert_text((8, 15), 'EDITION', color=(1, 1, 1))
        png = tile.get_pixmap().tobytes()
        for i in range(3):
            page = doc.new_page(width=500, height=700)
            page.insert_image((50, 12, 150, 37), stream=png)
            page.insert_text((50, 152), f'Body only. Example {i}.')
            page.insert_image((50, 300, 450, 400), stream=png)
        doc.save(src)
    out = tmp_path / 'output'
    out.mkdir()
    report = convert(src, out, src.name, {}, lambda *_: None, layout_engine='rules')
    assert report['epub_layout']['headers'] == 3 and report['epub_layout']['figure'] == 3
    assert all(item['kind'] == 'figure' and item['hits'] == 3 for item in report['margin_items'])
    (out / 'report.json').write_text(json.dumps(report))
    state = ProofStore(tmp_path, {'name':src.name, 'report':report})
    page = state.page(2)
    logo = next(b for b in page['blocks'] if b['source']=='header')
    assert logo['kind']=='figure' and logo['excluded']
    logo['excluded']=False
    state.save({**state.public(state.load()), **page})
    export = tmp_path / 'restored'
    export.mkdir()
    export_review(out, export, state.load(), lambda *_:None)
    with zipfile.ZipFile(export/'book.epub') as z:
        assert sum(n.startswith('OEBPS/images/') for n in z.namelist()) == 4
