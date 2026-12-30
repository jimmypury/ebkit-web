"""Image editor regressions on the proof desk's three-page PDF fixture."""
import base64
import json

import fitz
import pytest

from ebkit.web.jobs import Jobs

from .test_quality import IDENT, editor, pw  # noqa: F401


def test_preprocess_crop_preview_and_submit(editor, monkeypatch):
    p, _, home = editor
    draft = home / 'jobs' / IDENT / 'proof' / 'draft.json'
    p.check('#reviewed')
    p.click('#preprocess-open')
    p.click('#confirm [value=cancel]')
    assert not p.is_visible('#preprocess-dialog')
    p.click('#preprocess-open')
    p.click('#accept')
    p.wait_for_selector('#pp-paper')
    saved = draft.read_bytes()
    assert p.is_visible('#pp-after')

    handle = p.locator('.pp-handle').first
    box = p.locator('#pp-paper').bounding_box()
    p.mouse.move(box['x'], box['y'])
    p.mouse.down()
    p.mouse.move(box['x'] + .1 * box['width'], box['y'] + .2 * box['height'], steps=5)
    p.mouse.up()
    changed = handle.bounding_box()
    assert changed['x'] + changed['width'] / 2 == pytest.approx(box['x'] + .1 * box['width'], abs=1)
    p.click('#pp-undo')
    assert '100% × 100%' in p.inner_text('#pp-geometry')
    p.keyboard.press('Control+Shift+z')
    assert handle.bounding_box() == changed
    p.click('#pp-perspective')
    handle.press('Shift+ArrowRight')
    p.select_option('#pp-preset', 'book')
    assert p.is_checked('[data-option=background]')
    p.click('#pp-reset')
    assert p.locator('#pp-crop').get_attribute('aria-pressed') == 'true'
    p.click('#pp-undo')
    p.select_option('[data-option=split]', 'rtl')
    p.fill('[data-number=split_at]', '420')
    p.press('[data-number=split_at]', 'Enter')
    p.wait_for_selector('#pp-apply:enabled')
    assert p.locator('#pp-images img').count() == 2
    assert '先右后左' in p.inner_text('#pp-size')
    p.select_option('#pp-scope', 'range')
    p.fill('#pp-pages', '4')
    p.click('#pp-apply')
    assert '1 到 3' in p.inner_text('#pp-error')
    p.fill('#pp-pages', '1，2-3')

    # Exercise the real queue and inspect its saved plan without running OCR.
    monkeypatch.setattr(Jobs, '_run', lambda *args: None)
    p.route('**/proof/preprocess', lambda route: route.fulfill(
        status=507, json={'detail': '请检查本机存储'}), times=1)
    p.click('#pp-apply')
    pw.expect(p.locator('#pp-error')).to_contain_text('请检查本机存储')
    assert p.input_value('#pp-pages') == '1，2-3' and p.is_enabled('#pp-apply')
    with p.expect_response('**/proof/preprocess') as response:
        p.click('#pp-apply')
    assert response.value.status == 202, response.value.text()
    submitted = response.value.request.post_data_json
    assert (submitted['page'], submitted['revision']) == (1, 5)
    assert (submitted['scope'], submitted['pages']) == ('range', '1,2-3')
    options = submitted['options']
    assert options['perspective'][0] == pytest.approx([110, 200], abs=3)
    assert options['perspective'][2] == [1000, 1000]
    assert options['crop'] == [0, 0, 1000, 1000]
    assert options['split_at'] == 420 and options['split'] == 'rtl' and options['background']
    job = response.value.json()
    assert job['id'] != IDENT and job['local_reflow']
    plan = json.loads((home / 'jobs' / job['id'] / 'preprocess.json').read_bytes())
    assert plan['pages'] == [1, 2, 3] and plan['options']['perspective'] == options['perspective']
    pw.expect(p.locator('#pp-success')).to_contain_text(job['name'])
    assert p.get_attribute('#pp-success a', 'href') == '/'
    assert draft.read_bytes() == saved


def test_preprocess_touch_retry_and_reopen(editor):
    p, _, home = editor
    with fitz.open(home / 'jobs' / IDENT / 'output' / 'book.pdf') as doc:
        jpeg = base64.b64encode(doc[0].get_pixmap().tobytes('jpeg')).decode()
    preview = '**/proof/pages/1/preprocess'
    p.route(preview, lambda route: route.fulfill(json={
        'images': ['data:image/jpeg;base64,' + jpeg], 'width': 560, 'height': 760, 'notes': []}))
    p.route(preview, lambda route: route.fulfill(status=400, json={'detail': '裁剪区域过小'}), times=1)
    p.set_viewport_size({'width': 360, 'height': 740})
    p.tap('#original')
    with p.expect_response(preview) as failure:
        p.tap('#preprocess-open')
    assert failure.value.status == 400
    pw.expect(p.locator('#pp-error')).to_contain_text('裁剪区域过小')
    assert p.is_disabled('#pp-apply') and p.is_hidden('#pp-after')
    p.tap('#pp-preview')
    p.wait_for_selector('#pp-images img')
    assert p.is_hidden('#pp-error') and p.is_visible('#pp-after')
    p.tap('#pp-perspective')
    assert p.is_visible('#pp-paper')
    session = p.context.new_cdp_session(p)
    box = p.locator('#pp-paper').bounding_box()
    for action, offset in [('touchStart', 0), ('touchMove', 25), ('touchEnd', None)]:
        points = [] if offset is None else [{'x': box['x'] + offset, 'y': box['y'] + offset}]
        session.send('Input.dispatchTouchEvent', {'type': action, 'touchPoints': points})
    corner = p.locator('.pp-handle').first.bounding_box()
    assert corner['x'] + corner['width'] / 2 == pytest.approx(box['x'] + 25, abs=1)
    p.wait_for_selector('#pp-apply:enabled')
    # End the synthetic CDP touch gesture before testing close and reopen.
    session.detach()
    p.click('#pp-close')
    p.wait_for_selector('#preprocess-dialog', state='hidden')
    p.click('#preprocess-open')
    p.wait_for_selector('#pp-apply:enabled')
    assert p.locator('#pp-undo').is_disabled()
    p.click('#pp-in')
    assert p.inner_text('#pp-fit') == '150%'
    p.click('#pp-fit')
    p.select_option('#pp-scope', 'range')
    assert p.locator('#preprocess-dialog').evaluate('el => el.scrollWidth <= el.clientWidth')
    submit = p.locator('#pp-apply').bounding_box()
    assert submit['y'] + submit['height'] <= 740
    p.keyboard.press('Escape')
    pw.expect(p.locator('#preprocess-open')).to_be_focused()
