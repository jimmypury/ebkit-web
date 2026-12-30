"""表格对照编辑、网格识别与写回书页。"""
import pytest

pw = pytest.importorskip('playwright.sync_api')
from tests.e2e.test_proof_regions import center, drag, editor


def open_table(page, *, empty=False):
    page.goto(page.url.split('?')[0] + '?page=2')
    page.wait_for_selector('#paper:not([hidden])', state='attached')
    page.uncheck('#autosave')
    if empty:
        page.get_by_text('改用区域图', exact=True).click()
    page.click('.table-open')
    page.wait_for_selector('#te-paper canvas:visible')
    assert page.locator('#table-editor').evaluate('el => el.scrollWidth <= el.clientWidth')


def cell(page, r, c):
    return page.locator(f'#te-sheet td[data-r="{r}"][data-c="{c}"]')


def test_table_editor_draft_and_save(editor):
    page = editor
    open_table(page)
    page.select_option('#te-header', '2')
    line = page.locator('#te-lines [data-axis=x]').first
    x, y = center(line)
    width = page.locator('#te-paper').bounding_box()['width']
    old = float(line.get_attribute('aria-valuenow'))
    drag(page, (x, y), (x + 20, y))
    changed = float(line.get_attribute('aria-valuenow'))
    assert changed == pytest.approx(old + 20000 / width, abs=.1)
    page.click('#te-undo')
    assert float(line.get_attribute('aria-valuenow')) == old
    page.click('#te-redo')
    line.press('ArrowRight')
    assert float(line.get_attribute('aria-valuenow')) == pytest.approx(changed + 1)
    page.keyboard.press('Control+z')
    pw.expect(line).to_be_focused()
    drag(page, center(cell(page, 0, 0)), center(cell(page, 1, 2)))
    page.click('#te-merge')
    first = cell(page, 0, 0)
    assert first.get_attribute('rowspan') == '2' and first.get_attribute('colspan') == '3'
    assert page.locator('#te-sheet tbody tr').nth(1).locator('td').count() == 0
    page.click('#te-split')
    assert cell(page, 1, 2).is_visible()
    page.keyboard.press('Control+z')
    first.press('Enter')
    page.keyboard.insert_text('观测数据')
    assert first.inner_text() == '观测数据'
    page.click('#te-apply')
    page.click('#undo')
    assert page.locator('.table-scroll th').count() == 0
    page.click('#redo')
    with page.expect_response(lambda r: r.request.method == 'PUT' and r.url.endswith('/proof')) as saved:
        page.click('#save')
    assert saved.value.ok, saved.value.text()
    table = next(b for b in saved.value.json()['blocks'] if b['kind'] == 'table')
    assert table['grid']['header_rows'] == 2
    assert table['grid']['x'][1] == pytest.approx(changed, abs=.001)
    assert table['rows'][:2] == [[{'text': '观测数据', 'rowspan': 2, 'colspan': 3}], []]
    page.reload()
    page.click('.table-open')
    assert first.inner_text() == '观测数据'
    for fmt in ('xlsx', 'csv', 'html'):
        page.select_option('#te-format', fmt)
        with page.expect_download() as download:
            page.click('#te-download')
        assert download.value.suggested_filename.endswith('.' + fmt)
        data = download.value.path().read_bytes()
        if fmt == 'xlsx':
            assert data.startswith(b'PK')
        else:
            assert '观测数据' in data.decode('utf-8-sig')


