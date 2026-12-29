"""真实隔离工作进程和本地 API 测试。"""
import io
import time
import zipfile

import fitz
import pytest

pytest.importorskip('fastapi')
pytest.importorskip('httpx')
from fastapi.testclient import TestClient

from ebkit.web.server import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    for key in ('API_KEY', 'API_URL', 'VISION_MODEL', 'DECISION_MODEL'):
        monkeypatch.delenv(key, raising=False)
    env = tmp_path / '.env'
    env.write_text('API_URL=https://example.invalid/v1\nAPI_KEY=test-only-secret\n')
    with TestClient(create_app(tmp_path / 'private', env), base_url='http://localhost',
                    headers={'X-Ebkit': '1'}) as c:
        c.headers['X-Ebkit-Settings'] = c.get('/api/settings').json()['revision']
        yield c


def _wait(client, ident):
    until = time.monotonic() + 25
    while time.monotonic() < until:
        job = client.get('/api/jobs/' + ident).json()
        if job['status'] not in ('running', 'queued'):
            return job
        time.sleep(0.1)
    pytest.fail('任务超时')


def test_book_lifecycle(client):
    with fitz.open() as doc:
        doc.new_page().insert_text((40, 80), 'Readable content on the first page.')
        payload = doc.tobytes()
    assert client.get('/').status_code == 200
    assert client.get('/static/app.js').status_code == 200
    headers = {'X-Ebkit-Upload': 'a' * 32}
    result = client.post('/api/jobs', files={'file': ('../笔记.pdf', payload)}, headers=headers)
    assert result.status_code == 202 and result.json()['name'] == '笔记.pdf'
    ident = result.json()['id']
    repeated = client.post('/api/jobs', files={'file': ('../笔记.pdf', payload)}, headers=headers)
    assert repeated.json()['id'] == ident and len(client.get('/api/jobs').json()['jobs']) == 1
    task = '/api/jobs/' + ident
    job = _wait(client, ident)
    assert job['status'] == 'done', job
    assert job['report']['text_pages'] == 1
    assert job['report']['warnings']
    with fitz.open(stream=client.get(task + '/download/pdf').content, filetype='pdf') as doc:
        assert 'Readable content' in doc[0].get_text() and doc.get_toc()[0][2] == 1
    assert zipfile.is_zipfile(io.BytesIO(client.get(task + '/download/epub').content))
    assert client.get(task + '/download/report').json()['pages'] == 1
    assert client.get(task + '/download/input').status_code == 404
    assert client.post(task + '/retry').status_code == 409
    # 本地重排不受远程设置影响，删除原任务也不会破坏新任务的书页。
    assert client.put('/api/settings', json={'decision': {'enabled': True}}).status_code == 200
    new = client.post(task + '/reflow').json()
    assert new['id'] != ident and new['local_reflow']
    assert client.delete(task).status_code == 200
    assert client.get(task).status_code == 404
    assert _wait(client, new['id'])['status'] == 'done'
    report = client.get('/api/jobs/' + new['id'] + '/download/report').json()
    assert report['models'] == {} and report['epub_layout']['figure'] == 0


def test_auth_boundaries_and_key_isolation(client, tmp_path):
    assert client.get('/api/settings', headers={'Host': 'bogus.invalid'}).status_code == 400
    assert client.put('/api/settings', json={}, headers={'Origin': 'https://bogus.invalid'}).status_code == 403
    assert client.put('/api/settings', json={}, headers={'X-Ebkit': '0'}).status_code == 403
    assert client.get('/.env').status_code == 404
    assert client.get('/static/../settings.json').status_code == 404
    response = client.get('/api/settings')
    assert response.json()['vision']['key_set'] and 'test-only-secret' not in response.text
    assert not response.json()['vision']['enabled']
    change = {'enabled': True, 'api_url': 'https://example.net/v1', 'model': 'test'}
    assert client.put('/api/settings', json={'vision': change}).status_code == 400
    change['api_key'] = 'new-private-key'
    response = client.put('/api/settings', json={'vision': change, 'decision': {'enabled': True}})
    assert response.status_code == 200 and 'new-private-key' not in response.text
    # 其他标签页仍显示本地模式，不能以新模型替旧页面提交的书发起付费请求。
    assert client.post('/api/jobs', files={'file': ('x.pdf', b'%PDF-1.7')}).status_code == 409
    assert client.put('/api/settings', json={'decision': {'enabled': False}}).status_code == 409
    client.headers['X-Ebkit-Settings'] = response.json()['revision']
    settings = tmp_path / 'private' / 'settings.json'
    assert settings.stat().st_mode & 0o077 == 0
    assert 'test-only-secret' not in settings.read_text()
    assert client.put('/api/settings', json={'vision': {'api_url': 'http://example.org'}}).status_code == 400
    cleared = client.put('/api/settings', json={'vision': {'enabled': False, 'clear_key': True}})
    assert cleared.json()['vision']['key_set'] is False
    assert cleared.json()['decision']['key_set'] is True


def test_failure_cancellation_and_retry(client):
    assert client.post('/api/jobs', files={'file': ('x.pdf', b'not PDF')}).status_code == 400
    assert client.post('/api/jobs', files={'file': ('x.txt', b'hello')}).status_code == 400
    response = client.post('/api/jobs', files={'file': ('x.pdf', b'%PDF-1.7\ncorrupt')})
    ident = response.json()['id']
    task = '/api/jobs/' + ident
    assert client.post(task + '/cancel').status_code == 200
    assert _wait(client, ident)['status'] == 'cancelled'
    assert client.post(task + '/retry').status_code == 200
    failed = _wait(client, ident)
    assert failed['status'] == 'failed' and 'PDF' in failed['error']
    assert client.get(task + '/download/pdf').status_code == 404
