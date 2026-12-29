"""Regression coverage for transcriptions without coordinates."""
import pytest

pytest.importorskip('fitz')
from ebkit.conversion.ocr_alignment import align_text


def boxes(*values):
    return [{'text': text, 'box': [15, y, 550, y+21]} for y, text in
            ((30*i, value) for i, value in enumerate(values))]


def test_merge_wrap_markdown_and_duplicate_title():
    raw = boxes('chapter one', 'The river flows', 'across the valley.', 'Chapter One', '春天的故事')
    new, matches = align_text('# Chapter One\nThe river flows across the valley.\n'
                              'Chapter One\n春天的\n故事', raw)
    assert matches == len(raw)
    assert [r['box'] for r in new] == [r['box'] for r in raw]
    assert [r['text'] for r in new] == ['Chapter One','The river flows','across the valley.',
                                        'Chapter One','春天的故事']
    assert raw[0]['text'] == 'chapter one'


@pytest.mark.parametrize(('old','new'), [('3.14','314'), ('12.5%','12.5'), ('-8','8'), ('0','O'),
                                         ('A0B','AOB'), ('第 42 页', '第 43 页'),
                                         ('long reference x+4', 'long reference x-4')])
def test_changes_to_numbers_or_operators_are_not_accepted(old,new):
    anchors = boxes(old)
    assert align_text(new,anchors) == (anchors,0)


def test_recovers_short_latin_word_without_changing_the_isolated_number():
    for text in ('B00k782','Bo0k 782'):
        assert align_text('Book 782',boxes(text)) == (boxes('Book 782'),1)
        assert align_text('Book 783',boxes(text)) == (boxes(text),0)


def test_preserve_unknowns_and_require_close_boxes_for_joined_line():
    raw = boxes('the long riyer valley','Unmatched','three')
    found, count = align_text('The long river valley\nInvented text\nthree',raw)
    assert count == 2 and found[0]['text'] == 'The long river valley' and found[1]==raw[1]
    raw[1]['box'] = [700, 0, 980, 21]
    assert align_text('the long riyer valley Unmatched',raw) == (raw,0)
    for oversized in ('x'*60001, 'line\n'*920):
        assert align_text(oversized,raw) == (raw,0)