def test_table_phone_create_select_and_recognize(editor):
    page = editor
    page.set_viewport_size({'width': 375, 'height': 810})
    open_table(page, empty=True)
    page.fill('#te-rows', '200')
    page.fill('#te-cols', '60')
    page.tap('#te-empty button')
    pw.expect(page.locator('#te-status')).to_contain_text('5000')
    page.fill('#te-rows', '2')
    page.fill('#te-cols', '2')
    page.tap('#te-empty button')
    page.tap('[data-line=y][data-op=after]')
    page.tap('[data-line=x][data-op=before]')
    assert cell(page, 2, 2).is_visible()
    page.tap('[data-line=y][data-op=remove]')
    page.tap('[data-line=x][data-op=remove]')
    cell(page, 0, 0).tap()
    page.tap('#te-range')
    cell(page, 1, 0).tap()
    page.tap('#te-merge')
    assert cell(page, 0, 0).get_attribute('rowspan') == '2'
    assert page.input_value('#te-header') == '2'
    assert page.locator('#te-header option[value="1"]').is_disabled()
    block = page.evaluate("proofTools.snapshot().blocks.find(b => b.kind === 'table')")
    page.route('**/pages/2/extract', lambda route: route.fulfill(json={'text': '新文字'}))
    with page.expect_request('**/pages/2/extract') as req:
        page.tap('#te-cell-ocr')
    left, top, right, bottom = block['box']
    assert req.value.post_data_json['box'] == pytest.approx([left, top, (left + right) / 2, bottom], abs=.001)
    assert req.value.post_data_json['engine'] == 'rapidocr'
    pw.expect(cell(page, 0, 0)).to_have_text('新文字')
    page.once('dialog', lambda dialog: dialog.dismiss())
    page.tap('#te-detect')
    assert cell(page, 0, 0).inner_text() == '新文字'
    page.route('**/pages/2/table', lambda route: route.fulfill(json={**route.request.post_data_json, 'notes': ['识别完成']}))
    page.once('dialog', lambda dialog: dialog.accept())
    with page.expect_request('**/pages/2/table') as req:
        page.tap('#te-recognize')
    body = req.value.post_data_json
    assert body['action'] == 'recognize' and body['rows'][0][0]['rowspan'] == 2
    assert body['grid']['x'] == [0, 500, 1000]
    pw.expect(page.locator('#te-status')).to_have_text('识别完成')
    page.once('dialog', lambda dialog: dialog.accept())
    page.tap('#te-cancel')
    assert not page.locator('.table-scroll').count()


def test_table_detect_and_stale_block(editor):
    page = editor
    open_table(page, empty=True)
    with page.expect_response('**/pages/2/table', timeout=60000) as detected:
        page.click('#te-detect')
    assert detected.value.ok, detected.value.text()
    assert detected.value.request.post_data_json['action'] == 'detect'
    pw.expect(cell(page, 0, 0)).to_be_visible()
    page.fill('#te-text', '临时文字')
    page.once('dialog', lambda dialog: dialog.accept())
    with page.expect_response('**/pages/2/table', timeout=60000) as recognized:
        page.click('#te-recognize')
    assert recognized.value.ok, recognized.value.text()
    pw.expect(cell(page, 0, 0)).to_have_text('测量次数')
    cell(page, 1, 1).click()
    page.fill('#te-text', '')
    with page.expect_response('**/pages/2/extract', timeout=60000) as extracted:
        page.click('#te-cell-ocr')
    assert extracted.value.ok, extracted.value.text()
    assert extracted.value.json()['engine'] == 'rapidocr'
    assert extracted.value.json()['text'].strip()
    pw.expect(cell(page, 1, 1)).to_have_text(extracted.value.json()['text'])
    page.fill('#te-text', '编辑中的文字')
    page.route('**/proof/table/export', lambda route: route.fulfill(status=400, json={'detail': '无法下载表格'}))
    page.click('#te-download')
    pw.expect(page.locator('#te-status')).to_have_text('无法下载表格')
    page.evaluate('''() => {
      const {page, blocks} = proofTools.snapshot();
      const expected = blocks.find(b => b.kind === 'table');
      proofTools.edit({page, blockId: expected.id, expected, patch: {text: '独立更新'}});
    }''')
    page.click('#te-apply')
    pw.expect(page.locator('#te-status')).to_contain_text('内容已变化')
    assert page.input_value('#te-text') == '编辑中的文字'
    assert page.evaluate("proofTools.snapshot().blocks.find(b => b.kind === 'table').text") == '独立更新'
    page.once('dialog', lambda dialog: dialog.accept())
    page.keyboard.press('Escape')
    pw.expect(page.locator('#table-editor')).to_have_count(0)
