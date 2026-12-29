"""页眉页脚先从原始行识别，再参与重排。"""
from types import SimpleNamespace

import fitz

from ebkit.conversion.layout_model import Detection
from ebkit.conversion.margins import MarginIndex
from ebkit.conversion.outline import SOURCE_PRINTED_TOC, build_outline


def line(text, y, x=60, width=150, size=10):
    return text, size, fitz.Rect(x, y, x + width, y + size)


def collect(pages, predictions=None):
    index = MarginIndex()
    for n, lines in enumerate(pages):
        page = SimpleNamespace(number=n, rect=fitz.Rect(0, 0, 600, 800), rotation_matrix=fitz.Identity)
        index.observe(page, lines, predictions or [], [])
    return index.resolve()


def test_chapter_runs_odd_even_page_number_offsets_and_jitter():
    rows = []
    for n in range(1, 25):
        header = ('Chapter 1  Water' if n <= 8 else 'Chapter 2  Light' if n <= 16 else 'Chapter 3  Earth')
        rows.append([line(header if n % 2 else 'Atlas of nature', 30 + n % 4, 385 if n % 2 else 55),
                     line('A unique paragraph of normal body text.', 148, width=450, size=13),
                     line(f'Page {n+6} of 80', 750, 460 if n % 2 else 45, 90)])
    for n, hits in enumerate(collect(rows), 1):
        assert [h['source'] for h in hits] == ['header', 'page_number']
        assert hits[0]['margin']['hits'] == (4 if n % 2 else 12)
        assert hits[1]['margin']['printed'] == n + 6
        assert all(h['excluded'] for h in hits)


def test_standalone_chinese_roman_arabic_and_decorated_numbering():
    labels = ['i', 'ii', 'Ⅲ', '— １ —', '- 2 -', '3', '第 4 页 / 共 30 页', '5 / 30', 'Page 6 of 30']
    result = collect([[line('body of the page', 120), line(label, 756)] for label in labels])
    assert all(len(items) == 1 and items[0]['source'] == 'page_number' for items in result)
    assert [items[0]['margin']['printed'] for items in result] == [None] * 3 + list(range(1, 7))
    assert all(items[0]['margin']['system'] == 'roman' for items in result[:3])


def test_changing_counters_do_not_turn_chapter_numbers_into_templates():
    pages = [[line(f'Chapter {i}', 46, size=14), line('Some body text', 200, size=13),
              line(f'Field Notes / {i}', 757)] for i in range(1, 6)]
    for i, hits in enumerate(collect(pages), 1):
        assert [h['source'] for h in hits] == ['footer']
        assert hits[0]['margin']['printed'] == i


def test_page_prefix_counter_and_numbered_notes_are_distinct():
    rows = [[line(f'Page {i}', 30), line('Page content in the middle', 325, size=12),
             line(f'{i} Footnote with a repeated source', 755)] for i in range(1,5)]
    for i, hits in enumerate(collect(rows), 1):
        assert [h['source'] for h in hits] == ['page_number']
        assert hits[0]['margin']['printed'] == i


def test_rotated_pages_use_display_coordinates():
    with fitz.open() as doc:
        idx = MarginIndex()
        for n in range(1, 5):
            pg = doc.new_page(width=800, height=600)
            pg.set_rotation(90)
            lines = [line(f'Page {n}', 753), line('Book', 25), line('Page content in the middle', 244)]
            idx.observe(pg, [(t, s, box * pg.derotation_matrix) for t, s, box in lines], [], [])
        for n, items in enumerate(idx.resolve(), 1):
            assert [item['source'] for item in items] == ['header','page_number']
            assert items[-1]['box'].y0 == 753 and items[-1]['margin']['printed'] == n


def test_repeated_notes_captions_list_labels_and_real_title_are_protected():
    pages = [[line('Book', 22, size=26), line('The same body sentence.', 200, size=12),
              line('[1] A short footnote', 730), line('图 1  水位', 748), line(f'{i}.', 770, width=15),
              line('The last line of the page.', 770, x=82, width=360)] for i in range(1, 7)]
    assert not any(collect(pages))
    assert not any(collect([[line('2026', 762), line('Page topic', 106)]]))


def test_sequence_must_stay_at_the_edge_and_near_table_is_preserved():
    table = Detection('table', .9, fitz.Rect(25, 680, 530, 790))
    rows = [[line('Body here', 100), line(str(i), 355), line(str(i), 740)] for i in range(1, 6)]
    assert not any(collect(rows, [table]))


def test_strong_footer_singleton_vs_weak_model_and_ordinary_sentence():
    lines = [line('Body text in the middle', 180, size=13), line('Handbook', 752)]
    assert not any(collect([lines], [Detection('footer', .55, lines[-1][2])]))
    found = collect([lines], [Detection('footer', .93, lines[-1][2])])
    assert found[0][0]['source'] == 'footer'
    assert found[0][0]['confidence'] == .93
    lines[-1] = line('这是一句正文。', 752)
    assert not any(collect([lines], [Detection('footer', .99, lines[-1][2])]))


def test_printed_page_evidence_works_without_epub_footer_text():
    pages = [
        {'text': 'Cover', 'printed': None},
        {'text': 'Contents\nChapter 1 Alpha ..... 1\nChapter 2 Beta ..... 4', 'printed': None},
        {'text': 'Front matter', 'printed': None},
        {'text': 'Chapter 1 Alpha\nAny text.', 'printed': 1},
        {'text': 'Chapter 1 Alpha\nMore text.', 'printed': 2},
        {'text': 'Body', 'printed': 3},
        {'text': 'Chapter 2 Beta\nAny text.', 'printed': 4},
        {'text': 'Chapter 2 Beta\nMore text.', 'printed': 5},
    ]
    toc, source, warnings = build_outline(pages, [])
    assert toc == [[1, 'Chapter 1 Alpha', 4], [1, 'Chapter 2 Beta', 7]]
    assert source == SOURCE_PRINTED_TOC and any('印刷页码' in w for w in warnings)
