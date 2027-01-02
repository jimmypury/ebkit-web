"""Use actual alignment and decision logic on deterministic paired transcriptions."""
import json

import pytest

from ebkit.conversion import ocr
from ebkit.conversion.ocr_alignment import align_text, numeric_conflict
from tests.integration.test_hybrid_ocr import Specialist, rapid_provider, rows


def reader_for(monkeypatch, base, transcript):
    specialist = Specialist(monkeypatch, 'glm-ocr')
    specialist.transcript = '\n'.join(transcript)
    return ocr.Reader({'ocr': {'engine': 'hybrid'}}, rapid_provider(*base))


@pytest.mark.parametrize(('original', 'candidate', 'flag'), [
    ('请仔细核对参考手册第782页的数据。', '请仔细核对参考手册第783页的数据。', 'digit_conflict'),
    ('研究人员每次将实验材料总量控制在10毫克。', '研究人员每次将实验材料总量控制在10千克。', 'unit_conflict'),
    ('The total mass is 10 kg per container.', 'The total mass is 10 mg per container.', 'unit_conflict'),
    ('每台设备的额定功率均为10 mW。', '每台设备的额定功率均为10 MW。', 'unit_conflict'),
    ('the fee is USD 30 per person', 'the fee is EUR 30 per person', 'unit_conflict'),
    ('每项预算人民币一万元整。', '每项预算人民币十万元整。', 'digit_conflict'),
])
def test_conflicting_row_never_hidden_by_other_matches(monkeypatch, original, candidate, flag):
    first, last = '实验结果及分析', '下一节：附录'
    base = rows((first, .99), (original, .67), (last, .99))
    with reader_for(monkeypatch, base, [first, candidate, last]) as reader:
        out = reader.page(b'img', 500, 600, 1, [])
        evt = reader.events[0]
        assert out[1]['text'] == original and out[1]['candidate'] == candidate
        assert out[1]['original_text'] == original and out[1]['box'] == base[1]['box']
        assert flag in out[1]['flags'] and evt['uncertain_items'][0]['kind'] == flag
        assert evt['alignment_status'] == 'conflict' and evt['matched_lines'] == 2
        assert '复核一致' not in evt['reason'] and evt['uncertain'] == 1
        assert original not in json.dumps(reader.report(), ensure_ascii=False)
        crop = reader.crop(b'img', 500, 600)
        assert original in crop['text'] and candidate not in crop['text']
        assert crop['needs_review'] and crop['warning'] and '复核一致' not in crop['reason']


@pytest.mark.parametrize(('old', 'new'), [
    ('10 mA', '10 MA'), ('10 MB', '10 Mb'), ('10 g/kg', '10 g/mg'),
    ('10 微克', '10 毫克'), ('十毫克', '十千克'), ('￥12', '$12'),
    ('1.5%', '15%'), ('2025-11-03', '2025-11-08'), ('3:5', '3:6'),
    ('3 × 10⁻⁵', '3 × 10⁵'), ('5.2 mg/mL', '5.2 mg/L'), ('第10页', '第11页'),
])
def test_scientific_currency_and_date_tokens_are_preserved(old, new):
    assert numeric_conflict(old, new)
    anchors = rows((old, .59))
    assert align_text(new, anchors) == (anchors, 0)


def test_single_conflict_returns_review_evidence_even_without_fallback_match(monkeypatch):
    base = rows(('Book 782', .55))
    with reader_for(monkeypatch, base, ['Book 783']) as reader:
        out = reader.page(b'img', 300, 200, 1, [])
        event = reader.events[0]
        assert event['fallback'] and event['alignment_status'] == 'unreliable'
        assert event['uncertain_items'][0]['kind'] == 'digit_conflict'
        assert out[0]['text'] == 'Book 782' and out[0]['candidate'] == 'Book 783'
        assert reader.crop(b'img', 300, 200)['needs_review']


def test_high_line_score_does_not_hide_character_or_allow_overwrite(monkeypatch):
    base = rows(('the long riyer valley', .96))
    base[0]['characters'] = [dict(index=11, text='y', confidence=.3, box=[70, 20, 90, 50])]
    with reader_for(monkeypatch, base, ['the long river valley']) as reader:
        out = reader.page(b'img', 300, 200, 1, [])
        assert reader.events[0]['upgrade_reasons'] == ['low_character']
        assert out[0]['text'] == base[0]['text']
        assert out[0]['flags'] == ['high_confidence_diff']
        assert out[0]['characters'] == base[0]['characters']
    base[0]['confidence'] = .68
    with reader_for(monkeypatch, base, ['the long river valley']) as reader:
        out = reader.page(b'img', 300, 200, 1, [])
        assert out[0]['text'] == 'the long river valley'
        assert out[0]['original_text'] == base[0]['text'] and out[0]['flags'] == ['auto_corrected']


