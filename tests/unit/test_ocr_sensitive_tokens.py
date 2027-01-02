"""Regression coverage for sensitive OCR token protection and candidate pairing."""
import pytest

pytest.importorskip('fitz')
from ebkit.conversion.ocr_alignment import align_text, conflict_flags, numeric_conflict


def boxes(*values):
    return [{'text': text, 'box': [15, 30*i, 550, 30*i+21]} for i, text in enumerate(values)]


REPRODUCED = [
    ('The infusion rate is 10 mg per mL for adults.',
     'The infusion rate is 10 mg per L for adults.', 'unit_conflict'),
    ('The measured yield was 10 mg kg-1 in the sample.',
     'The measured yield was 10 mg L-1 in the sample.', 'unit_conflict'),
    ('The condition x != 5 holds for every sample.',
     'The condition x = 5 holds for every sample.', 'digit_conflict'),
    ('A → B', 'A ← B', 'digit_conflict'),
]


@pytest.mark.parametrize(('old', 'new', 'flag'), REPRODUCED)
def test_reproduced_conflicts_keep_raw_line_and_candidate(old, new, flag):
    anchors = boxes(old)
    alignment = align_text(new, anchors)
    aligned, matched = alignment
    assert matched == 0
    assert aligned == anchors
    assert anchors[0]['text'] == old
    assert alignment.details.statuses == ('rejected',)
    assert alignment.details.candidates == (new,)
    assert conflict_flags(old, new) == [flag]
    assert numeric_conflict(old, new) and numeric_conflict(new, old)


@pytest.mark.parametrize(('old', 'new', 'flag'), [
    ('10 mg/mL', '10 mg/L', 'unit_conflict'),
    ('10 mg 每 mL', '10 mg 每 L', 'unit_conflict'),
    ('10 mg per mL', '10 mg per L', 'unit_conflict'),
    ('10 mg·mL-1', '10 mg·L-1', 'unit_conflict'),
    ('10 mg mL-1', '10 mg L-1', 'unit_conflict'),
    ('10 mg kg-1', '10 mg L-1', 'unit_conflict'),
    ('10 mg kg⁻¹', '10 mg L⁻¹', 'unit_conflict'),
    ('10 m²/s', '10 m²/L', 'unit_conflict'),
    ('10 m/s', '10 m s', 'unit_conflict'),
    ('10 m/s^2', '10 m/s^3', 'digit_conflict'),
    ('10 mL', '10 ML', 'unit_conflict'),
    ('10 mW', '10 MW', 'unit_conflict'),
])
def test_unit_syntax_variants_and_case_are_protected(old, new, flag):
    assert conflict_flags(old, new) == [flag]
    assert conflict_flags(new, old) == [flag]
    anchors = boxes(old)
    alignment = align_text(new, anchors)
    aligned, matched = alignment
    assert matched == 0 and aligned == anchors
    assert alignment.details.candidates == (new,)


@pytest.mark.parametrize(('old', 'new'), [
    ('10 Milligrams', '10 milligrams'),
    ('10 Square Metres', '10 square metres'),
    ('10 mg/mL', '10 mg per mL'),
    ('10 mg·mL', '10 mg mL'),
    ('10 mg 每 mL', '10 mg/mL'),
])
def test_equivalent_unit_spelling_is_not_a_conflict(old, new):
    assert conflict_flags(old, new) == []
    assert conflict_flags(new, old) == []


@pytest.mark.parametrize(('old', 'new'), [
    ('x != 5', 'x = 5'),
    ('x <> 5', 'x = 5'),
    ('x <= 5', 'x < 5'),
    ('x >= 5', 'x = 5'),
    ('x == 5', 'x = 5'),
    ('x ≤ 5', 'x ≥ 5'),
    ('x ≥ 5', 'x > 5'),
    ('x ≠ 5', 'x = 5'),
    ('x ≈ 5', 'x = 5'),
    ('x ≡ 5', 'x = 5'),
    ('A → B', 'A ← B'),
    ('A ⇒ B', 'A ⇐ B'),
    ('A ↔ B', 'A → B'),
    ('¬x', 'x'),
    ('if (!ready)', 'if (ready)'),
    ('if (!(a && b))', 'if ((a && b))'),
    ('flags & mask', 'flags | mask'),
])
def test_comparison_and_arrow_changes_are_bidirectional(old, new):
    assert conflict_flags(old, new) == ['digit_conflict']
    assert conflict_flags(new, old) == ['digit_conflict']


def test_exponents_cannot_move_between_factors_of_a_compound_unit():
    old = 'The velocity is reported as 10 m²/s in this table.'
    new = 'The velocity is reported as 10 m/s² in this table.'
    assert conflict_flags(old, new) == ['unit_conflict']
    assert align_text(new, boxes(old)) == (boxes(old), 0)


