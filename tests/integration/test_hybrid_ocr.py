"""Plan 02/09: transient local OCR occupancy, Reader lifecycle and local hybrid recognition.

Every test replaces the specialist process boundary and RapidOCR provider with
in-memory doubles: no real weights, services or private pages are used.
"""
import json
import zipfile
from contextlib import closing

import fitz
import pytest

pytest.importorskip('rapidocr_onnxruntime')

from ebkit.conversion import models, ocr, ocr_alignment, ocr_model, pipeline
from ebkit.conversion.ocr_alignment import numeric_conflict
from ebkit.conversion.models import ModelError
from ebkit.web.settings import Settings


def rows(*items):
    """RapidOCR-style rows: (text, confidence[, box]) with a stable default geometry."""
    result = []
    for i, item in enumerate(items):
        text, confidence = item[0], item[1]
        box = list(item[2]) if len(item) > 2 else [10, 20 + 40 * i, 600, 50 + 40 * i]
        result.append({'text': text, 'confidence': confidence, 'box': box})
    return result


def rapid_provider(*items):
    if all(isinstance(item, dict) for item in items):
        snapshot = [dict(item, box=list(item['box'])) for item in items]
    else:
        snapshot = rows(*items)

    def call(image, width, height):
        return [dict(row, box=list(row['box'])) for row in snapshot]

    return call


def temporary(*args):
    return ocr_model.TemporaryModelError(*args)


def empty_output():
    error = ModelError('本地 OCR 未返回可用文字')
    error.empty_result = True
    return error


class Specialist:
    """Controllable stand-in for ``ocr_model.LocalTranscriber`` plus model availability."""

    def __init__(self, monkeypatch, *installed, rapid=True, runtime=True):
        self.installed = installed
        self.replies = []
        self.transcript = ''
        self.calls = []
        self.instances = []
        self.last_path = 'short'
        self.notice = ''
        monkeypatch.setattr(ocr, 'find_spec', lambda name: object() if rapid else None)
        monkeypatch.setattr(ocr_model, 'runtime', lambda: '/fake/llama-mtmd-cli' if runtime else None)
        monkeypatch.setattr(ocr_model, 'installed',
                            lambda engine, checksum=False: engine in self.installed)
        monkeypatch.setattr(ocr_model, 'LocalTranscriber', self._open)

    def _open(self, engine):
        case = self

        class Transcriber:
            closed = 0

            def __init__(self):
                self.last_path = case.last_path
                self.notice = case.notice

            def __call__(self, image):
                case.calls.append(engine)
                if case.replies:
                    reply = case.replies.pop(0)
                    if isinstance(reply, BaseException):
                        raise reply
                    return reply
                return case.transcript

            def close(self):
                self.closed += 1

        instance = Transcriber()
        self.instances.append(instance)
        return instance


def image_page(title):
    with fitz.open() as doc:
        page = doc.new_page(width=460, height=360)
        page.insert_text((35, 70), title, fontsize=24)
        page.insert_text((35, 135), 'The river flows through the valley.', fontsize=16)
        return page.get_pixmap(matrix=fitz.Matrix(2, 2)).tobytes()


def scanned_zip(path, title='Chapter 1 Sun'):
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('scan.png', image_page(title))


class RapidStub:
    """RapidOCR stand-in used by full-pipeline tests."""

    def __init__(self, lines):
        self.lines = lines
        self.calls = 0

    def __call__(self, image, width, height):
        self.calls += 1
        return [dict(row, box=list(row['box'])) for row in self.lines]


# --------------------------------------------------------------------------- choices/settings


def test_hybrid_choice_and_engine_follow_available_models(monkeypatch):
    Specialist(monkeypatch)  # runtime ready, no specialist weights
    ids = {row['id'] for row in ocr.choices()}
    assert ids == {'rapidocr', 'hybrid', 'deepseek-ocr-2', 'glm-ocr', 'remote'}
    hybrid = next(row for row in ocr.choices() if row['id'] == 'hybrid')
    assert hybrid['available'] is True and '未安装可用的专用模型' in hybrid['detail']
    assert ocr.hybrid_engine() is None

    Specialist(monkeypatch, 'deepseek-ocr-2', 'glm-ocr')
    assert ocr.hybrid_engine() == 'glm-ocr'  # prefers the smaller bundle
    assert 'GLM-OCR' in next(row for row in ocr.choices() if row['id'] == 'hybrid')['detail']

    Specialist(monkeypatch, 'deepseek-ocr-2')
    assert ocr.hybrid_engine() == 'deepseek-ocr-2'
    Specialist(monkeypatch, 'glm-ocr', runtime=False)
    assert ocr.hybrid_engine() is None
    assert next(row for row in ocr.choices() if row['id'] == 'hybrid')['available'] is True
    Specialist(monkeypatch, 'glm-ocr', rapid=False)
    hybrid = next(row for row in ocr.choices() if row['id'] == 'hybrid')
    assert hybrid['available'] is False and 'RapidOCR' in hybrid['detail']
    with pytest.raises(ModelError):
        ocr.validate('hybrid', available=True)