@pytest.mark.parametrize('extra', [False, True])
def test_extra_and_missing_lines_do_not_claim_agreement(monkeypatch, extra):
    base = rows(('Known heading', .68), ('Known paragraph', .93))
    transcript = ['Known heading', 'Known paragraph', 'additional line'] if extra else ['Known heading']
    with reader_for(monkeypatch, base, transcript) as reader:
        reader.page(b'img', 300, 200, 1, [])
        event = reader.events[0]
        assert event['alignment_status'] == 'partial' and '一致' not in event['reason']
        assert event['extra_lines' if extra else 'unmatched_lines'] == 1
        assert reader.crop(b'img', 300, 200)['needs_review']


def test_all_conflicts_retained_without_page_text_in_report(monkeypatch):
    base = rows(*[(f'the long riyer valley {i}', .96, [10, 10+i*30, 900, 36+i*30])
                  for i in range(25)], ('End of chapter', .65, [10, 810, 900, 840]))
    transcript = [r['text'].replace('riyer', 'river') for r in base]
    with reader_for(monkeypatch, base, transcript) as reader:
        out = reader.page(b'img', 300, 200, 1, [])
        event = reader.events[0]
        assert event['uncertain'] == len(event['uncertain_items']) == 25
        assert all(r['candidate'] == transcript[i] for i, r in enumerate(out[:25]))
        assert 'valley' not in json.dumps(reader.report())


@pytest.mark.parametrize('engine', ['glm-ocr', 'deepseek-ocr-2', 'hybrid'])
@pytest.mark.parametrize(('old', 'new', 'expected'), [
    ('The infusion rate is 10 mg per mL for adults.', 'The infusion rate is 10 mg per L for adults.', 'unit_conflict'),
    ('The measured yield was 10 mg kg-1 in the sample.', 'The measured yield was 10 mg L-1 in the sample.', 'unit_conflict'),
    ('The condition x != 5 holds for every sample.', 'The condition x = 5 holds for every sample.', 'digit_conflict'),
    ('每一组的温度变化方向均为A → B。', '每一组的温度变化方向均为A ← B。', 'digit_conflict'),
    ('请仔细核对参考手册第782页的数据。', '请仔细核对参考手册第783页的数据。', 'digit_conflict'),
    ('The sample weighs 10 mg.', 'The sample weighs 10 kg.', 'unit_conflict'),
])
def test_specialist_risk_reaches_quality_without_exposing_transcripts(monkeypatch, engine, old, new, expected):
    import fitz
    from ebkit.conversion.document import page_snapshot
    from ebkit.web.quality import build_report
    from tests.integration.test_quality import blk, modern_report

    specialist = 'glm-ocr' if engine == 'hybrid' else engine
    model = Specialist(monkeypatch, specialist)
    model.transcript = f'The beginning\n{new}\nThe end'
    base = rows(('The beginning', .99), (old, .65 if engine == 'hybrid' else .99), ('The end', .99))
    with ocr.Reader({'ocr': {'engine': engine}}, rapid_provider(*base)) as reader, fitz.open() as doc:
        out = reader.page(b'img', 500, 500, 1, [])
        report = modern_report(1, **reader.report())
        event = report['ocr_details'][0]
        assert event['matched_lines'] == 2 and event['alignment_status'] == 'conflict'
        assert report['ocr_summary']['alignment'] == dict(anchor_lines=3, matched_lines=2, auto_corrected_lines=0)
        assert report['ocr_summary']['uncertain_pages'] == [1]
        blocks = [blk(f'p1-b{i}', text=r['text'], box=r['box'], source='ocr') for i, r in enumerate(out, 1)]
        snapshot = page_snapshot(doc.new_page(), blocks, {}, [], out)
        line = snapshot['lines'][1]
        assert line['text'] == line['original_text'] == old and line['candidate'] == new
        assert line['candidate_engine'] == specialist and line['engine'] == 'rapidocr'
        assert expected in line['flags'] and 'auto_corrected' not in line['flags']
        quality = build_report(1, report, dict(title='test', toc=report['outline']), {1: snapshot}, [])
        suspect = [i for i in quality['items'] if i.get('category') == 'confidence']
        assert len(suspect) == 1 and suspect[0]['line_id'] == 'p1-l2'
        assert suspect[0]['review_status'] == 'pending' and suspect[0]['evidence']['has_candidate']
        assert ('混合识别' if engine == 'hybrid' else ocr.NAMES[engine]) in suspect[0]['title']
        assert new not in json.dumps([report, quality], ensure_ascii=False)


