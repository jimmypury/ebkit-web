"""Use an isolated desk and a loopback OpenAI endpoint to test browser consent."""
from urllib.parse import urlsplit

import pytest

pw = pytest.importorskip('playwright.sync_api')
from tests.e2e.test_ocr_web import gateway
from tests.e2e.test_proof_regions import editor


def test_engine_switch_and_explicit_remote_preview(editor, gateway):
    page = editor
    url, calls = gateway
    proof = page.url
    page.goto('http://' + urlsplit(proof).netloc)
    page.click('#open-settings')
    assert page.locator('#ocr-engine').input_value() == 'rapidocr'
    page.select_option('#ocr-engine', 'remote')
    page.fill('#vision [name=api_url]', url)
    page.fill('#vision [name=model]', 'browser-test')
    page.fill('#vision [name=api_key]', 'temp-credential')
    page.click('#test-ocr')
    page.wait_for_selector('#ocr-result.success')
    assert len(calls) == 1
    page.click('#save')
    page.wait_for_selector('#settings', state='hidden')
    page.reload()
    page.click('#open-settings')
    assert page.locator('#ocr-engine').input_value() == 'remote'
    assert not page.locator('#vision [name=api_key]').input_value()
    page.keyboard.press('Escape')
    page.goto(proof)
    page.wait_for_selector('#paper:not([hidden])')
    page.click('#box-extract')
    page.wait_for_selector('#extract-engine:enabled')
    assert page.locator('#extract-engine').input_value() == 'rapidocr'
    page.select_option('#extract-engine', 'remote')
    page.click('#read-ocr')
    page.click('#confirm [value=cancel]')
    assert len(calls) == 1
    page.click('#read-ocr')
    with page.expect_response('**/extract') as result:
        page.click('#accept')
    assert result.value.json()['engine'] == 'remote'
    assert len(calls) == 2 and calls[-1][1] == 'browser-test'
    pw.expect(page.locator('#extracted')).to_have_value('Book 782')
    page.keyboard.press('Escape')
    assert page.locator('#save').is_disabled()