def test_settings_persist_hybrid_and_keep_it_local(tmp_path, monkeypatch):
    Specialist(monkeypatch, 'glm-ocr')
    for key in ('API_KEY', 'API_URL', 'VISION_MODEL', 'DECISION_MODEL'):
        monkeypatch.delenv(key, raising=False)
    settings = Settings(tmp_path, tmp_path / 'missing.env')
    saved = settings.save({'ocr': {'engine': 'hybrid'}})
    assert saved['ocr']['engine'] == 'hybrid' and saved['ocr']['fallback'] is True
    assert saved['vision']['enabled'] is False
    assert settings.path.is_file()
    assert 'engines' in saved['ocr'] and any(row['id'] == 'hybrid' for row in saved['ocr']['engines'])

    reloaded = Settings(tmp_path, tmp_path / 'missing.env')
    assert reloaded.public()['ocr']['engine'] == 'hybrid'
    assert reloaded.snapshot(local=True)['ocr'] == {'engine': 'hybrid', 'fallback': True}
    assert reloaded.for_crop({'engine': 'hybrid'}) == {'ocr': {'engine': 'hybrid', 'fallback': True}}
    assert reloaded.for_test('ocr', {'engine': 'hybrid'}) == {'ocr': {'engine': 'hybrid', 'fallback': False}}
    with pytest.raises(ModelError):
        reloaded.save({'ocr': {'engine': 'hybrid'}, 'vision': {'enabled': True}})

    remote = reloaded.save({'ocr': {'engine': 'remote'},
                            'vision': {'api_url': 'http://127.0.0.1:9/v1', 'model': 'vision', 'api_key': 'test-key'}})
    assert remote['vision']['enabled'] is True
    local = reloaded.save({'ocr': {'engine': 'hybrid'}})
    assert local['vision']['enabled'] is False and local['ocr']['engine'] == 'hybrid'
    assert 'test-key' not in json.dumps(local)


# --------------------------------------------------------------------------- hybrid policy


def test_hybrid_high_confidence_page_skips_specialist(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    base = rows(('Chapter 1 Morning', 0.99), ('The river flows through the valley.', 0.93))
    reader = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider(*base))
    warnings = []
    out = reader.page(b'img', 300, 200, 1, warnings)
    assert out == base
    assert case.calls == [] and case.instances == []
    event = reader.events[0]
    assert event['requested'] == 'hybrid' and event['engine'] == 'rapidocr'
    assert event['fallback'] is False and event['hybrid_outcome'] == 'skipped'
    assert event['upgraded'] is False and event['low_confidence'] == 0
    assert event['min_confidence'] == 0.93 and event['suspicious'] == 0
    assert event['matched_lines'] == 0 and event['upgrade_reasons'] == [] and event['uncertain'] == 0
    assert warnings == []
    summary = reader.report()['ocr_summary']
    assert summary['used'] == {'rapidocr': 1} and summary['attempted'] == 1
    assert summary['hybrid']['specialist'] == 'glm-ocr' and summary['hybrid']['skipped_pages'] == [1]
    assert summary['low_confidence_pages'] == [] and summary['uncertain_pages'] == []