@pytest.mark.parametrize('engine', ['deepseek-ocr-2', 'glm-ocr'])
def test_explicit_specialist_insufficient_alignment_conflict_and_next_page(monkeypatch, engine):
    model = Specialist(monkeypatch, engine)
    base = rows(('The long riyer valley', .64), ('Book 782', .99),
                *((f'Paragraph number {i}', .98) for i in range(8)))
    model.transcript = 'The long river valley\nBook 783'
    with ocr.Reader({'ocr': {'engine': engine}}, rapid_provider(*base)) as reader:
        output = reader.page(b'img', 500, 500, 1, [])
        assert [row['text'] for row in output] == [row['text'] for row in base]
        event = reader.events[0]
        assert event['alignment_status'] == 'unreliable' and event['fallback']
        assert event['matched_lines'] == 1 and event['anchor_lines'] == 10
        assert event['engine'] == 'rapidocr' and event['auto_corrected_lines'] == 0
        assert output[1]['candidate'] == 'Book 783' and 'digit_conflict' in output[1]['flags']
        assert 'unmatched' in output[-1]['flags'] and not reader.disabled
        model.transcript = '\n'.join(row['text'].replace('riyer', 'river') for row in base)
        second = reader.page(b'img', 500, 500, 2, [])
        assert second[0]['text'] == 'The long river valley' and second[0]['flags'] == ['auto_corrected']
        assert reader.report()['ocr_summary']['fallback_pages'] == [1]
    model.transcript = 'Book 783'
    with ocr.Reader({'ocr': {'engine': engine}}, rapid_provider(('Book 782', .99))) as reader:
        item, = reader.page(b'img', 500, 500, 1, [])
        assert item['text'] == 'Book 782' and item['candidate'] == 'Book 783'
        assert item['flags'] == ['digit_conflict']
    with ocr.Reader({'ocr': {'engine': engine, 'fallback': False}}, rapid_provider(*base)) as reader:
        with pytest.raises(ocr.ModelError, match='第 1 页.*未允许回退'):
            reader.page(b'img', 500, 500, 1, [])


def test_explicit_partial_alignment_and_extra_transcript_are_reviewable(monkeypatch):
    from ebkit.web.quality import build_report
    from tests.integration.test_quality import modern_report

    model = Specialist(monkeypatch, 'glm-ocr')
    base = rows(('First line', .99), ('Second line', .98))
    with ocr.Reader({'ocr': {'engine': 'glm-ocr'}}, rapid_provider(*base)) as reader:
        model.transcript = 'First line'
        found = reader.page(b'img', 500, 500, 1, [])
        assert found[1]['flags'] == ['unmatched']
        model.transcript = 'First line\nSecond line\nThird line'
        reader.page(b'img', 500, 500, 2, [])
        report = modern_report(2, **reader.report())
        assert all(e['alignment_status'] == 'partial' for e in reader.events)
        assert report['ocr_summary']['uncertain_pages'] == [1, 2]
        quality = build_report(2, report, dict(title='test', toc=report['outline']), {}, [1, 2])
        assert any(i['page'] == 1 and 'GLM-OCR' in i['title'] for i in quality['items'])
        assert any(i['page'] == 2 and '未定位' in i['title'] for i in quality['items'])


def test_policy_version_invalidates_only_local_specialist_checkpoints(monkeypatch):
    from ebkit.conversion.checkpoints import ocr_key

    Specialist(monkeypatch, 'glm-ocr')
    before = {name: ocr_key(name, {}) for name in ocr.NAMES}
    monkeypatch.setattr(ocr, 'HYBRID_POLICY_VERSION', ocr.HYBRID_POLICY_VERSION - 1)
    assert {name for name in ocr.NAMES if ocr_key(name, {}) != before[name]} == {
        'hybrid', 'glm-ocr', 'deepseek-ocr-2'}


def test_rejected_number_survives_checkpoint_but_never_enters_pdf_or_epub(tmp_path, monkeypatch):
    from zipfile import ZipFile

    import fitz
    from ebkit.conversion import pipeline
    from tests.integration.test_hybrid_ocr import RapidStub, scanned_zip

    provider = Specialist(monkeypatch, 'deepseek-ocr-2')
    sentence = 'The river flows through the valley.'
    provider.transcript = f'Book 783\n{sentence}'
    rapid = RapidStub(rows(('Book 782', .99), (sentence, .98)))
    monkeypatch.setattr(pipeline, 'LocalReader', lambda: rapid)
    source = tmp_path / 'sample.zip'
    scanned_zip(source, 'Book 782')
    for cached in (False, True):
        dest = tmp_path / ('retry' if cached else 'first')
        dest.mkdir()
        report = pipeline.convert(source, dest, source.name, {'ocr': {'engine': 'deepseek-ocr-2'}},
                                  lambda *_: None, layout_engine='rules', checkpoint_dir=tmp_path / 'cache')
        assert bool(report['ocr_details'][0].get('cached')) == cached
        assert report['ocr_summary']['uncertain_pages'] == [1]
        assert 'Book 783' not in json.dumps(report)
        snapshot = json.loads((dest / 'semantic/1.json').read_bytes())
        line = snapshot['lines'][0]
        assert line['text'] == 'Book 782' and line['candidate'] == 'Book 783'
        assert line['flags'] == ['digit_conflict']
        with fitz.open(dest / 'book.pdf') as pdf:
            text = pdf[0].get_text()
            assert '782' in text and '783' not in text
        with ZipFile(dest / 'book.epub') as book:
            body = b''.join(book.read(name) for name in book.namelist() if name.startswith('OEBPS/text/'))
            assert b'782' in body and b'783' not in body
    assert provider.calls == ['deepseek-ocr-2'] and rapid.calls == 1
