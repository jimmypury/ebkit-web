"""结构化表格网格校验、本地检测、合并还原与按格填字的合成回归。"""
import fitz
import pytest

from ebkit.conversion import table_grid
from ebkit.conversion.table_grid import analyze, validate_table

pytest.importorskip('cv2')
pytest.importorskip('numpy')


def _chinese(error):
    assert any('\u4e00' <= char <= '\u9fff' for char in str(error))


def _box(rect, width=400, height=600):
    return [round(rect[0] / width * 1000, 4), round(rect[1] / height * 1000, 4),
            round(rect[2] / width * 1000, 4), round(rect[3] / height * 1000, 4)]


def _save(doc, folder):
    doc.save(folder / 'book.pdf')
    doc.close()


def _write_page(folder, build, width=400, height=600):
    doc = fitz.open()
    page = doc.new_page(width=width, height=height)
    build(page)
    _save(doc, folder)


def _draw_grid(page, rect, columns, rows, width=1):
    x0, y0, x1, y1 = rect
    xs = [x0 + (x1 - x0) * i / columns for i in range(columns + 1)]
    ys = [y0 + (y1 - y0) * i / rows for i in range(rows + 1)]
    for x in xs:
        page.draw_line((x, y0), (x, y1), color=(0, 0, 0), width=width)
    for y in ys:
        page.draw_line((x0, y), (x1, y), color=(0, 0, 0), width=width)
    return xs, ys


def _error(call, *args, **kwargs):
    with pytest.raises(ValueError) as caught:
        call(*args, **kwargs)
    _chinese(caught.value)
    return caught.value


def test_validate_canonicalizes_defaults_and_compact_spans():
    rows = [[{'text': 'A'}, {'text': 'B', 'rowspan': 2}], [{'text': 'C'}]]
    grid = {'x': [0, 500.00004, 1000], 'y': [0, 333.33333, 1000], 'header_rows': 0}
    result = validate_table(rows, grid)
    assert result['grid'] == {'x': [0, 500, 1000],
                              'y': [0, 333.3333, 1000], 'header_rows': 0}
    assert result['rows'][0] == [
        {'text': 'A', 'rowspan': 1, 'colspan': 1},
        {'text': 'B', 'rowspan': 2, 'colspan': 1},
    ]
    assert result['rows'][1] == [{'text': 'C', 'rowspan': 1, 'colspan': 1}]

    covered = validate_table([[{'text': 'tall', 'rowspan': 2}], []],
                             {'x': [0, 1000], 'y': [0, 500, 1000], 'header_rows': 0})
    assert covered['rows'][1] == []
    assert covered['rows'][0][0]['rowspan'] == 2


@pytest.mark.parametrize('cell', [
    {'text': 'a', 'bold': True},
    {'text': 5},
    {'text': 'x' * 5001},
    {'text': 'bad\x00'},
    {'text': 'bad\ufffe'},
    {'text': 'bad\ud800'},
    {'rowspan': 0},
    {'rowspan': -1},
    {'rowspan': True},
    {'rowspan': 1.0},
    {'colspan': 0},
    {'colspan': False},
    ['not', 'a', 'cell'],
])
def test_validate_rejects_invalid_cells(cell):
    error = _error(validate_table, [[cell]],
                   {'x': [0, 1000], 'y': [0, 1000], 'header_rows': 0})
    assert '单元格' in str(error)


@pytest.mark.parametrize('grid', [
    {'x': [1, 1000], 'y': [0, 1000], 'header_rows': 0},
    {'x': [0, 999], 'y': [0, 1000], 'header_rows': 0},
    {'x': [0, 500, 500, 1000], 'y': [0, 1000], 'header_rows': 0},
    {'x': [0, 500.00001, 500.00002, 1000], 'y': [0, 1000], 'header_rows': 0},
    {'x': [0, 1001], 'y': [0, 1000], 'header_rows': 0},
    {'x': [0, float('nan'), 1000], 'y': [0, 1000], 'header_rows': 0},
    {'x': [0, float('inf'), 1000], 'y': [0, 1000], 'header_rows': 0},
    {'x': [0, 10 ** 1000, 1000], 'y': [0, 1000], 'header_rows': 0},
    {'x': [0, 500, 1000], 'y': [0, 1000]},
    {'x': [0, 500, 1000], 'y': [0, 1000], 'header_rows': 0, 'unit': 'px'},
    {'x': [0, 500, 1000], 'y': [0, 1000], 'header_rows': True},
    {'x': [0, 500, 1000], 'y': [0, 1000], 'header_rows': -1},
    {'x': [0, 500, 1000], 'y': [0, 1000], 'header_rows': 2},
    {'x': [0], 'y': [0, 1000], 'header_rows': 0},
    {'x': [0, 500, 1000], 'y': 'lines', 'header_rows': 0},
    None,
])
def test_validate_rejects_invalid_grid(grid):
    _error(validate_table, [[{'text': 'a'}, {'text': 'b'}]], grid)