def test_hybrid_adopts_low_confidence_and_keeps_high_confidence_text(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    case.transcript = 'Chapter 1 Morning\nthe long river valley'
    base = rows(('Chapter 1 Mornlng', 0.58), ('the long riyer valley', 0.96))
    reader = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider(*base))
    warnings = []
    out = reader.page(b'img', 300, 200, 1, warnings)
    assert [row['text'] for row in out] == ['Chapter 1 Morning', 'the long riyer valley']
    assert [row['box'] for row in out] == [row['box'] for row in base]
    assert case.calls == ['glm-ocr'] and warnings == []
    event = reader.events[0]
    assert event['engine'] == 'glm-ocr' and event['fallback'] is False
    assert event['hybrid_outcome'] == 'upgraded' and event['upgraded'] is True
    assert event['upgrade_reasons'] == ['low_confidence']
    assert event['low_confidence'] == 1 and event['min_confidence'] == 0.58
    assert event['matched_lines'] == 2 and event['anchor_lines'] == 2
    assert event['uncertain'] == 1
    assert event['uncertain_items'] == [{'kind': 'high_confidence_diff', 'index': 1,
                                         'box': base[1]['box'], 'confidence': 0.96}]
    assert '风险差异' in event['reason']
    summary = reader.report()['ocr_summary']
    assert summary['used'] == {'glm-ocr': 1}
    assert summary['upgraded_pages'] == [1] and summary['uncertain_pages'] == [1]
    assert summary['hybrid']['upgraded_pages'] == [1] and summary['hybrid']['uncertain_pages'] == [1]


def test_hybrid_reviews_without_change_when_only_high_confidence_differs(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    case.transcript = 'the long river valley\nHello □orld'
    base = rows(('the long riyer valley', 0.95), ('Hello □orld', 0.95))
    reader = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider(*base))
    out = reader.page(b'img', 300, 200, 1, [])
    assert [row['text'] for row in out] == ['the long riyer valley', 'Hello □orld']
    event = reader.events[0]
    assert case.calls == ['glm-ocr'] and event['matched_lines'] == 2
    assert event['engine'] == 'rapidocr' and event['fallback'] is False
    assert event['hybrid_outcome'] == 'reviewed' and event['upgraded'] is False
    assert event['upgrade_reasons'] == ['suspicious']
    assert event['uncertain'] == 1 and event['uncertain_items'][0]['kind'] == 'high_confidence_diff'
    assert '风险差异' in event['reason']
    summary = reader.report()['ocr_summary']
    assert summary['hybrid']['reviewed_pages'] == [1]
    assert summary['uncertain_pages'] == [1] and summary['suspicious_pages'] == [1]


def test_hybrid_repairs_suspicious_line_without_low_confidence(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    case.transcript = 'Hello World\nChapter 1 Morning'
    base = rows(('Hello □orld', 0.96), ('Chapter 1 Morning', 0.99))
    reader = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider(*base))
    out = reader.page(b'img', 300, 200, 1, [])
    assert [row['text'] for row in out] == ['Hello World', 'Chapter 1 Morning']
    event = reader.events[0]
    assert event['low_confidence'] == 0 and event['suspicious'] == 0
    assert event['upgrade_reasons'] == ['suspicious']
    assert event['engine'] == 'glm-ocr' and event['hybrid_outcome'] == 'upgraded'
    assert event['upgraded'] is True and event['uncertain'] == 0


def test_numeric_conflict_and_o_zero_recovery(monkeypatch):
    assert numeric_conflict('Book 782', 'Book 783')
    assert numeric_conflict('3.14', '314') and numeric_conflict('12.5%', '12.5')
    assert numeric_conflict('-8', '8') and numeric_conflict('第 42 页', '第 43 页')
    assert numeric_conflict('the long reference x+4', 'the long reference x-4')
    assert not numeric_conflict('B00k782', 'Book 782')
    # A genuine numeric edit is still rejected by the aligner itself.
    anchors = rows(('Book 782', 0.60))
    assert ocr_alignment.align_text('Book 783', anchors) == ([dict(anchors[0])], 0)

    case = Specialist(monkeypatch, 'glm-ocr')
    case.transcript = 'Book 783'
    reader = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider(*anchors))
    out = reader.page(b'img', 300, 200, 1, [])
    assert [row['text'] for row in out] == ['Book 782']
    event = reader.events[0]
    assert event['engine'] == 'rapidocr' and event['hybrid_outcome'] == 'fallback'
    assert event['fallback'] is True
    assert event['upgraded'] is False


def test_hybrid_digit_conflict_guard_keeps_base(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    base = rows(('Book 782', 0.60))

    def candidate(text, anchors):
        return [dict(anchors[0], text='Book 783')], 1

    monkeypatch.setattr(ocr_alignment, 'align_text', candidate)
    reader = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider(*base))
    out = reader.page(b'img', 300, 200, 1, [])
    assert [row['text'] for row in out] == ['Book 782']
    event = reader.events[0]
    assert event['hybrid_outcome'] == 'reviewed' and event['upgraded'] is False
    assert event['uncertain'] == 1
    assert event['uncertain_items'] == [{'kind': 'digit_conflict', 'index': 0,
                                         'box': base[0]['box'], 'confidence': 0.6}]


