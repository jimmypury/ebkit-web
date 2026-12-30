"""Real app and workers against a loopback-only OpenAI-compatible test double."""
import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from zipfile import ZipFile

import fitz
import pytest

pytest.importorskip('fastapi')
pytest.importorskip('rapidocr_onnxruntime')
from fastapi.testclient import TestClient

from ebkit.web.server import create_app
from tests.integration.test_web_conversion import _image


@pytest.fixture
def gateway():
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['content-length'])))
            image = payload['messages'][-1]['content'][-1]['image_url']['url']
            data = base64.b64decode(image.split(',')[1])
            pix = fitz.Pixmap(data)
            calls.append((self.path, payload['model'], pix.width, pix.height, self.headers.get('Authorization')))
            value = {'lines':[{'text':'Book 782', 'box':[100,100,510,215]}]}
            body = json.dumps({'choices':[{'message':{'content':json.dumps(value)}}]}).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1',0),Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/v1', calls
        finally:
            server.shutdown()
            thread.join(2)


def wait_for_job(client, ident):
    until = time.monotonic() + 40
    while time.monotonic() < until:
        state = client.get('/api/jobs/'+ident).json()
        if state['status'] not in ('queued','running'):
            assert state['status']=='done', state
            return state['report']
        time.sleep(.05)
    pytest.fail('转换超时')


def test_remote_selected_explicitly_and_crop_requires_confirmation(tmp_path,monkeypatch,gateway):
    for key in ('API_KEY','API_URL'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('EBKIT_LAYOUT_DIR',str(tmp_path/'models'))
    url, calls = gateway
    with TestClient(create_app(tmp_path/'data',tmp_path/'empty'), base_url='http://localhost',
                    headers={'X-Ebkit':'1'}) as c:
        before = c.get('/api/settings').json()
        assert before['ocr']['engine']=='rapidocr'
        assert {x['id'] for x in before['ocr']['engines']} == {'rapidocr','remote','deepseek-ocr-2','glm-ocr','hybrid'}
        c.headers['X-Ebkit-Settings'] = before['revision']
        vision = {'api_url':url,'api_key':'not-a-key','model':'my-vision'}
        probe = c.post('/api/test/ocr', json={'engine':'remote','vision':vision})
        assert probe.status_code==200 and probe.json()['ok']
        assert c.get('/api/settings').json()==before
        assert calls==[('/v1/chat/completions','my-vision',480,150,'Bearer not-a-key')]
        save = c.put('/api/settings',json={'ocr':{'engine':'remote'},'vision':vision})
        assert save.status_code==200 and 'not-a-key' not in save.text and save.json()['vision']['enabled']
        revision=save.json()['revision']
        c.headers['X-Ebkit-Settings']=revision
        data=BytesIO()
        with ZipFile(data, 'w') as z:
            z.writestr('one.png',_image('Test'))
        ident=c.post('/api/jobs',files={'file':('images.zip',data.getvalue())}).json()['id']
        job=wait_for_job(c,ident)
        assert job['ocr_summary']['used']=={'remote':1} and len(calls)==2
        task='/api/jobs/'+ident
        report=c.get(task+'/download/report')
        assert 'not-a-key' not in report.text and url not in report.text
        extract=task+'/proof/pages/1/extract'
        body={'mode':'ocr','engine':'remote','box':[100,100,400,200],'revision':revision}
        assert c.post(extract,json=body).status_code==400
        assert c.post(extract,json={**body,'confirm_remote':1}).status_code==400
        assert c.post(extract,json={**body,'confirm_remote':True,'revision':'stale'}).status_code==409
        assert c.post(extract,json={**body,'mode':'pdf','confirm_remote':True}).status_code==200
        local=c.post(extract,json={'mode':'ocr','box':body['box']})
        assert local.json()['engine']=='rapidocr' and len(calls)==2
        preview=c.post(extract,json={**body,'confirm_remote':True})
        assert preview.json()['engine']=='remote' and preview.json()['text']=='Book 782'
        assert len(calls)==3 and calls[2][2] < calls[1][2] and calls[2][3] < calls[1][3]
        assert c.get(task+'/proof').json()['revision']==0
        reflow=c.post(task+'/reflow').json()['id']
        assert wait_for_job(c,reflow)['ocr_summary']['engine']=='rapidocr'
        assert len(calls)==3
        assert c.post('/api/test/ocr', json={'engine':'rapidocr'}).json()['ok']
        saved=c.put('/api/settings',json={'ocr':{'engine':'rapidocr'}}).json()
        assert not saved['vision']['enabled'] and saved['vision']['key_set']
        body.update(confirm_remote=True,revision=saved['revision'])
        assert c.post(extract,json=body).status_code==400 and len(calls)==3
