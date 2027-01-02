"""Keyboard and automatic region recognition on a real, disposable editor page."""
from datetime import datetime, timedelta, timezone

import pytest

pw = pytest.importorskip('playwright.sync_api')
from tests.e2e.test_proof_regions import editor, center, drag, point


def preferences(p, seconds='0.2', enabled=True, engine=None):
    p.click('#auto-ocr-settings')
    p.locator('#auto-ocr-enabled').set_checked(enabled)
    if enabled:
        p.fill('#auto-ocr-delay', seconds)
        if engine:
            p.locator(f'#auto-ocr-engine option[value="{engine}"]').wait_for(state='attached')
            p.select_option('#auto-ocr-engine', engine)
    p.click('#auto-ocr-apply')


def freeze(p):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    p.clock.install(time=now)
    p.clock.pause_at(now+timedelta(seconds=5))


def test_delete_only_for_focused_region_and_undo(editor):
    p = editor
    all_regions = p.locator('.region')
    n = all_regions.count()
    p.keyboard.press('Delete')  # the first block only has an implicit highlight
    assert all_regions.count() == n
    p.locator('.region.body-color').first.click()
    original = p.locator('.block.active textarea').input_value()
    p.keyboard.down('Delete')
    p.keyboard.down('Delete')  # repeated events while holding Delete must not clear a page
    p.keyboard.up('Delete')
    assert all_regions.count() == n-1
    p.keyboard.press('Control+z')
    assert all_regions.count() == n and p.locator('.block.active textarea').input_value() == original
    text = p.locator('.block.active textarea')
    text.fill('abc')
    text.press('Home')
    text.press('Delete')
    assert text.input_value() == 'bc' and all_regions.count() == n
    p.click('#auto-ocr-settings')
    p.locator('#auto-ocr-delay').press('Delete')
    p.keyboard.press('Escape')
    assert all_regions.count() == n
    p.locator('.block.active .index').click()
    p.keyboard.press('Delete')
    assert all_regions.count() == n-1
    with p.expect_response(lambda r: r.request.method=='PUT') as resp:
        p.click('#save')
    assert len(resp.value.json()['blocks']) == n-1
    p.wait_for_selector('#state:not(.dirty)')
    p.reload()
    p.wait_for_selector('#paper:not([hidden])')
    assert all_regions.count() == n-1


def test_latest_box_only_independent_timers_and_local_default(editor):
    p = editor
    received = []
    def settings(route):
        response = route.fetch()
        data = response.json()
        data['ocr']['engine'] = 'remote'
        data['vision']['enabled'] = True
        route.fulfill(response=response, json=data)
    def extract(route):
        received.append(route.request.post_data_json)
        route.fulfill(json={'engine':'rapidocr','text':f'Clean text {len(received)}'})
    p.route('**/api/settings', settings)
    p.route('**/extract', extract)
    freeze(p)
    first, last = p.locator('.region.body-color').first, p.locator('.region.body-color').last
    first.click()
    first.press('ArrowLeft')
    p.clock.fast_forward(1400)
    first.press('Shift+ArrowDown')
    p.clock.fast_forward(900)
    assert received == []
    last.click()
    before = p.locator('.block.active textarea').input_value()
    last.press('ArrowRight')
    p.clock.fast_forward(1100)
    reviews = p.locator('.recognition[data-phase=review]')
    pw.expect(reviews).to_have_count(1)
    assert len(received)==1
    p.clock.fast_forward(900)
    pw.expect(reviews).to_have_count(2)
    assert len(received)==2 and received[0]['box']!=received[1]['box']
    assert all(r['mode']=='ocr' and r['engine']=='rapidocr' and r['confirm_remote'] is False for r in received)
    active = p.locator('.block.active')
    assert active.locator('textarea').input_value()==before
    assert active.locator('.recognition').get_by_text('采用新文字', exact=True).is_visible()
    assert active.locator('.recognition').get_by_text('保留原文', exact=True).is_visible()
    active.get_by_text('采用新文字', exact=True).click()
    assert active.locator('textarea').input_value()=='Clean text 2'
    p.keyboard.press('Control+z')
    assert active.locator('textarea').input_value()==before


