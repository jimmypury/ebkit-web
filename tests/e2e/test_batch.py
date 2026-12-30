"""浏览器回归：批量校订一次预览、逐项应用，并经历史入口整批恢复。"""
import os
import socket
import threading
from pathlib import Path

import pytest

pw = pytest.importorskip('playwright.sync_api')
uvicorn = pytest.importorskip('uvicorn')
pytest.importorskip('rapidocr_onnxruntime')
pytest.importorskip('fastapi')
from ebkit.web.server import create_app
from tests.fixtures.illustrated import illustrated_book


@pytest.fixture
def editor(tmp_path, monkeypatch):
    monkeypatch.setenv('EBKIT_LAYOUT_DIR', str(tmp_path / 'models'))
    monkeypatch.setenv('EBKIT_FORMULA_DIR', str(tmp_path / 'models'))
    for key in ('API_KEY', 'API_URL'):
        monkeypatch.delenv(key, raising=False)
    with pw.sync_playwright() as playwright, socket.socket() as sock:
        executable = os.getenv('EBKIT_TEST_CHROMIUM') or playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip('需要 Playwright Chromium 或 EBKIT_TEST_CHROMIUM')
        sock.bind(('127.0.0.1', 0))
        sock.listen()
        host = f'http://127.0.0.1:{sock.getsockname()[1]}'
        app = create_app(tmp_path / 'data', tmp_path / 'empty')
        server = uvicorn.Server(uvicorn.Config(app, log_level='error', ws='none'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            browser = playwright.chromium.launch(executable_path=executable,
                                                 args=['--disable-gpu'])
            page = browser.new_page(viewport={'width': 1340, 'height': 960}, has_touch=True)
            page.set_default_timeout(15000)
            errors = []
            page.on('pageerror', lambda err: errors.append(str(err)))
            page.goto(host)
            page.wait_for_selector('#mode.ready')
            page.set_input_files('#files', illustrated_book(tmp_path)[0])
            page.wait_for_selector('.proof-link', timeout=60000)
            page.goto(host + page.locator('.proof-link').get_attribute('href').split('?')[0] + '?page=1')
            page.wait_for_selector('#paper:not([hidden])')
            base = '/api/jobs/' + page.url.split('/proof/')[1].split('?')[0] + '/proof'
            yield page, host, base
            assert not errors, errors
        finally:
            server.should_exit = True
            thread.join(8)


def test_preview_apply_and_restore_through_history(editor):
    p, host, base = editor
    p.wait_for_selector('#batch-open:not([disabled])')
    # 先把第 1 页标记为已校订，验证批量修改后该页重新进入待校状态。
    p.check('#reviewed')
    p.click('#save')
    p.wait_for_selector("#state:has-text('版本 1')")
    assert p.request.get(host + base).json()['reviewed_pages'] == [1]

    p.click('#batch-open')
    p.wait_for_selector('#batch-dialog[open]')
    assert '草稿版本 1' in p.locator('#batch-scope').inner_text()
    p.fill('#batch-from', '1')
    p.fill('#batch-to', '1')
    p.fill('#batch-find', '河道')
    p.fill('#batch-replace', '河流')
    p.click('#batch-preview')
    p.wait_for_selector('#batch-result:not([hidden])')
    assert p.locator('.batch-item').count() == 3
    assert '命中 3 项' in p.locator('#batch-summary').inner_text()
    assert '图表/表格/公式块' in p.locator('#batch-skipped').inner_text()
    first = p.locator('.batch-item').first
    assert '河道' in first.locator('.batch-before .batch-text').inner_text()
    assert '河流' in first.locator('.batch-after .batch-text').inner_text()
    assert first.locator('.batch-locate').count() == 1
    assert p.locator('#batch-selected-count').inner_text() == '已选 3 / 3 项'

    # 只应用其中一项：同一页其余命中保持不变。
    p.click('#batch-select-none')
    assert p.locator('#batch-apply').is_disabled()
    p.locator('.batch-item input[type=checkbox]').first.check()
    assert p.locator('#batch-selected-count').inner_text() == '已选 1 / 3 项'
    p.click('#batch-apply')
    p.wait_for_selector("#batch-progress:has-text('版本 2')")
    assert '已应用 1 项修改' in p.locator('#batch-progress').inner_text()
    assert '历史' in p.locator('#batch-progress').inner_text()
    assert p.locator('#batch-result').is_hidden()
    p.wait_for_selector("#state:has-text('版本 2')")

    # 错误的正则表达式在面板内提示，不写入草稿。
    p.check('#batch-regex')
    p.fill('#batch-find', '(')
    p.click('#batch-preview')
    p.wait_for_selector('#batch-error:not([hidden])')
    assert '正则表达式' in p.locator('#batch-error').inner_text()
    # 切换操作类型后旧错误清除，标题层级分组与保护选项正确显示。
    p.uncheck('#batch-regex')
    p.wait_for_selector('#batch-error', state='hidden')
    p.select_option('#batch-type', 'heading_level')
    assert p.locator('[data-batch-group="heading_level"]').is_visible()
    assert p.locator('#batch-protect').is_visible()
    assert p.locator('#batch-edited-option').is_hidden()
    p.select_option('#batch-heading-action', 'down')
    p.fill('#batch-from', '1')
    p.fill('#batch-to', '2')
    p.click('#batch-preview')
    p.wait_for_selector('#batch-result:not([hidden])')
    assert p.locator('.batch-item').count() == 2
    p.click('#batch-cancel')
    p.wait_for_selector('#batch-dialog', state='hidden')

    overview = p.request.get(host + base).json()
    assert overview['revision'] == 2 and overview['edited_pages'] == [1]
    assert overview['reviewed_pages'] == []
    page = p.request.get(host + base + '/pages/1').json()
    texts = {block['id']: block['text'] for block in page['blocks']}
    assert texts['p1-b1'].startswith('第一章 河流的形状')  # 仅勾选的标题被改
    assert '河道切开' in texts['p1-b2'] and '河道中央' in texts['p1-b5']
    assert p.locator('#blocks .block textarea').first.input_value().startswith('第一章 河流的形状')

    # 共享历史入口：一次撤回整批，版本继续前进且原书页面恢复。
    p.click('#history-open')
    p.wait_for_selector('#history-dialog[open]')
    p.wait_for_selector('.history-item[data-revision="2"]')
    assert p.locator('.history-item[data-revision="2"] .history-reason').inner_text() == '批量校订'
    p.click('.history-item[data-revision="0"]')
    p.wait_for_selector("#history-diff:has-text('版本 0 与当前版本 2')")
    p.locator('#history-diff button', has_text='恢复整稿').click()
    p.wait_for_selector('.history-confirm:not([hidden])')
    p.click('.history-confirm-yes')
    p.wait_for_selector("#history-status:has-text('已恢复整稿至版本 0')")
    p.wait_for_selector("#history-current:has-text('当前版本 3')")
    p.locator('#history-dialog .dialog-head button').click()
    p.wait_for_selector('#history-dialog', state='hidden')
    p.wait_for_selector("#state:has-text('版本 3')")
    assert p.locator('#blocks .block textarea').first.input_value() == '第一章 河道的形状'
    assert not p.locator('#reviewed').is_checked()

    restored = p.request.get(host + base).json()
    assert restored['revision'] == 3 and restored['edited_pages'] == []
    assert restored['reviewed_pages'] == []
    texts = {block['id']: block['text']
             for block in p.request.get(host + base + '/pages/1').json()['blocks']}
    assert texts['p1-b1'] == '第一章 河道的形状' and '河道切开' in texts['p1-b2']

    # 窄屏下默认面板无需滚动即可看到可用的“生成预览”，且不横向溢出。
    p.set_viewport_size({'width': 390, 'height': 844})
    p.click('#batch-open')
    p.wait_for_selector('#batch-dialog[open]')
    box = p.locator('#batch-dialog').bounding_box()
    assert box and box['width'] <= 390 and box['x'] >= -1
    button = p.locator('#batch-preview').bounding_box()
    assert button and button['y'] + button['height'] <= 844 and button['x'] >= 0
    assert p.locator('#batch-preview').is_enabled()
    assert p.locator('.batch-details').get_attribute('open') is None
    assert '预览令牌' not in p.locator('#batch-dialog').inner_text()
    assert p.evaluate(
        "document.querySelector('#batch-dialog').scrollWidth <= document.querySelector('#batch-dialog').clientWidth + 1")
    p.click('#batch-cancel')
