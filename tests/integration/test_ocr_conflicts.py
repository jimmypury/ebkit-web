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
