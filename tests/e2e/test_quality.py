"""质量检查中心的浏览器回归：真实校订器、保存确认、筛选、定位、下载与窄屏。"""
from __future__ import annotations

import json
import os
import socket
import threading
from pathlib import Path

import fitz
import pytest

pw = pytest.importorskip('playwright.sync_api')
uvicorn = pytest.importorskip('uvicorn')
pytest.importorskip('fastapi')
from ebkit.web.server import create_app

IDENT = 'e' * 32


def blk(ident, kind='paragraph', text='', box=(40, 100, 900, 140), source='pdf'):
    return {'id': ident, 'kind': kind, 'text': text, 'box': list(box), 'level': 1,
            'excluded': False, 'break_before': False, 'source': source, 'confidence': None}


def write_job(home: Path):
    folder = home / 'jobs' / IDENT
    (folder / 'output' / 'semantic').mkdir(parents=True)
    (folder / 'proof').mkdir(parents=True)
    summary = {'pages': 3, 'ocr_pages': 1, 'bookmarks': 3, 'warnings': [], 'vision_calls': 0,
               'decision_calls': 0, 'outline_source': '已有书签', 'text_pages': 3}
    job = {'id': IDENT, 'name': '河流笔记.pdf', 'status': 'done', 'stage': '转换完成',
           'created_at': '2026-01-01T00:00:00+00:00', 'progress': 100, 'report': summary}
    (folder / 'job.json').write_text(json.dumps(job, ensure_ascii=False), 'utf-8')
    report = {
        'pages': 3, 'title': '河流笔记', 'author': '',
        'outline': [[1, '第一章 河流', 1], [1, '第二章 检查', 2], [1, '第三章 结尾', 3]],
        'outline_source': '已有书签', 'bookmarks': 3,
        'warnings': ['第 2 页原有文字疑似乱码，PDF 中仍可能保留原乱码。'],
        'ocr_summary': {
            'engine': 'hybrid', 'fallback': False, 'attempted': 1,
            'used': {'rapidocr': 1, 'deepseek-ocr-2': 1}, 'fallback_pages': [], 'cached_pages': [],
            'low_confidence_threshold': 0.8, 'low_confidence_pages': [2], 'suspicious_pages': [],
            'upgraded_pages': [2], 'uncertain_pages': [],
            'hybrid': {'policy': 1, 'specialist': 'deepseek-ocr-2', 'upgraded_pages': [2],
                       'reviewed_pages': [], 'skipped_pages': [1, 3], 'no_specialist_pages': [],
                       'disabled_pages': [], 'fallback_pages': [], 'low_confidence_pages': [2],
                       'suspicious_pages': [], 'uncertain_pages': []},
        },
        'ocr_details': [
            {'page': 1, 'requested': 'hybrid', 'engine': 'rapidocr', 'attempted': True, 'fallback': False,
             'matched_lines': 0, 'lines': 3, 'low_confidence': 0, 'min_confidence': 0.94, 'suspicious': 0,
             'hybrid_outcome': 'skipped', 'reason': '高置信度，无需升级'},
            {'page': 2, 'requested': 'hybrid', 'engine': 'deepseek-ocr-2', 'attempted': True, 'fallback': False,
             'matched_lines': 2, 'anchor_lines': 2, 'lines': 2, 'low_confidence': 1, 'min_confidence': 0.52,
             'suspicious': 0, 'hybrid_outcome': 'upgraded', 'specialist': 'deepseek-ocr-2', 'upgraded': True,
             'upgrade_reasons': ['low_confidence'], 'uncertain': 0, 'reason': '低置信度行升级专用模型'},
            {'page': 3, 'requested': 'hybrid', 'engine': 'rapidocr', 'attempted': True, 'fallback': False,
             'matched_lines': 0, 'lines': 1, 'low_confidence': 0, 'min_confidence': 0.95, 'suspicious': 0,
             'hybrid_outcome': 'skipped', 'reason': '高置信度，无需升级'},
        ],
        'coverage_pages': [
            {'page': 1, 'code': 'native', 'reason': '纯原生页，保留原文字层', 'supplement': False,
             'scan': False, 'added': 0, 'unresolved': False, 'garbled': False},
            {'page': 2, 'code': 'partial', 'reason': '正文文字层不完整，1 行可见正文未被文字层覆盖',
             'supplement': True, 'scan': True, 'added': 0, 'unresolved': True, 'garbled': False},
            {'page': 3, 'code': 'native', 'reason': '纯原生页，保留原文字层', 'supplement': False,
             'scan': False, 'added': 0, 'unresolved': False, 'garbled': False},
        ],
        'formulas': [{'id': 'p0002-formula-0001', 'page': 2, 'block': 2, 'inline': False,
                      'status': 'review', 'mode': 'auto', 'score': 0.62,
                      'reason': '回验或模型置信度不足，默认保留原图，请人工核对', 'epub': 'image'}],
        'formula_summary': {'total': 1, 'mathml': 0, 'review_pages': [2], 'statuses': {'review': 1}},
        'layout_pages': [{'page': n, 'text_regions': 1, 'input_lines': 2, 'margins': 0, 'paragraphs': 1}
                         for n in (1, 2, 3)],
        'layout_engine': 'pp-doclayout-v3', 'layout_model_pages': 3,
        'margin_items': [], 'epub_regions': [], 'pages_without_text': [],
        'text_pages': 3, 'ocr_pages': 1, 'ocr_page_numbers': [2], 'vision_calls': 0, 'decision_calls': 0,
        'semantic_blocks': {'paragraph': 4, 'formula': 1}, 'epub_layout': {}, 'models': {},
    }
    (folder / 'output' / 'report.json').write_text(json.dumps(report, ensure_ascii=False), 'utf-8')
    semantic = {
        1: [
            blk('p1-b1', text='重复的段落文字用于检查是否出现重复。', box=(40, 100, 900, 140)),
            blk('p1-b2', text='重复的段落文字用于检查是否出现重复。', box=(40, 160, 900, 200)),
            blk('p1-b3', text='清晨的河面很平静。', box=(40, 220, 900, 260)),
        ],
        2: [
            blk('p2-b1', text='河\ufffd流', box=(40, 100, 900, 140)),
            blk('p2-b2', kind='formula', text='', box=(40, 200, 900, 280), source='combined'),
        ],
        3: [blk('p3-b1', text='第三章正文内容。', box=(40, 100, 900, 140))],
    }
    for page, blocks in semantic.items():
        payload = {'schema': 1, 'page': page, 'blocks': blocks, 'inline': {}, 'warnings': []}
        (folder / 'output' / 'semantic' / f'{page}.json').write_text(
            json.dumps(payload, ensure_ascii=False), 'utf-8')
    draft = {'title': '河流笔记', 'author': '', 'revision': 4,
             'toc': [[1, '第一章 河流', 1], [1, '第二章 检查', 2], [1, '第三章 结尾', 3]],
             'changes': {}, 'reviewed_pages': [2, 3]}
    (folder / 'proof' / 'draft.json').write_text(json.dumps(draft, ensure_ascii=False), 'utf-8')
    with fitz.open() as book:
        for number in (1, 2, 3):
            page = book.new_page(width=560, height=760)
            page.insert_text((48, 80), f'Chapter {number}', fontsize=24)
            page.insert_text((48, 140), 'Sample page content for image loading.', fontsize=14)
        book.save(folder / 'output' / 'book.pdf')


