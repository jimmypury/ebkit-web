"""Browser checks with a temporary library, a real PDF and the local export worker."""
import os
import socket
import threading
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import fitz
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
            browser = playwright.chromium.launch(executable_path=executable, args=['--disable-gpu'])
            p = browser.new_page(viewport={'width': 1340, 'height': 960}, has_touch=True)
            p.set_default_timeout(12000)
            errors = []
            p.on('pageerror', lambda err: errors.append(str(err)))
            p.goto(host)
            p.wait_for_selector('#mode.ready')
            p.set_input_files('#files', illustrated_book(tmp_path)[0])
            # The desk may otherwise start on the formula review page, not page 1.
            p.wait_for_selector('.proof-link', timeout=50000)
            p.goto(host + p.locator('.proof-link').get_attribute('href').split('?')[0] + '?page=1')
            p.wait_for_selector('#paper:not([hidden])')
            yield p
            assert not errors, errors
        finally:
            server.should_exit = True
            thread.join(6)


def drag(p, start, end):
    p.mouse.move(*start)
    p.mouse.down()
    p.mouse.move(*end, steps=6)
    p.mouse.up()


def center(node):
    rect = node.bounding_box()
    return rect['x'] + rect['width']/2, rect['y'] + rect['height']/2


def point(p, x, y):
    rect = p.locator('#paper').bounding_box()
    return rect['x'] + x*rect['width']/1000, rect['y'] + y*rect['height']/1000


def test_manual_boxes_and_export(editor):
    p = editor
    count = p.locator('.region').count()
    p.locator('.region.body-color').first.click()
    active = p.locator('.region.active')
    assert active.locator('[data-handle]').count() == 8
    initial = active.bounding_box()
    x, y = center(active)
    drag(p, (x,y), (x+12,y+19))
    assert active.bounding_box()['y'] == pytest.approx(initial['y']+19, abs=.1)
    p.click('#undo')
    assert active.bounding_box() == initial
    for side in ('n', 's', 'e', 'w', 'se', 'ne', 'sw', 'nw'):
        x, y = center(active.locator(f'[data-handle="{side}"]'))
        drag(p, (x,y), (x+8,y+9))
        final = active.bounding_box()
        assert final['width'] == pytest.approx(initial['width'] + (8 if 'e' in side else -8 if 'w' in side else 0), abs=.1)
        assert final['height'] == pytest.approx(initial['height'] + (9 if 's' in side else -9 if 'n' in side else 0), abs=.1)
        p.click('#undo')
    # A new text region can start over an existing one and be drawn in reverse.
    p.select_option('#draw-kind', 'caption')
    p.click('#draw')
    drag(p, point(p, 900, 575), point(p, 70, 518))
    pw.expect(p.locator('#box-hint')).to_contain_text('已读取', timeout=15000)
    assert p.locator('.block.active .kind').input_value() == 'caption'
    input_box = p.locator('.block.active textarea')
    assert '河床' in input_box.input_value()
    input_box.fill('Edited caption')
    p.click('#redraw')
    drag(p, point(p, 62, 184), point(p, 912, 244))
    assert p.locator('.region').count() == count + 1
    assert input_box.input_value() == 'Edited caption'
    p.click('#box-extract')
    p.wait_for_selector('#apply-text:enabled', timeout=15000)
    assert '外岸' in p.locator('#extracted').input_value()
    p.fill('#extracted', 'Reframed caption')
    p.click('#apply-text')
    assert input_box.input_value() == 'Reframed caption'
    p.select_option('#draw-kind', 'figure')
    p.click('#draw')
    drag(p, point(p, 202, 280), point(p, 555, 412))
    p.click('#larger')
    p.click('#box-precision')
    fields = p.locator('#box-form input')
    fields.first.fill('990')
    assert p.locator('#box-apply').is_disabled()
    for i, value in enumerate([240, 280, 490, 430]):
        fields.nth(i).fill(str(value))
    p.click('#box-apply')
    p.fill('.block.active textarea', 'Manual crop')
    with p.expect_response(lambda r: r.request.method == 'PUT' and r.url.endswith('/proof')) as saved:
        p.click('#save')
    data = saved.value.json()
    assert next(x for x in data['blocks'] if x['text']=='Manual crop')['box'] == [240, 280, 490, 430]
    p.wait_for_selector('#state:not(.dirty)')
    p.reload()
    p.wait_for_selector('#paper:not([hidden])')
    assert p.locator('.block').count() == count + 2
    p.click('#export')
    p.click('#start-export')
    p.wait_for_selector('#downloads a[href$="/epub"]', timeout=45000)
    with p.expect_download() as download:
        p.locator('#downloads a[href$="/epub"]').first.click()
    with zipfile.ZipFile(download.value.path()) as z:
        body = ET.fromstring(z.read('OEBPS/text/page-0001.xhtml'))
        assert 'Reframed caption' in ''.join(body.itertext())
        image = body.find('.//{*}img[@alt="Manual crop"]')
        pix = fitz.Pixmap(z.read('OEBPS/' + image.get('src').removeprefix('../')))
        assert pix.width/pix.height == pytest.approx((560*.25)/(760*.15), abs=.025)


def test_touch_and_cancel(editor):
    p = editor
    p.set_viewport_size({'width': 375, 'height': 810})
    p.click('#adjust-box')
    p.wait_for_selector('#viewer:visible')
    session = p.context.new_cdp_session(p)
    def touch(action, point):
        session.send('Input.dispatchTouchEvent', {'type': action,
                     'touchPoints': [{'x': point[0], 'y': point[1]}] if point else []})
    count = p.locator('.region').count()
    p.select_option('#draw-kind', 'formula')
    p.tap('#draw')
    touch('touchStart', point(p, 130, 110))
    touch('touchMove', point(p, 640, 320))
    touch('touchEnd', None)
    pw.expect(p.locator('.region')).to_have_count(count+1)
    assert p.evaluate('document.documentElement.scrollWidth <= innerWidth')
    active = p.locator('.region.active')
    x, y = center(active)
    touch('touchStart', (x,y))
    touch('touchMove', (x+15,y+35))
    touch('touchEnd', None)
    assert center(active) == pytest.approx((x+15,y+35), abs=1)
    p.tap('#undo-box')
    assert center(active) == pytest.approx((x,y), abs=1)
    p.tap('#redraw')
    touch('touchStart', point(p, 800, 400))
    touch('touchMove', point(p, 450, 650))
    touch('touchCancel', None)
    p.tap('#cancel-draw')
    assert center(active) == pytest.approx((x,y), abs=1)
    p.tap('#undo-box')
    assert p.locator('.region').count() == count
