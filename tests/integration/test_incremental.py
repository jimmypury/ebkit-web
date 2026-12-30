"""Replaying a checkpoint never bills for completed pages. All calls below are local doubles."""
from __future__ import annotations

import json
from pathlib import Path
from zipfile import ZipFile

import fitz
import pytest

pytest.importorskip('rapidocr_onnxruntime')

from ebkit.conversion import models
from ebkit.conversion.checkpoints import Checkpoints, copy_checkpoints
from ebkit.conversion.formula import FormulaBook
from ebkit.conversion.pipeline import convert
from tests.integration.test_web_conversion import _image


def _make_source(path, count=3):
    with ZipFile(path, 'w') as archive:
        for i in range(count):
            archive.writestr(f'{i}.png', _image(f'Story {i}'))


@pytest.fixture
def book(tmp_path, monkeypatch):
    source = tmp_path / 'sample.zip'
    _make_source(source)
    monkeypatch.setenv('EBKIT_FORMULA_DIR', str(tmp_path / 'nomodel'))
    calls = []

    def chat(spec, task, image=None):
        calls.append(('ocr' if image else 'decision', spec['model']))
        if image:
            return {'lines': [{'text': 'Chapter 1 River', 'box': [70, 101, 630, 200]},
                              {'text': 'The best time to read.', 'box': [70, 301, 620, 366]}]}
        return {'items': []}

    monkeypatch.setattr(models, 'chat', chat)
    config = {'vision': {'model': 'mock', 'api_url': 'https://example.invalid/v1', 'api_key': 'never-save-key'}}

    def run(cache, progress=lambda *_: None, **kwargs):
        out = tmp_path / f'out-{len(list(tmp_path.glob("out-*")))}'
        out.mkdir()
        result = convert(source, out, source.name, config, progress, layout_engine='rules',
                         checkpoint_dir=cache, **kwargs)
        with fitz.open(out / 'book.pdf') as pdf:
            assert all(p.get_text().count('River') == 1 for p in pdf)
        with ZipFile(out / 'book.epub') as epub:
            assert sum(epub.read(n).count(b'River') for n in epub.namelist() if '/text/' in n) == result['pages']
        return result

    return run, calls, config, source


def test_resume_after_partial_pass_and_corrupt_page(tmp_path, book):
    run, calls, config, source = book
    cache = tmp_path / 'checkpoints'

    def interrupt(percent, label):
        if '提取文字 3 /' in label:
            raise InterruptedError

    with pytest.raises(InterruptedError):
        run(cache, interrupt)
    assert len(calls) == 2
    result = run(cache)
    assert len(calls) == 3 and result['vision_attempted_pages'] == [3]
    assert result['checkpoints']['reused']['ocr'] == 2
    assert all(b'never-save-key' not in path.read_bytes() and b'example.invalid' not in path.read_bytes()
               for path in cache.glob('*.json'))
    (cache / 'ocr-2.json').write_text('{')
    rerun = run(cache)
    assert len(calls) == 4 and rerun['vision_attempted_pages'] == [2]
    assert rerun['checkpoints']['invalid'] == 1
    assert rerun['outline'] == result['outline']
    record = json.loads((cache / 'ocr-1.json').read_text())
    record['data']['rows'][0]['text'] = 'tampered'
    (cache / 'ocr-1.json').write_text(json.dumps(record))
    assert run(cache)['vision_attempted_pages'] == [1]
    config['vision']['api_key'] = 'rotated'
    assert run(cache)['vision_calls'] == 0
    config['vision']['model'] = 'new'
    assert run(cache)['vision_calls'] == 3
    _make_source(source, 2)
    assert run(cache)['vision_calls'] == 2


def test_incremental_clone_independence_and_retry(tmp_path, book):
    run, calls, config, _ = book
    old, new = tmp_path / 'original', tmp_path / 'incremental'
    run(old)
    before = {p.name: p.read_bytes() for p in old.glob('*.json')}
    copy_checkpoints(old, new, {1, 3})
    report = run(new, refresh_pages=[1, 3])
    assert report['vision_attempted_pages'] == [1, 3]
    assert report['checkpoints']['reused']['native'] == 1
    assert run(new, refresh_pages=[1, 3])['vision_calls'] == 0
    assert len(calls) == 5
    config['vision']['model'] = 'replacement'
    assert run(new)['vision_calls'] == 3
    assert before == {p.name: p.read_bytes() for p in old.glob('*.json')}