def test_validate_rejects_holes_overlaps_bounds_and_header_splits():
    grid = {'x': [0, 500, 1000], 'y': [0, 500, 1000], 'header_rows': 0}
    _error(validate_table, [[{'text': 'a'}], [{'text': 'b'}, {'text': 'c'}]], grid)
    _error(validate_table, [[{'text': 'a'}, {'text': 'b'}, {'text': 'c'}],
                            [{'text': 'd'}, {'text': 'e'}]], grid)
    _error(validate_table, [[{'text': 'a'}, {'text': 'b'}]], grid)

    wide = {'x': [0, 333.3333, 666.6667, 1000], 'y': [0, 500, 1000], 'header_rows': 0}
    overlap = [[{'text': 'a', 'rowspan': 2}, {'text': 'b'}, {'text': 'c', 'rowspan': 2}],
               [{'text': 'd', 'colspan': 2}]]
    _error(validate_table, overlap, wide)
    _error(validate_table, [[{'text': 'a', 'rowspan': 3}, {'text': 'b'}], []], grid)

    crossing = [[{'text': 'a', 'rowspan': 2}], []]
    _error(validate_table, crossing, {'x': [0, 1000], 'y': [0, 500, 1000],
                                      'header_rows': 1})
    assert validate_table(crossing, {'x': [0, 1000], 'y': [0, 500, 1000],
                                     'header_rows': 0})['grid']['header_rows'] == 0
    assert validate_table(crossing, {'x': [0, 1000], 'y': [0, 500, 1000],
                                     'header_rows': 2})['grid']['header_rows'] == 2


def test_validate_rejects_row_column_and_slot_limits():
    too_many_cols = {'x': [round(i * 1000 / 61, 4) for i in range(62)],
                     'y': [0, 1000], 'header_rows': 0}
    _error(validate_table, [[]], too_many_cols)
    too_many_rows = {'x': [0, 1000],
                     'y': [round(i * 1000 / 201, 4) for i in range(202)],
                     'header_rows': 0}
    _error(validate_table, [[] for _ in range(201)], too_many_rows)
    too_many_slots = {'x': [round(i * 1000 / 60, 4) for i in range(61)],
                      'y': [round(i * 1000 / 84, 4) for i in range(85)],
                      'header_rows': 0}
    _error(validate_table, [[] for _ in range(84)], too_many_slots)


def test_analyze_rejects_invalid_requests(tmp_path):
    _write_page(tmp_path, lambda page: page.insert_text((40, 60), 'body', fontsize=12))
    base = {'action': 'detect', 'box': [0, 0, 1000, 1000]}
    for body in [
        {'action': 'modify', 'box': [0, 0, 1000, 1000]},
        {'action': 'detect', 'box': [0, 0, 1000]},
        {'action': 'detect', 'box': [-1, 0, 1000, 1000]},
        {'action': 'detect', 'box': [500, 0, 100, 1000]},
        {'action': 'detect', 'box': [0, 0, float('nan'), 1000]},
        {'action': 'detect', 'box': [0, 0, float('inf'), 1000]},
        {'action': 'detect', 'box': [0, 0, 10 ** 1000, 1000]},
        {'action': 'recognize', 'box': [0, 0, 1000, 1000]},
    ]:
        _error(analyze, tmp_path, 1, body)
    for n in (0, 2, True):
        _error(analyze, tmp_path, n, base)
    _error(analyze, tmp_path / 'missing', 1, base)


def test_detect_and_recognize_bordered_table(tmp_path):
    def build(page):
        xs, ys = _draw_grid(page, (80, 100, 380, 300), 3, 3)
        for r in range(3):
            for c in range(3):
                page.insert_text((xs[c] + 6, ys[r] + 18), f'R{r}C{c}', fontsize=10)

    _write_page(tmp_path, build)
    box = _box((80, 100, 380, 300))
    detected = analyze(tmp_path, 1, {'action': 'detect', 'box': box})
    grid = detected['grid']
    assert grid['header_rows'] == 1
    assert grid['x'] == pytest.approx([0, 1000 / 3, 2000 / 3, 1000], abs=1.0)
    assert grid['y'] == pytest.approx([0, 1000 / 3, 2000 / 3, 1000], abs=1.0)
    assert [[cell['text'] for cell in row] for row in detected['rows']] == [
        ['R0C0', 'R0C1', 'R0C2'],
        ['R1C0', 'R1C1', 'R1C2'],
        ['R2C0', 'R2C1', 'R2C2'],
    ]
    assert all(cell['rowspan'] == cell['colspan'] == 1
               for row in detected['rows'] for cell in row)
    assert detected['notes'] == []

    rows = [[dict(cell) for cell in row] for row in detected['rows']]
    rows[0][0]['text'] = 'draft'
    recognized = analyze(tmp_path, 1, {'action': 'recognize', 'box': box,
                                       'rows': rows, 'grid': grid})
    assert recognized['rows'][0][0]['text'] == 'R0C0'
    assert recognized['grid'] == grid
    assert recognized['notes'] == []