def test_manual_text_is_protected_and_saved_type_uses_real_ocr(editor):
    p = editor
    preferences(p, '0.3')
    p.locator('.region.body-color').first.click()
    p.locator('.block.active textarea').fill('Hand corrected')
    p.click('#save')
    p.wait_for_selector('#state:not(.dirty)')
    p.reload()
    p.wait_for_selector('#paper:not([hidden])')
    assert '0.3' in p.locator('#auto-ocr-settings').inner_text()
    p.locator('.region.body-color').first.click()
    with p.expect_response('**/extract', timeout=18000) as res:
        p.select_option('.block.active .kind','quote')
    result = res.value.json()
    assert result['engine']=='rapidocr' and result['text']
    p.wait_for_selector('.block.active .recognition[data-phase=review]')
    assert p.locator('.block.active textarea').input_value() == 'Hand corrected'
    p.get_by_text('采用新文字', exact=True).click()
    assert p.locator('.block.active textarea').input_value()==result['text']
    p.click('#undo')
    assert p.locator('.block.active textarea').input_value() == 'Hand corrected'


def test_disable_cancel_failure_and_skip_stale_responses(editor):
    p = editor
    p.evaluate('''() => {
      const original = window.fetch;
      window.pendingResults = [];
      // Simulate a server that keeps computing after browser cancellation.
      window.fetch = (url, opts) => url.endsWith('/extract')
        ? new Promise(resolve => pendingResults.push(text => resolve(Response.json({text, engine:'rapidocr'}))))
        : original(url, opts);
    }''')
    preferences(p,'0.1')
    first = p.locator('.region.body-color').first
    first.click()
    original = p.locator('.block.active textarea').input_value()
    first.press('ArrowRight')
    p.wait_for_selector('.recognition[data-phase=reading]')
    pw.expect(p.locator('.recognition')).to_contain_text('RapidOCR')
    p.locator('.block.active textarea').fill('New manual correction')
    p.evaluate('pendingResults.shift()("Late")')
    assert p.locator('.block.active textarea').input_value()=='New manual correction'
    first.press('ArrowLeft')
    pw.expect(p.locator('.recognition')).to_contain_text('RapidOCR')
    first.press('Delete')
    p.evaluate('pendingResults.shift()("Deleted")')
    assert not p.locator('.recognition').count()
    p.click('#undo')
    assert p.locator('.block.active textarea').input_value()=='New manual correction'
    assert original!='New manual correction'
    first.press('ArrowRight')
    pw.expect(p.locator('.recognition')).to_contain_text('RapidOCR')
    p.evaluate('pendingResults.shift()("")')
    p.wait_for_selector('.recognition[data-phase=error]')
    assert p.locator('.block.active textarea').input_value()=='New manual correction'
    preferences(p, enabled=False)
    first.press('ArrowLeft')
    p.select_option('.block.active .kind','heading')
    assert p.locator('.recognition').count()==0
    assert p.evaluate('pendingResults.length')==0


def test_save_flushes_latest_region_and_formula_uses_its_own_model(editor):
    p = editor
    calls = []
    def extract(route):
        calls.append(route.request.post_data_json)
        route.fulfill(json={'text':'Freshly read text','engine':'rapidocr'})
    p.route('**/extract',extract)
    preferences(p,'60')
    first = p.locator('.region.body-color').first
    x,y = center(first)
    drag(p,(x,y),(x+8,y+15))
    original = p.locator('.block.active textarea').input_value()
    assert original and original != 'Freshly read text' and not calls
    with p.expect_response(lambda r: r.request.method=='PUT') as saved:
        p.click('#save')
    data = saved.value.json()
    block = next(b for b in data['blocks'] if b['box']==calls[0]['box'])
    assert len(calls)==1 and block['text']==original and not block.get('text_edited')
    assert p.locator('.block.active textarea').input_value()==original
    review = p.locator('.block.active .recognition[data-phase=review]')
    pw.expect(review).to_contain_text('Freshly read text')
    review.get_by_text('采用新文字', exact=True).click()
    assert p.locator('.block.active textarea').input_value()=='Freshly read text'
    with p.expect_response(lambda r: r.request.method=='PUT') as saved:
        p.click('#save')
    edited = next(b for b in saved.value.json()['blocks'] if b['box']==calls[0]['box'])
    assert edited['text']=='Freshly read text' and edited['text_edited'] is True
    p.wait_for_selector('#state:not(.dirty)')
    preferences(p,'0.1')
    first.click()
    p.route('**/formula',lambda r:r.fulfill(json={'latex':'y=x', 'status':'verified', 'score':1.0}))
    with p.expect_request('**/formula') as req:
        p.select_option('.block.active .kind','formula')
    assert req.value.post_data_json['action']=='recognize' and len(calls)==1
    p.wait_for_selector('.recognition[data-phase=done]')
    with p.expect_response(lambda r:r.request.method=='PUT') as res:
        p.click('#save')
    suggestion=next(b['formula'] for b in res.value.json()['blocks'] if b.get('formula'))
    assert suggestion['latex']=='y=x' and suggestion['status']=='review' and suggestion['score'] is None