def test_formula_checkpoint_reuses_verified_crop(tmp_path, monkeypatch):
    sample = tmp_path / 'source.png'
    sample.write_bytes(_image('Formula'))
    calls = []

    def evaluate(*args, **kwargs):
        calls.append(True)
        return {'status': 'review', 'latex': 'x', 'mathml': None}, b'rendered'

    monkeypatch.setattr(FormulaBook, 'evaluate', evaluate)
    for _ in range(2):
        engine = FormulaBook(Checkpoints(tmp_path / 'checkpoints', sample, {}, 'rapidocr'))
        engine.available = True
        blocks = [{'kind': 'formula', 'image': sample}]
        engine.process(blocks, 1)
        assert blocks[0]['formula']['latex'] == 'x'
        assert engine.entries[0][-1].read_bytes() == b'rendered'
    assert len(calls) == 1


def test_reuse_layout_and_decision_by_parameters(tmp_path):
    cache = Checkpoints(tmp_path / 'cache', Path(__file__), {}, 'rapidocr')
    cache.put('layout', [], 1, ['first-engine', 90])
    assert cache.get('layout', 1, ['first-engine', 90]) == []
    assert cache.get('layout', 1, ['other-engine', 90]) is None
    assert cache.get('layout', 1, ['first-engine', 0]) is None
    candidates = [{'page': 1, 'title': 'Alpha'}]
    cache.put('decision', candidates, params=candidates)
    assert cache.get('decision', params=candidates) == candidates
    assert cache.get('decision', params=[{'page': 2, 'title': 'Alpha'}]) is None


def test_forced_scan_replaces_hidden_words_without_changing_rotation_or_artwork(tmp_path, monkeypatch):
    from ebkit.conversion.pdf_text import raster_hash
    from ebkit.conversion.pipeline import LocalReader

    source = tmp_path / 'scan.pdf'
    with fitz.open() as pdf:
        page = pdf.new_page(width=360, height=460)
        page.insert_image(page.rect, stream=_image('Accurate text'), rotate=90)
        page.insert_text((50, 130), 'Inaccurate text layer', render_mode=3)
        page.insert_link({'kind':fitz.LINK_URI, 'from':fitz.Rect(30, 80, 200, 140), 'uri':'https://example.org/'})
        page.set_rotation(90)
        pdf.save(source)
    with fitz.open(source) as pdf:
        before = raster_hash(pdf[0])
    attempts = []

    def read(self, image, width, height):
        if image.startswith(b'\x89PNG'):  # Additional local line checks find no further words.
            return []
        attempts.append(1)
        return [{'text':'Accurate text layer', 'box':[70, 130, 790, 190], 'confidence':.99}]

    monkeypatch.setattr(LocalReader, '__call__', read)
    for i in (1, 2):
        out = tmp_path / str(i)
        out.mkdir()
        report = convert(source, out, source.name, {}, lambda *_:None, layout_engine='rules',
                         checkpoint_dir=tmp_path/'cache', refresh_pages=[1])
        with fitz.open(out/'book.pdf') as book:
            assert book[0].rotation == 90
            assert raster_hash(book[0]) == before
            assert book[0].get_links()[0]['uri'] == 'https://example.org/'
            text = book[0].get_text()
            assert 'Inaccurate' not in text and text.count('Accurate text layer') == 1
        assert report['coverage_pages'][0]['replaced_hidden']
        assert report['checkpoints']['reused']['ocr'] == i-1
    assert len(attempts) == 1


def test_rebuilding_body_keeps_searchable_table_labels(tmp_path):
    from ebkit.conversion.pdf_text import raster_hash, rebuild_hidden_text

    with fitz.open() as pdf:
        page = pdf.new_page(width=460, height=360)
        page.insert_image(page.rect, stream=_image('New heading'))
        page.insert_text((35, 70), 'Wrong heading', render_mode=3)
        page.insert_text((35, 165), 'Table value 782', render_mode=3)
        before = raster_hash(page)
        items = [dict(kind='heading', text='New heading', box=[45,100,700,220]),
                 dict(kind='table', text='Ignore alt text', box=[45,300,700,590])]
        result = rebuild_hidden_text(pdf, page, items, {})
        assert result['status'] == 'rebuilt'
        pdf.save(tmp_path/'result.pdf')
    with fitz.open(tmp_path/'result.pdf') as pdf:
        text = pdf[0].get_text()
        assert 'Wrong' not in text and 'Ignore' not in text
        assert 'New heading' in text and text.count('Table value 782') == 1
        assert raster_hash(pdf[0]) == before