def test_hybrid_without_boxes_or_alignable_text_skips_specialist(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    reader = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider())
    assert reader.page(b'img', 300, 200, 1, []) == []
    event = reader.events[0]
    assert event['engine'] == 'none' and event['hybrid_outcome'] == 'skipped'
    assert event['fallback'] is False and '未检测到可靠行框' in event['reason']
    assert reader.report()['ocr_summary']['used'] == {}

    short = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider(('782', 0.50)))
    assert [row['text'] for row in short.page(b'img', 300, 200, 2, [])] == ['782']
    event = short.events[0]
    assert event['hybrid_outcome'] == 'skipped' and event['upgrade_reasons'] == ['low_confidence']
    assert '可对齐内容不足' in event['reason']
    assert case.calls == []


def test_hybrid_without_specialist_explains_base_path(monkeypatch):
    case = Specialist(monkeypatch)  # no installed weights
    base = rows(('Chapter 1 Mornlng', 0.55), ('Hello □orld', 0.97))
    reader = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider(*base))
    warnings = []
    out = reader.page(b'img', 300, 200, 1, warnings)
    assert [row['text'] for row in out] == [row['text'] for row in base]
    assert case.calls == [] and case.instances == []
    event = reader.events[0]
    assert event['engine'] == 'rapidocr' and event['fallback'] is False
    assert event['hybrid_outcome'] == 'no_specialist' and event['specialist'] is None
    assert event['low_confidence'] == 1 and event['suspicious'] == 1
    assert event['upgrade_reasons'] == ['low_confidence', 'suspicious']
    assert '未安装可用的专用模型' in event['reason']
    assert len(warnings) == 1 and '未安装可用' in warnings[0]
    reader.page(b'img', 300, 200, 2, warnings)
    assert len(warnings) == 1  # book-level warning only once
    summary = reader.report()['ocr_summary']
    assert summary['hybrid']['no_specialist_pages'] == [1, 2]
    assert summary['hybrid']['specialist'] is None
    assert summary['suspicious_pages'] == [1, 2] and summary['low_confidence_pages'] == [1, 2]

    crop = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider(*base)).crop(b'img', 300, 200)
    assert crop['requested'] == 'hybrid' and crop['engine'] == 'rapidocr' and crop['upgraded'] is False
    assert '未安装可用的专用模型' in crop['warning']
    assert crop['text'] == 'Chapter 1 Mornlng Hello □orld'

    # Missing specialist models are a base path, not a fallback failure even in strict mode.
    strict = ocr.Reader({'ocr': {'engine': 'hybrid', 'fallback': False}}, rapid_provider(*base))
    assert [row['text'] for row in strict.page(b'img', 300, 200, 1, [])] == [row['text'] for row in base]
    assert strict.events[0]['hybrid_outcome'] == 'no_specialist'


# --------------------------------------------------------------------------- failures and lifecycle