def test_recognize_preserves_existing_text_when_original_cell_is_empty(tmp_path):
    def build(page):
        xs, ys = _draw_grid(page, (80, 100, 380, 300), 2, 2)
        page.insert_text((xs[0] + 6, ys[0] + 20), 'Top-left', fontsize=10)
        page.insert_text((xs[1] + 6, ys[1] + 20), 'Bottom-right', fontsize=10)

    _write_page(tmp_path, build)
    grid = {'x': [0, 500, 1000], 'y': [0, 500, 1000], 'header_rows': 1}
    rows = [[{'text': 'manual-a'}, {'text': 'manual-b'}],
            [{'text': 'manual-c'}, {'text': 'manual-d'}]]
    result = analyze(tmp_path, 1, {'action': 'recognize', 'box': _box((80, 100, 380, 300)),
                                   'rows': rows, 'grid': grid})
    assert [[cell['text'] for cell in row] for row in result['rows']] == [
        ['Top-left', 'manual-b'],
        ['manual-c', 'Bottom-right'],
    ]
    assert any('保留已有内容' in note for note in result['notes'])
    assert result['grid'] == grid


def test_ocr_detects_scanned_table_and_fills_cells(tmp_path, monkeypatch):
    _write_page(tmp_path, lambda page: _draw_grid(page, (80, 100, 380, 300), 2, 2))
    box = _box((80, 100, 380, 300))
    calls = []

    def fake_ocr(image, width, height):
        calls.append((width, height))
        return [
            {'text': 'AB', 'box': [180, 200, 820, 300], 'confidence': 0.99,
             'characters': [
                 {'text': 'A', 'box': [200, 220, 280, 280], 'confidence': 0.99},
                 {'text': 'B', 'box': [720, 220, 800, 280], 'confidence': 0.99}]},
            {'text': 'C1', 'box': [200, 720, 300, 780], 'confidence': 0.99},
            {'text': 'D1', 'box': [700, 720, 800, 780], 'confidence': 0.99},
        ]

    monkeypatch.setattr(table_grid, '_local_ocr', fake_ocr)
    detected = analyze(tmp_path, 1, {'action': 'detect', 'box': box})
    assert [[cell['text'] for cell in row] for row in detected['rows']] == [
        ['A', 'B'], ['C1', 'D1']]
    assert detected['grid']['header_rows'] == 1
    assert any('RapidOCR' in note for note in detected['notes'])
    assert len(calls) == 1

    def partial_ocr(image, width, height):
        return [{'text': 'A', 'box': [200, 220, 300, 280], 'confidence': 0.99},
                {'text': 'B', 'box': [700, 220, 800, 280], 'confidence': 0.99},
                {'text': 'C', 'box': [200, 720, 300, 780], 'confidence': 0.99}]

    monkeypatch.setattr(table_grid, '_local_ocr', partial_ocr)
    rows = [[{'text': 'old-a'}, {'text': 'old-b'}],
            [{'text': 'old-c'}, {'text': 'manual-d'}]]
    grid = {'x': [0, 500, 1000], 'y': [0, 500, 1000], 'header_rows': 1}
    result = analyze(tmp_path, 1, {'action': 'recognize', 'box': box,
                                   'rows': rows, 'grid': grid})
    assert [[cell['text'] for cell in row] for row in result['rows']] == [
        ['A', 'B'], ['C', 'manual-d']]
    assert any('保留已有内容' in note for note in result['notes'])