@pytest.fixture
def editor(tmp_path, monkeypatch):
    monkeypatch.setenv('EBKIT_LAYOUT_DIR', str(tmp_path / 'no_models'))
    monkeypatch.setenv('EBKIT_FORMULA_DIR', str(tmp_path / 'no_models'))
    for key in ('API_KEY', 'API_URL'):
        monkeypatch.delenv(key, raising=False)
    home = tmp_path / 'data'
    write_job(home)
    with pw.sync_playwright() as playwright, socket.socket() as sock:
        executable = os.getenv('EBKIT_TEST_CHROMIUM') or playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip('需要 Playwright Chromium 或 EBKIT_TEST_CHROMIUM')
        sock.bind(('127.0.0.1', 0))
        sock.listen()
        host = f'http://127.0.0.1:{sock.getsockname()[1]}'
        app = create_app(home, tmp_path / 'empty.env')
        server = uvicorn.Server(uvicorn.Config(app, log_level='error', ws='none'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            browser = playwright.chromium.launch(executable_path=executable, args=['--disable-gpu'])
            page = browser.new_page(viewport={'width': 1340, 'height': 960}, has_touch=True)
            page.set_default_timeout(12000)
            page.add_init_script(
                "localStorage.setItem('ebkit.proof.autosave.v1', JSON.stringify({enabled:false, delay:5}));")
            errors = []
            page.on('pageerror', lambda err: errors.append(str(err)))
            page.goto(host + f'/proof/{IDENT}?page=1')
            page.wait_for_selector('#paper:not([hidden])')
            page.wait_for_selector('#quality-open:not([disabled])')
            yield page, host, home
            assert not errors, errors
        finally:
            server.should_exit = True
            thread.join(6)


def rows(page):
    return page.locator('#quality-list .quality-row')


def test_quality_panel_save_filters_jump_refresh_and_mobile(editor):
    page, host, home = editor

    # 1) 未保存修改：打开质量面板先走校订器既有保存确认，取消后修改保留且面板不打开。
    first = page.locator('#blocks .block').first.locator('textarea')
    assert '重复的段落文字' in first.input_value()
    first.fill('已修改的第一段内容。')
    page.wait_for_selector('#state.dirty')
    page.click('#quality-open')
    page.wait_for_selector('#confirm[open]')
    assert '保存修改后继续' in page.locator('#question').inner_text()
    page.locator('#confirm button[value="cancel"]').click()
    page.wait_for_selector('#confirm[open]', state='hidden')
    assert page.locator('#quality-dialog[open]').count() == 0
    assert first.input_value() == '已修改的第一段内容。'
    assert '有未保存的修改' in page.locator('#state').inner_text()

    # 2) 再次打开并确认保存：保存成功后按新版本获取报告；第 1 页重复项消失，原始识别风险保留。
    with page.expect_response(lambda r: r.request.method == 'PUT' and r.url.endswith('/proof')) as saved:
        page.click('#quality-open')
        page.wait_for_selector('#confirm[open]')
        page.locator('#confirm #accept').click()
    assert saved.value.status == 200 and saved.value.json()['revision'] == 5
    page.wait_for_selector('#quality-dialog[open]')
    page.wait_for_selector('#quality-list .quality-row')
    assert 'v5' in page.locator('#quality-meta').inner_text()
    assert page.locator('#quality-stat-pages').inner_text() == '3'
    assert page.locator('#quality-stat-anomaly').inner_text() == '1'
    assert page.locator('#quality-stat-reviewed').inner_text() == '2'
    assert '1 页仍有异常记录' in page.locator('#quality-stat-reviewed-note').inner_text()
    assert page.locator('#quality-stat-clean').inner_text() == '2'
    assert rows(page).count() == 4
    assert '4 项' in page.locator('#quality-count').inner_text()
    assert page.locator('#quality-list .quality-sev-high').count() == 2
    assert page.locator('#quality-list .quality-sev-medium').count() == 2
    assert page.locator('#quality-list .quality-tag', has_text='已核对').count() == 4
    assert page.locator('#quality-summary').get_attribute('aria-live') == 'polite'
    assert page.locator('#quality-notices').is_hidden()

    # 3) 按类型与风险筛选；“只看未核对”排除已核对的第 2 页后为空，重置后恢复。
    page.select_option('#quality-category', 'formula')
    assert rows(page).count() == 1
    assert rows(page).first.get_attribute('data-block-id') == 'p2-b2'
    formula_text = rows(page).first.inner_text()
    assert '公式回验' in formula_text and '第 2 块' in formula_text
    assert 'p2-b2' not in formula_text
    assert '显示 1 / 4 项' in page.locator('#quality-count').inner_text()
    page.select_option('#quality-category', '')
    page.select_option('#quality-risk', 'high')
    assert rows(page).count() == 2
    assert page.locator('#quality-list .quality-sev-high').count() == 2
    page.select_option('#quality-risk', '')
    page.check('#quality-unreviewed')
    assert rows(page).count() == 0
    assert '当前筛选条件下没有异常项' in page.locator('#quality-empty').inner_text()
    page.click('#quality-clear')
    assert rows(page).count() == 4
    assert not page.locator('#quality-unreviewed').is_checked()

    # 4) 键盘：方向键在列表中移动并同步选中；上一项/下一项按钮与选中状态一致。
    items = page.locator('#quality-list .quality-item')
    items.first.focus()
    page.keyboard.press('ArrowDown')
    focused = page.evaluate("document.activeElement?.dataset?.id || ''")
    assert focused and focused == items.nth(1).get_attribute('data-id')
    selected = page.locator('#quality-list .quality-item[aria-current="true"]')
    assert selected.count() == 1 and selected.get_attribute('data-id') == focused
    page.click('#quality-next')
    after = page.locator('#quality-list .quality-item[aria-current="true"]').get_attribute('data-id')
    assert after and after != focused
    page.click('#quality-prev')
    assert page.locator('#quality-list .quality-item[aria-current="true"]').get_attribute('data-id') == focused

    # 5) 定位公式项：面板关闭，跳转第 2 页并激活公式块。
    page.locator('#quality-list .quality-row[data-block-id="p2-b2"] .quality-jump').click()
    page.wait_for_selector('#quality-dialog[open]', state='hidden')
    page.wait_for_selector('#paper:not([hidden])')
    pw.expect(page.locator('#page')).to_have_value('2')
    assert page.locator('.block.active .kind').input_value() == 'formula'
    assert 'page=2' in page.url and 'quality=1' not in page.url

    # 6) 修正第 2 页乱码文字后再次打开：保存并刷新到新版本，原始识别乱码依据仍保留。
    page.locator('#blocks .block').first.locator('textarea').fill('河流')
    page.wait_for_selector('#state.dirty')
    with page.expect_response(lambda r: r.request.method == 'PUT' and r.url.endswith('/proof')) as saved2:
        page.click('#quality-open')
        page.wait_for_selector('#confirm[open]')
        page.locator('#confirm #accept').click()
    assert saved2.value.status == 200 and saved2.value.json()['revision'] == 6
    page.wait_for_selector('#quality-dialog[open]')
    page.wait_for_selector('#quality-list .quality-row')
    assert 'v6' in page.locator('#quality-meta').inner_text()
    assert rows(page).count() == 4
    garble = page.locator('#quality-list .quality-row[data-block-id="p2-b1"]')
    assert garble.count() == 1
    garble_text = garble.inner_text()
    assert '原始识别结果' in garble_text and '乱码与异常字符' in garble_text
    assert '第 1 块' in garble_text

    # 7) 报告下载：JSON 与 Markdown 均为附件，文件名含书名和版本。
    with page.expect_download() as json_download:
        page.click('#quality-download-json')
    assert json_download.value.suggested_filename == '河流笔记-质量报告-v6.json'
    payload = json.loads(Path(json_download.value.path()).read_text('utf-8'))
    assert payload['revision'] == 6 and len(payload['items']) == 4
    with page.expect_download() as md_download:
        page.click('#quality-download-md')
    assert md_download.value.suggested_filename == '河流笔记-质量报告-v6.md'
    assert '# 《河流笔记》全书质量报告' in Path(md_download.value.path()).read_text('utf-8')

    # 8) 恢复/刷新事件：面板打开时校订稿版本变化（如历史恢复），按新版本重新获取结果。
    draft_path = home / 'jobs' / IDENT / 'proof' / 'draft.json'
    restored = json.loads(draft_path.read_text('utf-8'))
    restored['revision'] = 7
    restored['reviewed_pages'] = [1, 2, 3]
    draft_path.write_text(json.dumps(restored, ensure_ascii=False), 'utf-8')
    page.evaluate('window.proofTools.refresh()')
    page.wait_for_selector('#quality-meta:has-text("v7")')
    assert page.locator('#quality-stat-reviewed').inner_text() == '3'
    assert '1 页仍有异常记录' in page.locator('#quality-stat-reviewed-note').inner_text()
    assert page.locator('#quality-stat-clean').inner_text() == '2'
    assert rows(page).count() == 4

    # 9) 窄屏：面板占满视口、无横向溢出、触控目标足够大；关闭后可用 ?quality=1 重新打开。
    page.set_viewport_size({'width': 390, 'height': 760})
    page.wait_for_timeout(150)
    box = page.locator('#quality-dialog').bounding_box()
    assert box and box['x'] >= -1 and box['y'] >= -1
    assert box['width'] <= 390 + 1 and box['height'] <= 760 + 1
    assert page.evaluate(
        "(() => { const d = document.querySelector('#quality-dialog'); return d.scrollWidth - d.clientWidth; })()") <= 1
    assert page.locator('#quality-download-json').is_visible()
    assert page.locator('#quality-category').is_visible()
    assert page.locator('#quality-locate').is_visible()
    jump = page.locator('#quality-list .quality-row .quality-jump').first
    assert jump.bounding_box()['height'] >= 40
    # “类型”“风险”标签不换行，下拉框不超出视口。
    for index, label_text in enumerate(('类型', '风险')):
        label = page.locator('.quality-field > span').nth(index)
        assert label.inner_text() == label_text
        assert label.evaluate('el => el.getBoundingClientRect().height') <= 24
        box = label.bounding_box()
        assert box['height'] <= 24 and box['width'] <= 40
    for selector in ('#quality-category', '#quality-risk'):
        field = page.locator(selector).bounding_box()
        assert field and field['x'] >= 0 and field['x'] + field['width'] <= 390 + 1
        assert field['width'] >= 70
    page.click('#quality-close')
    page.wait_for_selector('#quality-dialog[open]', state='hidden')
    assert 'quality=1' not in page.url
    # 窄屏下默认处于“校订”视图（原页查看器隐藏），因此以质量面板出现为加载完成标志。
    page.goto(host + f'/proof/{IDENT}?page=1&quality=1')
    page.wait_for_selector('#quality-open:not([disabled])')
    page.wait_for_selector('#quality-dialog[open]')
    page.wait_for_selector('#quality-list .quality-row')
    assert 'v7' in page.locator('#quality-meta').inner_text()
    assert rows(page).count() == 4