def test_temporary_failure_only_affects_that_page(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    case.replies = [temporary('本机专用 OCR 正在处理其他请求，请稍后重试'), 'Chapter 1 Morning']
    base = rows(('Chapter 1 Mornlng', 0.58))
    reader = ocr.Reader({'ocr': {'engine': 'hybrid', 'fallback': True}}, rapid_provider(*base))
    warnings = []
    first = reader.page(b'one', 300, 200, 1, warnings)
    assert [row['text'] for row in first] == ['Chapter 1 Mornlng']
    event = reader.events[0]
    assert event['engine'] == 'rapidocr' and event['fallback'] is True
    assert event['hybrid_outcome'] == 'fallback' and event['upgraded'] is False
    assert '正在处理其他请求' in event['reason']
    assert reader.disabled is False
    assert any('第 1 页' in w and '暂时不可用' in w for w in warnings)

    second = reader.page(b'two', 300, 200, 2, warnings)
    assert [row['text'] for row in second] == ['Chapter 1 Morning']
    assert reader.events[1]['engine'] == 'glm-ocr' and reader.events[1]['hybrid_outcome'] == 'upgraded'
    assert reader.events[1]['upgraded'] is True and reader.disabled is False
    assert case.calls == ['glm-ocr', 'glm-ocr']
    summary = reader.report()['ocr_summary']
    assert summary['fallback_pages'] == [1] and summary['upgraded_pages'] == [2]
    assert summary['used'] == {'rapidocr': 1, 'glm-ocr': 1}


def test_strict_mode_reports_the_failing_page(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    case.replies = [temporary('本机专用 OCR 正在处理其他请求，请稍后重试')]
    base = rows(('Chapter 1 Mornlng', 0.58))
    reader = ocr.Reader({'ocr': {'engine': 'hybrid', 'fallback': False}}, rapid_provider(*base))
    with pytest.raises(ModelError, match='第 1 页 GLM-OCR 失败，未允许回退') as info:
        reader.page(b'img', 300, 200, 1, [])
    assert '正在处理其他请求' in str(info.value)

    direct = Specialist(monkeypatch, 'glm-ocr')
    direct.replies = [temporary('本机专用 OCR 超过 120 秒，请缩小选区或改用 RapidOCR')]
    strict = ocr.Reader({'ocr': {'engine': 'glm-ocr', 'fallback': False}}, rapid_provider(*base))
    with pytest.raises(ModelError, match='第 1 页 GLM-OCR 失败，未允许回退') as info:
        strict.page(b'img', 300, 200, 1, [])
    assert '超过 120 秒' in str(info.value)


def test_direct_specialist_temporary_failure_retries_next_page(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    case.replies = [temporary('本机专用 OCR 正在处理其他请求，请稍后重试'), 'Chapter 1 Morning']
    base = rows(('Chapter 1 Mornlng', 0.58))
    reader = ocr.Reader({'ocr': {'engine': 'glm-ocr', 'fallback': True}}, rapid_provider(*base))
    warnings = []
    first = reader.page(b'img', 300, 200, 1, warnings)
    assert [row['text'] for row in first] == ['Chapter 1 Mornlng']
    assert reader.events[0]['engine'] == 'rapidocr' and reader.events[0]['fallback'] is True
    assert reader.disabled is False
    assert any('暂时不可用' in w and '第 1 页' in w for w in warnings)
    second = reader.page(b'img', 300, 200, 2, warnings)
    assert [row['text'] for row in second] == ['Chapter 1 Morning']
    assert reader.events[1]['engine'] == 'glm-ocr' and reader.disabled is False
    assert case.calls == ['glm-ocr', 'glm-ocr']


def test_permanent_local_failure_disables_later_pages(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    case.replies = [ModelError('本地 OCR 运行程序或模型缺失、损坏，请运行 ebkit-ocr status')]
    base = rows(('Chapter 1 Mornlng', 0.58))
    reader = ocr.Reader({'ocr': {'engine': 'hybrid', 'fallback': True}}, rapid_provider(*base))
    warnings = []
    first = reader.page(b'img', 300, 200, 1, warnings)
    assert [row['text'] for row in first] == ['Chapter 1 Mornlng']
    event = reader.events[0]
    assert event['engine'] == 'rapidocr' and event['fallback'] is True
    assert event['hybrid_outcome'] == 'fallback' and event['upgraded'] is False
    assert reader.disabled is True
    assert any('第 1 页起停用本机专用 OCR（GLM-OCR）' in w for w in warnings)

    second = reader.page(b'img', 300, 200, 2, warnings)
    assert [row['text'] for row in second] == ['Chapter 1 Mornlng']
    event = reader.events[1]
    assert event['engine'] == 'rapidocr' and event['fallback'] is True
    assert event['hybrid_outcome'] == 'disabled' and event['upgraded'] is False
    assert case.calls == ['glm-ocr']  # the specialist is not tried again in this book
    summary = reader.report()['ocr_summary']
    assert summary['fallback_pages'] == [1, 2]
    assert summary['hybrid']['disabled_pages'] == [2] and summary['hybrid']['fallback_pages'] == [1, 2]

    strict = Specialist(monkeypatch, 'glm-ocr')
    strict.replies = [ModelError('本地 OCR 运行程序或模型缺失，请运行 ebkit-ocr status')]
    with pytest.raises(ModelError, match='第 3 页 GLM-OCR 失败，未允许回退'):
        ocr.Reader({'ocr': {'engine': 'glm-ocr', 'fallback': False}},
                   rapid_provider(*base)).page(b'img', 300, 200, 3, [])


def test_empty_output_and_unmatched_transcript_retry_next_page(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    case.replies = [empty_output(), 'Completely unrelated words', 'Chapter 1 Morning']
    base = rows(('Chapter 1 Mornlng', 0.58))
    reader = ocr.Reader({'ocr': {'engine': 'hybrid', 'fallback': True}}, rapid_provider(*base))
    warnings = []
    first = reader.page(b'img', 300, 200, 1, warnings)
    assert [row['text'] for row in first] == ['Chapter 1 Mornlng']
    assert reader.events[0]['hybrid_outcome'] == 'fallback' and reader.events[0]['fallback'] is True
    assert '未返回可用文字' in reader.events[0]['reason']
    assert reader.disabled is False
    assert any('第 1 页' in w and '结果未采用' in w for w in warnings)

    second = reader.page(b'img', 300, 200, 2, warnings)
    assert [row['text'] for row in second] == ['Chapter 1 Mornlng']
    assert reader.events[1]['matched_lines'] == 0 and '不匹配' in reader.events[1]['reason']
    assert reader.events[1]['hybrid_outcome'] == 'fallback' and reader.disabled is False

    third = reader.page(b'img', 300, 200, 3, warnings)
    assert [row['text'] for row in third] == ['Chapter 1 Morning']
    assert reader.events[2]['hybrid_outcome'] == 'upgraded'
    assert case.calls == ['glm-ocr', 'glm-ocr', 'glm-ocr']


def test_unreliable_alignment_is_kept_and_flagged(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    case.transcript = 'Chapter 1 Morning'
    base = rows(('Chapter 1 Mornlng', 0.58), ('The river flows', 0.95),
                ('Across the valley', 0.95), ('Spring story', 0.95))
    reader = ocr.Reader({'ocr': {'engine': 'hybrid', 'fallback': True}}, rapid_provider(*base))
    warnings = []
    out = reader.page(b'img', 300, 200, 1, warnings)
    assert [row['text'] for row in out] == [row['text'] for row in base]
    event = reader.events[0]
    assert event['matched_lines'] == 1 and event['anchor_lines'] == 4
    assert event['fallback'] is True and event['upgraded'] is False
    assert event['hybrid_outcome'] == 'fallback' and reader.disabled is False
    assert event['uncertain'] == 1
    assert event['uncertain_items'] == [{'kind': 'unreliable_alignment', 'index': None,
                                         'box': None, 'confidence': None}]
    assert '可靠匹配不足' in event['reason']
    assert any('第 1 页' in w and '结果未采用' in w for w in warnings)

    strict = Specialist(monkeypatch, 'glm-ocr')
    strict.transcript = 'Chapter 1 Morning'
    with pytest.raises(ModelError, match='第 1 页 GLM-OCR 失败，未允许回退'):
        ocr.Reader({'ocr': {'engine': 'hybrid', 'fallback': False}},
                   rapid_provider(*base)).page(b'img', 300, 200, 1, [])


def test_hybrid_never_sends_pages_or_crops_to_remote(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail('hybrid must not call a remote model')

    monkeypatch.setattr(models, 'recognize', no_network)
    case = Specialist(monkeypatch, 'glm-ocr')
    case.transcript = 'Chapter 1 Morning'
    vision = {'api_url': 'https://example.org/v1', 'model': 'vision', 'api_key': 'sensitive-value'}
    base = rows(('Chapter 1 Mornlng', 0.58))
    reader = ocr.Reader({'ocr': {'engine': 'hybrid'}, 'vision': vision}, rapid_provider(*base))
    assert reader.remote is None
    out = reader.page(b'img', 300, 200, 1, [])
    assert [row['text'] for row in out] == ['Chapter 1 Morning']
    crop = ocr.Reader({'ocr': {'engine': 'hybrid'}, 'vision': vision},
                      rapid_provider(*base)).crop(b'img', 300, 200)
    assert crop['engine'] == 'glm-ocr' and crop['text'] == 'Chapter 1 Morning'
    assert 'sensitive-value' not in json.dumps(crop)
    assert case.calls == ['glm-ocr', 'glm-ocr']


def test_crop_uses_the_same_hybrid_policy(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    case.transcript = 'Chapter 1 Morning\nthe long river valley'
    base = rows(('Chapter 1 Mornlng', 0.58), ('the long riyer valley', 0.96))
    provider = rapid_provider(*base)
    result = ocr.Reader({'ocr': {'engine': 'hybrid'}}, provider).crop(b'img', 300, 200)
    assert result['mode'] == 'ocr' and result['requested'] == 'hybrid'
    assert result['engine'] == 'glm-ocr' and result['upgraded'] is True
    assert result['text'] == 'Chapter 1 Morning the long riyer valley'
    assert result['needs_review'] is True and '风险差异' in result['warning']
    assert '风险差异' in result['reason'] and result['alignment_status'] == 'conflict'

    calls = len(case.calls)
    high = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider(('Chapter 1 Morning', 0.99)))
    result = high.crop(b'img', 300, 200)
    assert result['engine'] == 'rapidocr' and result['upgraded'] is False and len(case.calls) == calls
    assert '未调用专用模型' in result['reason']

    case.replies = [temporary('本机专用 OCR 正在处理其他请求，请稍后重试')]
    fallback = ocr.Reader({'ocr': {'engine': 'hybrid', 'fallback': True}}, provider)
    result = fallback.crop(b'img', 300, 200)
    assert result['engine'] == 'rapidocr' and result['upgraded'] is False
    assert '正在处理其他请求' in result['warning']
    assert result['text'] == 'Chapter 1 Mornlng the long riyer valley'

    case.replies = [temporary('本机专用 OCR 正在处理其他请求，请稍后重试')]
    strict = ocr.Reader({'ocr': {'engine': 'hybrid', 'fallback': False}}, provider)
    with pytest.raises(ModelError, match='未允许回退'):
        strict.crop(b'img', 300, 200)


def test_local_path_and_notice_are_recorded(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    case.transcript = 'Chapter 1 Morning'
    case.last_path = 'resident'
    case.notice = '常驻进程不可用，已改用短进程。'
    base = rows(('Chapter 1 Mornlng', 0.58))
    reader = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider(*base))
    reader.page(b'img', 300, 200, 1, [])
    event = reader.events[0]
    assert event['local_path'] == 'resident'
    assert event['local_notice'] == '常驻进程不可用，已改用短进程。'
    assert event['upgraded'] is True
    result = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider(*base)).crop(b'img', 300, 200)
    assert result['local_path'] == 'resident'
    assert result['local_notice'] == '常驻进程不可用，已改用短进程。'
    assert '已改用短进程' in result['warning']


def test_reader_close_releases_local_inference(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    case.transcript = 'Chapter 1 Morning'
    base = rows(('Chapter 1 Mornlng', 0.58))
    reader = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider(*base))
    assert case.instances == []
    reader.page(b'img', 300, 200, 1, [])
    assert len(case.instances) == 1 and case.instances[0].closed == 0
    reader.close()
    assert case.instances[0].closed == 1
    reader.close()
    assert case.instances[0].closed == 1

    with closing(ocr.Reader({'ocr': {'engine': 'glm-ocr'}}, rapid_provider(*base))) as scoped:
        scoped.page(b'img', 300, 200, 1, [])
    assert len(case.instances) == 2 and case.instances[1].closed == 1
    with ocr.Reader({'ocr': {'engine': 'glm-ocr'}}, rapid_provider(*base)) as scoped:
        scoped.page(b'img', 300, 200, 1, [])
    assert len(case.instances) == 3 and case.instances[2].closed == 1

    # A transcriber without close() must not break teardown.
    monkeypatch.setattr(ocr_model, 'LocalTranscriber', lambda engine: (lambda image: 'Chapter 1 Morning'))
    plain = ocr.Reader({'ocr': {'engine': 'glm-ocr'}}, rapid_provider(*base))
    plain.page(b'img', 300, 200, 1, [])
    plain.close()
    assert plain.local is None


def test_report_accepts_cached_and_sparse_events(monkeypatch):
    Specialist(monkeypatch)
    reader = ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider())
    reader.events.extend([
        # Cache-hit events from an older run keep only the original keys.
        dict(page=1, requested='hybrid', engine='glm-ocr', attempted=False, fallback=False,
             matched_lines=2, lines=3, cached=True),
        dict(page=2, requested='glm-ocr', engine='rapidocr', attempted=False, fallback=True,
             matched_lines=0, lines=0, cached=True),
        dict(page=3, requested='glm-ocr', engine='rapidocr', attempted=True, fallback=False,
             matched_lines=0, lines=2, low_confidence=1, min_confidence=0.61, suspicious=1,
             upgraded=False, uncertain=0),
    ])
    report = reader.report()
    summary = report['ocr_summary']
    assert summary['attempted'] == 1
    assert summary['used'] == {'glm-ocr': 1, 'rapidocr': 1}
    assert summary['fallback_pages'] == [2]
    assert summary['cached_pages'] == [1, 2]
    assert summary['low_confidence_pages'] == [3] and summary['suspicious_pages'] == [3]
    assert summary['upgraded_pages'] == [] and summary['uncertain_pages'] == []
    assert summary['hybrid']['specialist'] is None
    assert summary['hybrid']['fallback_pages'] == [2]
    assert summary['hybrid']['skipped_pages'] == []
    assert report['ocr_details'] == reader.events


# --------------------------------------------------------------------------- pipeline and probe


def test_probe_accepts_hybrid_actual_engine(monkeypatch):
    case = Specialist(monkeypatch, 'glm-ocr')
    rapid = RapidStub(rows(('BOOK 782', 0.99)))
    monkeypatch.setattr(pipeline, 'LocalReader', lambda: rapid)
    message = ocr.probe({'ocr': {'engine': 'hybrid', 'fallback': False}})
    assert '782' in message and 'RapidOCR' in message and case.calls == []

    case2 = Specialist(monkeypatch, 'glm-ocr')
    case2.transcript = 'BOOK 782'
    monkeypatch.setattr(pipeline, 'LocalReader', lambda: RapidStub(rows(('B00K 782', 0.60))))
    message = ocr.probe({'ocr': {'engine': 'hybrid', 'fallback': False}})
    assert '782' in message and 'GLM-OCR' in message and case2.calls == ['glm-ocr']


def test_hybrid_end_to_end_and_checkpoint_retry(monkeypatch, tmp_path):
    case = Specialist(monkeypatch, 'glm-ocr')
    case.replies = [temporary('本机专用 OCR 正在处理其他请求，请稍后重试'), 'Chapter 1 Morning']
    rapid = RapidStub(rows(('Chapter 1 Mornlng', 0.58), ('The river flows through the valley.', 0.97)))
    monkeypatch.setattr(pipeline, 'LocalReader', lambda: rapid)
    source, out, checkpoints = tmp_path / 'scans.zip', tmp_path / 'out', tmp_path / 'ckpt'
    out.mkdir()
    scanned_zip(source)
    config = {'ocr': {'engine': 'hybrid', 'fallback': True}}
    progress = lambda *_: None

    first = pipeline.convert(source, out, source.name, config, progress,
                             layout_engine='rules', checkpoint_dir=checkpoints)
    assert first['vision_calls'] == 0
    assert first['ocr_summary']['used'] == {'rapidocr': 1}
    assert first['ocr_details'][0]['hybrid_outcome'] == 'fallback'
    assert first['ocr_details'][0]['fallback'] is True
    assert first['ocr_details'][0]['upgraded'] is False
    with fitz.open(out / 'book.pdf') as pdf:
        assert 'Morning' not in pdf[0].get_text()

    # A fallback page is never checkpointed, so the next run retries the specialist.
    second = pipeline.convert(source, out, source.name, config, progress,
                              layout_engine='rules', checkpoint_dir=checkpoints)
    event = second['ocr_details'][0]
    assert event['requested'] == 'hybrid' and event['engine'] == 'glm-ocr'
    assert event['upgraded'] is True and event['fallback'] is False
    assert event['hybrid_outcome'] == 'upgraded'
    assert event['matched_lines'] == 1 and event['anchor_lines'] == 2 and event['low_confidence'] == 1
    assert event['uncertain'] == 0
    assert second['ocr_summary']['used'] == {'glm-ocr': 1}
    assert second['ocr_summary']['hybrid']['upgraded_pages'] == [1]
    with fitz.open(out / 'book.pdf') as pdf:
        assert 'Morning' in pdf[0].get_text()
    assert case.calls == ['glm-ocr', 'glm-ocr']

    # A successfully upgraded page is reused from the checkpoint without inference.
    third = pipeline.convert(source, out, source.name, config, progress,
                             layout_engine='rules', checkpoint_dir=checkpoints)
    event = third['ocr_details'][0]
    assert event['cached'] is True and event['attempted'] is False
    assert event['engine'] == 'glm-ocr' and event['upgraded'] is True
    assert third['ocr_summary']['attempted'] == 0
    assert third['ocr_summary']['used'] == {'glm-ocr': 1}
    assert third['ocr_summary']['cached_pages'] == [1]
    assert third['ocr_summary']['upgraded_pages'] == [1]
    assert third['ocr_summary']['hybrid']['upgraded_pages'] == [1]
    assert case.calls == ['glm-ocr', 'glm-ocr']
