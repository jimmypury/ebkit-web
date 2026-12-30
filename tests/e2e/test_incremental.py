"""Incremental conversion and edition isolation using an ephemeral workbench."""
from io import BytesIO
import json
from zipfile import ZipFile

import fitz
import pytest

pytest.importorskip('fastapi')
pytest.importorskip('rapidocr_onnxruntime')
from fastapi.testclient import TestClient

from ebkit.web.jobs import page_range
from ebkit.web.server import create_app
from tests.e2e.test_ocr_web import gateway, wait_for_job
from tests.e2e.test_proof import wait_done
from tests.integration.test_web_conversion import _image


def test_page_ranges():
    assert page_range('1-2,2， 4', 5) == [1, 2, 4]
    assert page_range(' ', 5) == []
    for bad in ('3-1', '0', '4-6', '1,,2', '1--2', '1-100000000', 1, None, [1]):
        with pytest.raises(ValueError):
            page_range(bad, 5)


def test_incremental_remote_consent_cache_and_proof_modes(tmp_path, monkeypatch, gateway):
    for key in ('API_KEY', 'API_URL'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('EBKIT_LAYOUT_DIR', str(tmp_path / 'nomodel'))
    monkeypatch.setenv('EBKIT_FORMULA_DIR', str(tmp_path / 'nomodel'))
    url, calls = gateway
    data = BytesIO()
    with ZipFile(data, 'w') as z:
        for n in range(3):
            z.writestr(f'{n}.png', _image('Book 782'))
    home = tmp_path / 'data'
    with TestClient(create_app(home, tmp_path/'noenv'), base_url='http://localhost', headers={'X-Ebkit':'1'}) as c:
        c.headers['X-Ebkit-Settings'] = c.get('/api/settings').json()['revision']
        cfg = {'ocr': {'engine': 'remote'}, 'vision': {'api_url': url, 'model': 'test'}}
        c.headers['X-Ebkit-Settings'] = c.put('/api/settings', json=cfg).json()['revision']
        ident = c.post('/api/jobs', files={'file': ('images.zip', data.getvalue())}).json()['id']
        assert wait_for_job(c, ident)['vision_calls'] == len(calls) == 3
        original = '/api/jobs/' + ident
        post = original + '/incremental'
        assert c.post(post, json={}).status_code == 400
        assert c.post(post, json={'confirm_remote': True, 'pages':'0'}).status_code == 400
        body = {'confirm_remote': True, 'pages':'2'}
        assert c.post(post, json=body, headers={'X-Ebkit-Settings':'obsolete'}).status_code == 409
        response = c.post(post, json=body)
        assert response.status_code == 202, response.text
        child = response.json()['id']
        assert child != ident and c.delete(original).status_code == 200
        summary = wait_for_job(c, child)
        assert summary['checkpoints']['reused']['ocr'] == 2
        assert len(calls) == 4 and summary['vision_calls'] == 1
        path = f'/api/jobs/{child}'
        assert c.get(path+'/download/report').json()['vision_attempted_pages'] == [2]
        base = path+'/proof'
        page = c.get(base+'/pages/1').json()
        book = c.get(base).json()
        text = next(b for b in page['blocks'] if b['text'] == 'Book 782')
        text['text'] = 'Proofreading 981'
        rev = c.put(base, json={**book, **page}).json()['revision']
        assert c.post(base+'/export', json={'revision':rev, 'pdf_mode':'bad'}).status_code == 400
        for mode in ('preserve','edited','all'):
            query = '?pdf_mode='+mode
            assert c.post(base+'/export', json={'revision':rev, 'pdf_mode':mode}).status_code == 202
            assert wait_done(c, base+'/export'+query)['pdf_mode'] == mode
            download = f'{base}/exports/{rev}/pdf{query}'
            with fitz.open(stream=c.get(download).content, filetype='pdf') as pdf:
                assert pdf.page_count == 3
                assert ('981' in pdf[0].get_text()) == (mode != 'preserve')
        assert len(c.get(base).json()['exports']) == 3
        assert len(calls) == 4
    with TestClient(create_app(home, tmp_path/'noenv'), base_url='http://localhost') as c:
        for mode in ('preserve','edited','all'):
            assert c.get(f'{base}/export?pdf_mode={mode}').json()['status'] == 'done'
        assert len(calls) == 4


def test_restart_then_explicit_resume_uses_completed_pages(tmp_path, monkeypatch, gateway):
    """Simulate a process death with page 1 committed and the job still running."""
    from ebkit.conversion.pipeline import convert
    from ebkit.web.job_state import save_job

    for key in ('API_KEY', 'API_URL'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('EBKIT_LAYOUT_DIR', str(tmp_path / 'nomodel'))
    monkeypatch.setenv('EBKIT_FORMULA_DIR', str(tmp_path / 'nomodel'))
    url, calls = gateway
    config = {'ocr': {'engine':'remote', 'fallback':True}, 'vision': {'api_url':url, 'model':'test'}}
    home = tmp_path / 'workbench'
    ident = 'a' * 32
    folder = home / 'jobs' / ident
    partial = folder / 'converting'
    partial.mkdir(parents=True)
    source = folder / 'input.zip'
    with ZipFile(source, 'w') as z:
        for n in range(3):
            z.writestr(f'{n}.png', _image('Book 782'))
    save_job(folder, dict(id=ident, name='part.zip', status='running', stage='测试中断', progress=15,
                          created_at='2026-01-01T12:00:00+00:00', error=None, report=None))

    def stop_after_one(_pct, stage):
        if '提取文字 2 /' in stage:
            raise InterruptedError

    with pytest.raises(InterruptedError):
        convert(source, partial, 'part.zip', config, stop_after_one,
                checkpoint_dir=folder/'checkpoints', layout_engine='rules')
    damaged = home / 'jobs' / ('b' * 32)
    damaged.mkdir()
    (damaged/'job.json').write_text('{')
    assert len(calls) == 1
    with TestClient(create_app(home, tmp_path/'noenv'), base_url='http://localhost', headers={'X-Ebkit':'1'}) as c:
        rows = {j['id']: j for j in c.get('/api/jobs').json()['jobs']}
        assert rows[ident]['status'] == 'failed' and rows[damaged.name]['damaged']
        assert len(calls) == 1
        c.headers['X-Ebkit-Settings'] = c.get('/api/settings').json()['revision']
        c.headers['X-Ebkit-Settings'] = c.put('/api/settings', json=config).json()['revision']
        retry = f'/api/jobs/{ident}/retry'
        assert c.post(retry).status_code == 400
        assert c.post(retry, headers={'X-Ebkit-Confirm-Remote':'1'}).status_code == 200
        result = wait_for_job(c, ident)
        assert result['vision_calls'] == 2 and result['checkpoints']['reused']['ocr'] == 1
        assert len(calls) == 3 and not partial.exists()
        assert json.loads((folder/'output'/'report.json').read_bytes())['vision_attempted_pages'] == [2, 3]


# Keep API tests runnable without Playwright installed.
try:
    import playwright.sync_api as pw
except ImportError:
    pw = None
else:
    from tests.e2e.test_proof_regions import editor


@pytest.mark.skipif(pw is None, reason='需要 Playwright')
def test_incremental_dialog_and_hybrid_selection(editor, monkeypatch, tmp_path):
    # This is a routing and layout test. Keep host-specific multi-GB models out
    # of the disposable browser worker, including when installed locally.
    monkeypatch.setenv('EBKIT_OCR_DIR', str(tmp_path / 'no-specialist'))
    page = editor
    page.goto(page.url.split('/proof/')[0])
    page.wait_for_selector('#mode.ready')
    page.click('#open-settings')
    page.select_option('#ocr-engine','hybrid')
    pw.expect(page.locator('#ocr-info')).to_contain_text('本机')
    page.check('#ocr-resident')
    page.click('#save')
    pw.expect(page.locator('#mode')).to_contain_text('智能混合')
    page.reload()
    page.wait_for_selector('#mode.ready')
    page.click('#open-settings')
    assert page.locator('#ocr-resident').is_checked()
    page.keyboard.press('Escape')
    page.set_viewport_size({'width':390, 'height':844})
    page.get_by_role('button', name='增量转换').click()
    page.fill('#resume-pages', '3')
    page.click('#resume-accept')
    assert page.locator('#resume').is_visible()
    page.fill('#resume-pages', '1')
    with page.expect_response('**/incremental') as response:
        page.click('#resume-accept')
    assert response.value.status == 202 and response.value.json()['refresh_pages'] == [1]
    pw.expect(page.locator('.proof-link')).to_have_count(2, timeout=35000)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