def test_missing_ocr_keeps_structure_and_manual_text(tmp_path, monkeypatch):
    _write_page(tmp_path, lambda page: _draw_grid(page, (80, 100, 380, 300), 2, 2))
    box = _box((80, 100, 380, 300))

    def unavailable(*args, **kwargs):
        raise ImportError('rapidocr is not installed')

    monkeypatch.setattr(table_grid, '_local_ocr', unavailable)
    detected = analyze(tmp_path, 1, {'action': 'detect', 'box': box})
    assert [[cell['text'] for cell in row] for row in detected['rows']] == [['', ''], ['', '']]
    assert detected['grid']['x'] == pytest.approx([0, 500, 1000], abs=1.0)
    assert any('OCR 不可用' in note for note in detected['notes'])

    grid = {'x': [0, 500, 1000], 'y': [0, 500, 1000], 'header_rows': 1}
    rows = [[{'text': 'manual-a'}, {'text': 'manual-b'}],
            [{'text': 'manual-c'}, {'text': 'manual-d'}]]
    result = analyze(tmp_path, 1, {'action': 'recognize', 'box': box,
                                   'rows': rows, 'grid': grid})
    assert [[cell['text'] for cell in row] for row in result['rows']] == [
        ['manual-a', 'manual-b'], ['manual-c', 'manual-d']]
    assert any('保留原有文字' in note for note in result['notes'])


def test_detect_uses_text_positions_for_three_line_table(tmp_path):
    def build(page):
        for y in (100, 140, 280):
            page.draw_line((60, y), (360, y), color=(0, 0, 0), width=1)
        texts = [['Name', 'Age', 'City'], ['Alice', '30', 'NY'], ['Bob', '25', 'LA']]
        for r, row in enumerate(texts):
            for c, text in enumerate(row):
                page.insert_text((70 + 110 * c, 120 if r == 0 else 160 + 35 * r), text,
                                 fontsize=10)

    _write_page(tmp_path, build)
    result = analyze(tmp_path, 1, {'action': 'detect', 'box': _box((60, 100, 360, 280))})
    assert [[cell['text'] for cell in row] for row in result['rows']] == [
        ['Name', 'Age', 'City'], ['Alice', '30', 'NY'], ['Bob', '25', 'LA']]
    assert len(result['grid']['x']) == 4 and len(result['grid']['y']) == 4
    assert result['grid']['header_rows'] == 1
    assert any('文字位置' in note for note in result['notes'])


def test_detect_does_not_invent_structure_without_rules(tmp_path):
    def build(page):
        page.insert_text((50, 100), 'This is just body text.', fontsize=11)
        page.insert_text((50, 125), 'It has no table rules at all.', fontsize=11)
        page.insert_text((50, 150), 'Return a clear warning instead.', fontsize=11)

    _write_page(tmp_path, build)
    _error(analyze, tmp_path, 1, {'action': 'detect', 'box': _box((40, 80, 360, 170))})


def test_detect_colspan_header(tmp_path):
    def build(page):
        x0, y0, x1, y1 = 80, 100, 380, 300
        middle_x, middle_y = 230, 200
        page.draw_line((x0, y0), (x1, y0), color=(0, 0, 0), width=1)
        page.draw_line((x0, y1), (x1, y1), color=(0, 0, 0), width=1)
        page.draw_line((x0, middle_y), (x1, middle_y), color=(0, 0, 0), width=1)
        page.draw_line((x0, y0), (x0, y1), color=(0, 0, 0), width=1)
        page.draw_line((x1, y0), (x1, y1), color=(0, 0, 0), width=1)
        page.draw_line((middle_x, middle_y), (middle_x, y1), color=(0, 0, 0), width=1)
        page.insert_text((150, 130), 'Header', fontsize=10)
        page.insert_text((90, 230), 'L', fontsize=10)
        page.insert_text((240, 230), 'R', fontsize=10)

    _write_page(tmp_path, build)
    result = analyze(tmp_path, 1, {'action': 'detect', 'box': _box((80, 100, 380, 300))})
    assert result['grid'] == {'x': [0, 500, 1000], 'y': [0, 500, 1000], 'header_rows': 1}
    assert result['rows'][0] == [{'text': 'Header', 'rowspan': 1, 'colspan': 2}]
    assert [[cell['text'] for cell in row] for row in result['rows'][1:]] == [['L', 'R']]
    assert result['notes'] == []