def test_deepseek_candidate_requires_confirmation_and_reload_keeps_server_text(editor):
    p = editor
    text = '请仔细核对参考手册第782页的数据。'
    calls = []
    def settings(route):
        response = route.fetch()
        data = response.json()
        data['ocr']['engines'] = [
            {'id':'rapidocr', 'name':'RapidOCR', 'available':True},
            {'id':'deepseek-ocr-2', 'name':'DeepSeek-OCR 2', 'available':True},
        ]
        route.fulfill(response=response, json=data)
    def extract(route):
        calls.append(route.request.post_data_json)
        route.fulfill(json={'text':text.replace('782','783'), 'engine':'deepseek-ocr-2'})
    injected = False
    def with_number(route):
        nonlocal injected
        response = route.fetch()
        data = response.json()
        if not injected:
            injected = True
            next(b for b in data['blocks'] if b['kind']=='paragraph')['text'] = text
        route.fulfill(response=response, json=data)
    p.route('**/api/settings', settings)
    p.route('**/extract', extract)
    p.route('**/proof/pages/1', with_number)
    p.reload()
    p.wait_for_selector('#paper:not([hidden])')
    preferences(p, '0.1', engine='deepseek-ocr-2')
    first = p.locator('.region.body-color').first
    first.click()
    assert p.locator('.block.active textarea').input_value()==text
    first.press('ArrowRight')
    review = p.locator('.block.active .recognition[data-phase=review]')
    pw.expect(review).to_contain_text(text.replace('782','783'))
    assert p.locator('.block.active textarea').input_value()==text
    assert len(calls)==1 and calls[0]['mode']=='ocr' and calls[0]['engine']=='deepseek-ocr-2'
    assert calls[0]['confirm_remote'] is False
    assert 'DeepSeek-OCR 2' in review.inner_text()
    assert review.get_by_text('采用新文字', exact=True).is_visible()
    assert review.get_by_text('保留原文', exact=True).is_visible()
    with p.expect_response(lambda r: r.request.method=='PUT') as saved:
        p.click('#save')
    blocks = saved.value.json()['blocks']
    assert all('783' not in b['text'] for b in blocks)
    assert any(b['text']==text for b in blocks)
    p.wait_for_selector('#state:not(.dirty)')
    p.reload()
    p.wait_for_selector('#paper:not([hidden])')
    p.locator('.region.body-color').first.click()
    assert p.locator('.block.active textarea').input_value()==text


