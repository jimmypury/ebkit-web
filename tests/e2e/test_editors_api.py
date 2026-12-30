"""Exercise isolated workers, downloads and versioned saves on an ephemeral two-page book."""
from __future__ import annotations

import csv
import io
from copy import deepcopy
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import fitz
import pytest

from ebkit.web.editor_api import selected_pages
from tests.e2e.test_proof import desk, page_data, wait_done  # noqa: F401


def cell(text, rows=1, cols=1):
    return dict(text=text, rowspan=rows, colspan=cols)


def sample():
    return dict(grid=dict(x=[0, 300, 650, 1000], y=[0, 190, 620, 1000], header_rows=1),
                rows=[[cell('区间'), cell('原始记录', cols=2)],
                      [cell('合并跨行', rows=2), cell('=1+2'), cell('00123')],
                      [cell('文本\n<内容>'), cell('10 毫克')]])


def test_range_selection():
    assert selected_pages({'scope': 'current', 'page': 2}, 3) == [2]
    assert selected_pages({'scope': 'range', 'pages': '3，1-2'}, 3) == [1, 2, 3]
    assert selected_pages({'scope': 'odd'}, 3) == [1, 3]
    assert selected_pages({'scope': 'even'}, 3) == [2]
    assert selected_pages({'scope': 'all'}, 3) == [1, 2, 3]
    for data in ({'scope': 'range', 'pages': ''}, {'scope': 'unknown'}, {'scope': 'even'}):
        with pytest.raises(ValueError):
            selected_pages(data, 1)


def test_continued_tables_keep_all_page_anchors(tmp_path):
    from ebkit.conversion.epub import write_epub
    from ebkit.conversion.pipeline import _verify_epub
    from ebkit.conversion.proof import _join_tables

    pages = [{'text': '', 'blocks': [dict(kind='table', continue_table=n > 1, **sample())]}
             for n in range(1, 5)]
    pages[-1]['blocks'][0]['rows'] = [[cell('不同列数')]]
    warnings = []
    assert _join_tables(pages, warnings) == [2, 3]
    assert len(warnings) == 1 and '列数不同' in warnings[0]
    path = tmp_path / 'tables.epub'
    toc = [[1, f'测试章节{n}', n] for n in range(1, 5)]
    write_epub(path, title='Sample', author='', pages=pages, toc=toc, language='zh')
    _verify_epub(path, 4, toc)
    with ZipFile(path) as package:
        tables = [table for name in package.namelist() if name.startswith('OEBPS/text/')
                  for table in ET.fromstring(package.read(name)).findall('.//{*}table')]
    assert len(tables) == 2 and len(tables[0].findall('.//{*}tr')) == 9
    assert [marker.get('id') for marker in tables[0].findall('.//{*}span')] == ['page-0002', 'page-0003']


def test_scan_grid_hidden_text_uses_cell_positions():
    from ebkit.conversion.pdf_text import raster_hash, rebuild_hidden_text
    from tests.integration.test_pdf_text import _image_png

    with fitz.open() as book:
        page = book.new_page(width=400, height=600)
        page.insert_image(page.rect, stream=_image_png(plain=True))
        page.insert_text((100, 150), 'old-hidden', render_mode=3)
        before = raster_hash(page)
        item = dict(sample(), kind='table', box=[100, 100, 900, 900], excluded=False)
        status = rebuild_hidden_text(book, page, [item], {})
        assert status['status'] == 'rebuilt' and raster_hash(page) == before
        assert 'old-hidden' not in page.get_text()
        assert page.search_for('00123')[0].x0 > 240
        assert page.search_for('毫克')[0].y0 > 350