def test_detect_rowspan_body(tmp_path):
    def build(page):
        x0, y0, x1, y1 = 80, 100, 380, 340
        middle_x, middle_y = 230, 260
        page.draw_line((x0, y0), (x1, y0), color=(0, 0, 0), width=1)
        page.draw_line((x0, 180), (x1, 180), color=(0, 0, 0), width=1)
        page.draw_line((x0, y1), (x1, y1), color=(0, 0, 0), width=1)
        page.draw_line((middle_x, middle_y), (x1, middle_y), color=(0, 0, 0), width=1)
        page.draw_line((x0, y0), (x0, y1), color=(0, 0, 0), width=1)
        page.draw_line((x1, y0), (x1, y1), color=(0, 0, 0), width=1)
        page.draw_line((middle_x, y0), (middle_x, y1), color=(0, 0, 0), width=1)
        for x, y, text in [(90, 130, 'A'), (240, 130, 'B'), (90, 220, 'C'),
                           (240, 220, 'D'), (240, 300, 'E')]:
            page.insert_text((x, y), text, fontsize=10)

    _write_page(tmp_path, build)
    result = analyze(tmp_path, 1, {'action': 'detect', 'box': _box((80, 100, 380, 340))})
    assert result['grid']['header_rows'] == 1
    assert result['grid']['y'] == pytest.approx([0, 1000 / 3, 2000 / 3, 1000], abs=1.0)
    assert result['rows'][1][0] == {'text': 'C', 'rowspan': 2, 'colspan': 1}
    assert result['rows'][2] == [{'text': 'E', 'rowspan': 1, 'colspan': 1}]
    assert result['notes'] == []


def test_rotated_page_uses_display_coordinates(tmp_path):
    holder = {}

    def build(page):
        xs, ys = _draw_grid(page, (80, 100, 380, 300), 2, 2)
        for r in range(2):
            for c in range(2):
                page.insert_text((xs[c] + 6, ys[r] + 20), f'R{r}C{c}', fontsize=10)
        page.set_rotation(90)
        display = fitz.Rect(80, 100, 380, 300) * page.rotation_matrix
        holder['box'] = _box((display.x0, display.y0, display.x1, display.y1),
                             page.rect.width, page.rect.height)

    _write_page(tmp_path, build)
    detected = analyze(tmp_path, 1, {'action': 'detect', 'box': holder['box']})
    assert detected['grid']['x'] == pytest.approx([0, 500, 1000], abs=1.0)
    assert detected['grid']['y'] == pytest.approx([0, 500, 1000], abs=1.0)
    assert [[cell['text'] for cell in row] for row in detected['rows']] == [
        ['R1C0', 'R0C0'], ['R1C1', 'R0C1']]

    grid = {'x': [0, 500, 1000], 'y': [0, 500, 1000], 'header_rows': 1}
    rows = [[{'text': 'draft'}, {'text': 'draft'}],
            [{'text': 'draft'}, {'text': 'draft'}]]
    recognized = analyze(tmp_path, 1, {'action': 'recognize', 'box': holder['box'],
                                       'rows': rows, 'grid': grid})
    assert [[cell['text'] for cell in row] for row in recognized['rows']] == [
        ['R1C0', 'R0C0'], ['R1C1', 'R0C1']]


def test_recognize_large_grid_reads_page_text_once(tmp_path, monkeypatch):
    rows_n, cols_n = 80, 60
    rect = (40, 80, 360, 560)

    def build(page):
        _draw_grid(page, rect, cols_n, rows_n, width=0.3)
        page.insert_text((40.6, 83), 'A', fontsize=3)

    _write_page(tmp_path, build)
    calls = []
    original = fitz.Page.get_text

    def counted(self, *args, **kwargs):
        calls.append(args[0] if args else None)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(fitz.Page, 'get_text', counted)
    monkeypatch.setattr(table_grid, '_local_ocr', lambda *args: pytest.fail('原生文字不需要 OCR'))
    grid = {'x': [round(i * 1000 / cols_n, 4) for i in range(cols_n + 1)],
            'y': [round(i * 1000 / rows_n, 4) for i in range(rows_n + 1)],
            'header_rows': 0}
    rows = [[{'text': ''} for _ in range(cols_n)] for _ in range(rows_n)]
    result = analyze(tmp_path, 1, {'action': 'recognize', 'box': _box(rect),
                                   'rows': rows, 'grid': grid})
    assert calls == ['rawdict']
    assert len(result['rows']) == rows_n and len(result['grid']['x']) == cols_n + 1
    assert result['rows'][0][0]['text'] == 'A'
    assert result['notes'] == []


def test_detect_dense_grid_rows(tmp_path, monkeypatch):
    rows_n, cols_n = 200, 10
    rect = (40, 80, 360, 560)
    monkeypatch.setattr(table_grid, '_local_ocr', lambda *args: [])
    _write_page(tmp_path, lambda page: _draw_grid(page, rect, cols_n, rows_n, width=0.3))
    result = analyze(tmp_path, 1, {'action': 'detect', 'box': _box(rect)})
    assert len(result['rows']) == rows_n
    assert len(result['grid']['y']) == rows_n + 1
    assert len(result['grid']['x']) == cols_n + 1
    assert result['rows'][-1][-1]['rowspan'] == 1