def test_degree_and_currency_symbols_are_preserved():
    assert conflict_flags('45°', '45') == ['digit_conflict']
    assert conflict_flags('￥12', '$12') == ['digit_conflict']


@pytest.mark.parametrize(('old', 'new'), [
    ('x != 5', 'x ! = 5'),
    ('x <= 5', 'x < = 5'),
])
def test_split_operator_tokens_keep_their_meaning(old, new):
    assert conflict_flags(old, new) == []
    assert conflict_flags('x = 5', new) == ['digit_conflict']


def test_ordinary_exclamation_and_normal_english_are_not_operators():
    assert conflict_flags('Hello!', 'Hello') == []
    assert conflict_flags('The answer is 5!', 'The answer is 5') == []
    anchors = boxes('Hello □orld! This is a test.')
    alignment = align_text('Hello World! This is a test.', anchors)
    aligned, matched = alignment
    assert matched == 1 and aligned[0]['text'] == 'Hello World! This is a test.'
    assert alignment.details.statuses == ('partial',)


@pytest.mark.parametrize(('old', 'new', 'statuses', 'candidates'), [
    ('The condition x !=\n5 holds for every sample.',
     'The condition x = 5 holds for every sample.',
     ('rejected', 'exact'), ('The condition x =', '5 holds for every sample.')),
    ('The condition x != 5 holds for every sample.',
     'The condition x =\n5 holds for every sample.',
     ('rejected',), ('The condition x = 5 holds for every sample.',)),
    ('The condition x = 5 holds for every sample.',
     'The condition x !\n= 5 holds for every sample.',
     ('rejected',), ('The condition x ! = 5 holds for every sample.',)),
])
def test_normalization_and_multiline_merging_cannot_bypass_check(old, new, statuses, candidates):
    anchors = boxes(*old.splitlines())
    alignment = align_text(new, anchors)
    aligned, matched = alignment
    assert aligned == anchors
    assert alignment.details.statuses == statuses
    assert alignment.details.candidates == candidates
    assert matched == statuses.count('exact')


def test_unit_split_across_lines_is_not_accepted():
    old = 'The measured yield was 10 mg kg-1 in the sample.'
    alignment = align_text('The measured yield was 10 mg\nL-1 in the sample.', boxes(old))
    aligned, matched = alignment
    assert matched == 0 and aligned == boxes(old)
    assert all(status != 'exact' and status != 'partial' for status in alignment.details.statuses)


def test_fullwidth_negation_still_detects_operator_change():
    old = 'The condition x ！= 5 holds for every sample.'
    new = 'The condition x = 5 holds for every sample.'
    assert conflict_flags(old, new) == ['digit_conflict']
    anchors = boxes(old)
    alignment = align_text(new, anchors)
    aligned, matched = alignment
    assert matched == 0 and aligned == anchors
    assert alignment.details.candidates == (new,)


def test_candidate_association_uses_text_evidence_not_position():
    anchors = boxes('The value is 10 mg.', 'The value is 20 mg.')

    alignment = align_text('The value is 10 g.\nThe value is 20 g.', anchors)
    assert alignment.details.statuses == ('rejected', 'rejected')
    assert alignment.details.candidates == ('The value is 10 g.', 'The value is 20 g.')

    swapped = align_text('The value is 20 g.\nThe value is 10 g.', anchors)
    assert tuple(swapped) == (anchors, 0)
    assert swapped.details.statuses == ('unmatched', 'unmatched')
    assert swapped.details.candidates == (None, None)

    ambiguous_anchors = boxes('The value is 10 mg.', 'The value is 10 kg.')
    ambiguous = align_text('The value is 10 g.\nThe value is 10 lb.', ambiguous_anchors)
    assert tuple(ambiguous) == (ambiguous_anchors, 0)
    assert ambiguous.details.statuses == ('unmatched', 'unmatched')
    assert ambiguous.details.candidates == (None, None)

    one_source = align_text('The value is 10 g.', ambiguous_anchors)
    assert tuple(one_source) == (ambiguous_anchors, 0)
    assert one_source.details.statuses == ('unmatched', 'unmatched')
    assert one_source.details.candidates == (None, None)

    duplicate_anchors = boxes('The value is 10 mg.', 'The value is 10 mg.')
    duplicate = align_text('The value is 10 g.\nThe value is 10 mg.', duplicate_anchors)
    assert 'The value is 10 g.' not in duplicate.details.candidates
    assert duplicate.details.candidates.count(None) == 1