def test_grid_roundtrip_and_downloads(desk):
    from openpyxl import load_workbook

    client, base, _ = desk
    page = page_data(client, base, 2)
    target = next(block for block in page['blocks'] if block['kind'] == 'table')
    url = base + '/pages/2/table'
    detect = client.post(url, json={'action': 'detect', 'box': target['box']})
    assert detect.status_code == 200, detect.text
    auto = detect.json()
    assert len(auto['grid']['x']) == 4 and len(auto['rows']) == 4
    reread = client.post(url, json=dict(action='recognize', box=target['box'],
                                        rows=auto['rows'], grid=auto['grid']))
    assert reread.status_code == 200, reread.text
    assert reread.json()['rows'][1][1]['text'].strip() == '12'
    assert client.get(base).json()['revision'] == 0
    target.update(sample())
    malformed = deepcopy(page)
    next(b for b in malformed['blocks'] if b['kind'] == 'table')['rows'][0][0]['colspan'] = 3
    assert client.put(base, json=malformed).status_code == 400
    saved = client.put(base, json=page)
    assert saved.status_code == 200, saved.text
    block = next(b for b in page_data(client, base, 2)['blocks'] if b['id'] == target['id'])
    assert block['grid'] == target['grid'] and block['rows'] == target['rows']
    download = base + '/table/export'
    assert client.post(download, json={'format': 'xlsx', 'rows': [], 'grid': {}}).status_code == 400
    excel = client.post(download, json=dict(sample(), format='xlsx'))
    assert excel.status_code == 200 and 'attachment' in excel.headers['content-disposition']
    sheet = load_workbook(io.BytesIO(excel.content)).active
    assert sheet['C2'].value == '00123' and sheet['B2'].data_type == 's' and sheet['B2'].value == '=1+2'
    assert 'A2:A3' in sheet.merged_cells and 'B1:C1' in sheet.merged_cells
    assert sheet['C3'].value == '10 毫克' and sheet['A1'].font.bold
    html = client.post(download, json=dict(sample(), format='html')).text
    assert '<th ' in html and '&lt;内容&gt;' in html and 'rowspan="2"' in html
    response = client.post(download, json=dict(sample(), format='csv'))
    matrix = list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))
    assert matrix[1] == ['合并跨行', "'=1+2", '00123'] and matrix[2][0] == ''
    assert client.post(base + '/export', json={'revision': 1}).status_code == 202
    wait_done(client, base + '/export')
    with ZipFile(io.BytesIO(client.get(base + '/exports/1/epub').content)) as package:
        tables = [table for name in package.namelist() if name.startswith('OEBPS/text/')
                  for table in ET.fromstring(package.read(name)).findall('.//{*}table')]
        assert any(t.find('.//{*}th[@colspan="2"]').text == '原始记录' for t in tables
                   if t.find('.//{*}th[@colspan="2"]') is not None)
    assert client.post(base + '/reset', json={'revision': 1, 'page': 2}).status_code == 200
    assert client.post(base + '/history/restore', json={'revision': 2, 'page': 2, 'target': 1}).status_code == 200
    assert next(b for b in page_data(client, base, 2)['blocks'] if b['id'] == target['id']) == block


def test_preprocess_split_replay_and_original_isolation(desk):
    client, base, folder = desk
    source = folder / 'output' / 'book.pdf'
    original = source.read_bytes()
    page = page_data(client, base)
    page['blocks'][0]['text'] = 'Only in draft'
    assert client.put(base, json=page).status_code == 200
    preview = base + '/pages/1/preprocess'
    options = dict(split='ltr', edge=1200, grayscale=True)
    result = client.post(preview, json={'options': options})
    assert result.status_code == 200, result.text
    assert len(result.json()['images']) == 2
    assert client.post(preview, json={'options': {'crop': [100, 0, 0, 0]}}).status_code == 400
    assert client.get(base).json()['revision'] == 1
    # Even when the workbench selects remote OCR, a derivative must stay local.
    cfg = dict(ocr={'engine': 'remote'}, vision={'api_url': 'http://127.0.0.1:1', 'model': 'unused'})
    update = client.put('/api/settings', json=cfg)
    assert update.status_code == 200, update.text
    client.headers['X-Ebkit-Settings'] = update.json()['revision']
    body = dict(page=1, options=options, scope='current', revision=0)
    assert client.post(base + '/preprocess', json=body).status_code == 409
    body['revision'] = 1
    assert client.post(base + '/preprocess', json=dict(body, options={'edge': -1})).status_code == 400
    result = client.post(base + '/preprocess', json=body)
    assert result.status_code == 202, result.text
    child = '/api/jobs/' + result.json()['id']
    assert result.json()['local_reflow'] is True
    wait_done(client, child)
    assert source.read_bytes() == original and page_data(client, base)['blocks'][0]['text'] == 'Only in draft'
    report = client.get(child + '/download/report').json()
    assert report['preprocessing']['page_map'] == {'1': [1, 2], '2': [3]}
    assert report['vision_calls'] == report['decision_calls'] == 0
    assert report['pages'] == 3 and report['outline'][-1][2] == 3
    assert client.get(child + '/proof').json()['revision'] == 0
    with fitz.open(stream=client.get(child + '/download/pdf').content, filetype='pdf') as pdf:
        assert '平均流速' in pdf[2].get_text()
    second = client.post(child + '/incremental', json={'pages': ''})
    assert second.status_code == 202, second.text
    task = wait_done(client, '/api/jobs/' + second.json()['id'])
    assert task['report']['pages'] == 3 and task['report']['vision_calls'] == 0
    assert task['report']['checkpoints']['reused']['ocr'] >= 2
