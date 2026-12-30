"""Recognition evidence survives layout and replay, without leaking into public summaries."""
import json

import fitz

from ebkit.conversion import pipeline
from ebkit.conversion.checkpoints import Checkpoints
from ebkit.conversion.document import native_rows, page_snapshot, rapid_row
from tests.integration.test_hybrid_ocr import scanned_zip


def rectangle(x, y, width=200, height=24):
    return [[x, y], [x + width, y], [x + width, y + height], [x, y + height]]


def test_character_score_is_independent_of_line_average():
    raw = [rectangle(0, 10), ' 未末 ', .96, [rectangle(10 * i, 10, 10) for i in range(4)],
           list(' 未末 '), [.99, .98, .51, .99]]
    row = rapid_row(raw, 200, 100)
    assert row['characters'][1] == {'index': 1, 'text': '末', 'box': [100, 100, 150, 340], 'confidence': .51}
    with fitz.open() as doc:
        page = doc.new_page(width=200, height=100)
        blocks = [dict(id='b', text='未末', box=[0, 50, 1000, 400])]
        snapshot = page_snapshot(page, blocks, {}, (), [row])
        assert snapshot['schema'] == 2
        assert snapshot['lines'][0]['block_id'] == 'b'
        assert snapshot['lines'][0]['flags'] == ['low_character']
        assert 'characters' not in rapid_row(raw[:3], 200, 100)
        assert 'characters' not in rapid_row([*raw[:5], [.9]], 200, 100)
        page.set_rotation(90)
        native = native_rows(page, [('x', 13, fitz.Rect(20, 10, 40, 30))])
        observed = page_snapshot(page, [], {}, (), native)['lines'][0]
        assert observed['box'] == [700, 100, 900, 200]
        assert observed['confidence'] is None and not observed['flags']


def test_weak_detection_stays_out_of_pdf_and_survives_replay(tmp_path, monkeypatch):
    source = tmp_path / 'sample.zip'
    scanned_zip(source)
    output = tmp_path / 'out'
    output.mkdir()
    calls = []

    def read(_self, image, **kwargs):
        calls.append(kwargs)
        return [[rectangle(100, 200, 500, 40), 'Recognized line', .76],
                [rectangle(100, 500), 'WeakDetection', .37]], []

    monkeypatch.setattr(pipeline.LocalReader, 'engine', read)
    for i in range(2):
        report = pipeline.convert(source, output, source.name, {}, lambda *_: None,
                                  layout_engine='rules', checkpoint_dir=tmp_path / 'cache')
        data = json.loads((output / 'semantic' / '1.json').read_bytes())
        assert [line['id'] for line in data['lines']] == ['p1-l1', 'p1-l2']
        first, weak = data['lines']
        assert first['block_id'] and first['flags'] == ['low_confidence']
        assert weak['block_id'] is None and 'weak_detection' in weak['flags']
        assert 'WeakDetection' not in json.dumps(report)
        with fitz.open(output / 'book.pdf') as pdf:
            assert 'WeakDetection' not in pdf[0].get_text()
        assert report['checkpoints']['reused']['ocr'] == i
    assert len(calls) == 1 and calls[0]['return_word_box']


def test_old_remote_checkpoint_does_not_require_another_paid_call(tmp_path, monkeypatch):
    source, output, folder = tmp_path / 'old.zip', tmp_path / 'out', tmp_path / 'cache'
    scanned_zip(source)
    output.mkdir()
    config = {'ocr': {'engine': 'remote'}, 'vision': {'api_url': 'https://example.invalid/v1', 'model': 'mock'}}
    cache = Checkpoints(folder, source, config, 'remote')
    event = dict(page=1, requested='remote', engine='remote', attempted=True, lines=1,
                 fallback=False, low_confidence=0, min_confidence=None, suspicious=0)
    cache.put('ocr', {'rows': [{'text': 'Chapter 1 Sun', 'box': [60, 125, 400, 190]}],
                      'event': event}, 1, [False, 0])

    def no_request(*args):
        raise AssertionError('A schema upgrade must not replay a completed remote request')

    monkeypatch.setattr(pipeline.models, 'recognize', no_request)
    report = pipeline.convert(source, output, source.name, config, lambda *_: None,
                              layout_engine='rules', checkpoint_dir=folder)
    snapshot = json.loads((output / 'semantic' / '1.json').read_bytes())
    assert report['vision_calls'] == 0 and report['checkpoints']['reused']['ocr'] == 1
    assert snapshot['schema'] == 2 and snapshot['lines'][0]['engine'] == 'remote'
    assert snapshot['lines'][0]['confidence'] is None