def test_blank_new_box_autofills_while_needs_review_and_warning_need_confirmation(editor):
    p = editor
    replies = [
        {'text':'需复核文字', 'engine':'rapidocr', 'needs_review':True},
        {'text':'含警告文字', 'engine':'rapidocr', 'warning':'请复核数字'},
        {'text':'自动填入的新文字', 'engine':'rapidocr'},
    ]
    ocr_calls = []
    def extract(route):
        data = route.request.post_data_json
        if data['mode']=='pdf':
            route.fulfill(json={'text':''})
        else:
            ocr_calls.append(data)
            route.fulfill(json=replies.pop(0))
    p.route('**/extract', extract)
    preferences(p, '0.1')
    def draw(start, end):
        p.select_option('#draw-kind', 'paragraph')
        p.click('#draw')
        drag(p, point(p, *start), point(p, *end))
    draw((480, 80), (100, 20))
    review = p.locator('.block.active .recognition[data-phase=review]')
    pw.expect(review).to_contain_text('需复核文字')
    assert p.locator('.block.active textarea').input_value()==''
    assert review.get_by_text('采用新文字', exact=True).is_visible()
    assert review.get_by_text('保留原文', exact=True).is_visible()
    review.get_by_text('保留原文', exact=True).click()
    pw.expect(p.locator('.block.active .recognition')).to_have_count(0)
    draw((900, 80), (520, 20))
    review = p.locator('.block.active .recognition[data-phase=review]')
    pw.expect(review).to_contain_text('含警告文字')
    pw.expect(review).to_contain_text('请复核数字')
    assert p.locator('.block.active textarea').input_value()==''
    draw((480, 980), (100, 920))
    pw.expect(p.locator('.block.active .recognition')).to_contain_text('已更新文字')
    pw.expect(p.locator('.block.active textarea')).to_have_value('自动填入的新文字')
    assert len(ocr_calls)==3 and all(c['mode']=='ocr' and c['engine']=='rapidocr' for c in ocr_calls)


def test_skip_pending_ocr_inside_export_dialog(editor):
    p = editor
    p.evaluate('''() => {
      const original = window.fetch;
      window.fetch = (url, opts) => url.endsWith('/extract')
        ? new Promise(resolve => { window.deliverLater = () => resolve(Response.json({text:'Outdated'})); })
        : original(url, opts);
    }''')
    p.locator('.region.body-color').first.press('ArrowLeft')
    before = p.locator('.block.active textarea').input_value()
    p.click('#export')
    p.click('#start-export')
    p.wait_for_selector('#export-skip-ocr:visible')
    pw.expect(p.locator('.recognition')).to_contain_text('RapidOCR')
    with p.expect_response(lambda r:r.request.method=='PUT') as saved:
        p.click('#export-skip-ocr')
    assert any(b['text']==before for b in saved.value.json()['blocks'])
    p.evaluate('deliverLater()')
    p.wait_for_selector('#downloads a[href$="/epub"]',timeout=40000)
    assert p.locator('.block.active textarea').input_value()==before


def test_drag_in_progress_undo_and_discarded_page_do_not_request_stale_ocr(editor):
    p = editor
    calls = []
    def extract(route):
        calls.append(route.request.post_data_json)
        route.fulfill(json={'text':'Late page 1','engine':'rapidocr'})
    p.route('**/extract',extract)
    freeze(p)
    first = p.locator('.region.body-color').first
    first.press('ArrowLeft')
    p.clock.fast_forward(1200)
    x, y = center(first)
    p.mouse.move(x,y)
    p.mouse.down()
    p.mouse.move(x+8,y+7,steps=3)
    p.clock.fast_forward(3000)
    assert calls == []
    p.mouse.up()
    p.click('#undo')
    p.clock.fast_forward(3000)
    assert calls == []
    first.press('ArrowDown')
    p.click('#next')
    p.click('#discard')
    pw.expect(p.locator('#page')).to_have_value('2')
    p.clock.fast_forward(5000)
    assert not calls and not p.locator('.recognition').count()


def test_delete_a_whole_inline_region_keeps_other_token_checks(editor):
    p = editor
    def with_token(route):
        response = route.fetch()
        data = response.json()
        next(b for b in data['blocks'] if b['kind']=='paragraph')['text'] += ' ⟦公式1⟧'
        route.fulfill(response=response,json=data)
    p.route('**/proof/pages/1',with_token)
    p.reload()
    p.wait_for_selector('#paper:not([hidden])')
    marked = p.locator('.region.body-color').first
    marked.click()
    text = p.locator('.block.active textarea')
    assert '⟦公式1⟧' in text.input_value()
    text.fill('token removed by accident')
    p.click('#save')
    pw.expect(p.locator('#error')).to_contain_text('占位符')
    p.click('#undo')
    marked.click()
    p.keyboard.press('Delete')
    with p.expect_response(lambda r:r.request.method=='PUT') as res:
        p.click('#save')
    assert res.value.status == 200
    assert 'removedTokens' not in res.value.request.post_data_json
