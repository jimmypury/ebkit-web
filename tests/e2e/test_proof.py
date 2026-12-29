"""校订使用临时构造的 PDF，验证真实工作进程、历史任务和导出的两个版本。"""
import io
import time
import zipfile
from copy import deepcopy
from xml.etree import ElementTree as ET

import fitz
import pytest

pytest.importorskip('fastapi')
pytest.importorskip('rapidocr_onnxruntime')
from fastapi.testclient import TestClient
from ebkit.web.server import create_app
from tests.fixtures.illustrated import illustrated_book


@pytest.fixture
def desk(tmp_path, monkeypatch):
    root = tmp_path / 'library'
    monkeypatch.setenv('EBKIT_LAYOUT_DIR', str(tmp_path / 'no_weights'))
    monkeypatch.delenv('API_URL', raising=False)
    monkeypatch.delenv('API_KEY', raising=False)
    with TestClient(create_app(root, tmp_path / 'empty'), base_url='http://localhost',
                    headers={'X-Ebkit': '1'}) as c:
        c.headers['X-Ebkit-Settings'] = c.get('/api/settings').json()['revision']
        pdf, _ = illustrated_book(tmp_path)
        resp = c.post('/api/jobs', files={'file': ('sample.pdf', pdf.read_bytes())})
        assert resp.status_code == 202, resp.text
        ident = resp.json()['id']
        task = '/api/jobs/' + ident
        wait_done(c, task)
        yield c, task + '/proof', root / 'jobs' / ident


def wait_done(client, url):
    until = time.monotonic() + 35
    while time.monotonic() < until:
        data = client.get(url).json()
        if data['status'] not in ('queued', 'running'):
            assert data['status'] == 'done', data
            return data
        time.sleep(.05)
    pytest.fail('后台任务超时')


def page_data(c, base, page=1):
    summary = c.get(base).json()
    resp = c.get(f'{base}/pages/{page}')
    assert resp.status_code == 200, resp.text
    return {**summary, **resp.json()}


def test_visual_corrections_roundtrip(desk):
    c, base, folder = desk
    assert c.get('/proof/' + folder.name).status_code == 200
    original = {p.name: p.read_bytes() for p in (folder/'output').glob('book.*')}
    first = page_data(c, base)
    assert first['total'] == 2 and first['revision'] == 0
    assert c.get(base + '/pages/1/image').content.startswith(b'\xff\xd8')
    assert c.get(base + '/pages/3/image').status_code == 400
    assert c.get(base + '/pages/0').status_code == 400
    assert c.get(base + '/exports/0/pdf').status_code == 404
    assert all(0 <= b['box'][1] < b['box'][3] <= 1000 for b in first['blocks'])
    para = next(b for b in first['blocks'] if b['kind']=='paragraph')
    assert para['box'][3]-para['box'][1] > 40  # 同一段落的三行不能只框最后一行。
    para.update(text='Corrected <unsafe> & ready', kind='quote')
    first['title'] = 'Proof edition'
    first['author'] = 'A. Reader'
    first['reviewed'] = True
    first['toc'] = [[1, 'Chapter 1', 1], [2, 'Field data', 2]]
    pic = next(b for b in first['blocks'] if b['kind']=='figure')
    pic.update(box=[100, 270, 330, 490], text='Revised view')
    first['blocks'].append(dict(id='note-1', box=[40, 910, 445, 935], kind='footnote', text='Footnote 42'))
    result = c.put(base, json=first)
    assert result.status_code == 200, result.text
    assert result.json()['revision']==1 and result.json()['reviewed_pages']==[1]
    assert c.put(base, json=first).status_code == 409
    assert page_data(c, base)['blocks'] == result.json()['blocks']
    second = page_data(c, base, 2)
    grid = next(b for b in second['blocks'] if b['kind']=='table')
    grid['rows'][1][1]['text'] = 'Revised 17'
    assert c.put(base, json=second).status_code == 200
    assert c.post(base + '/export',json={'revision':1}).status_code == 409
    assert c.post(base + '/export',json={'revision':2}).status_code == 202
    wait_done(c,base+'/export')
    download = base+'/exports/2/'
    with fitz.open(stream=c.get(download+'pdf').content, filetype='pdf') as pdf:
        assert pdf.metadata['title']=='Proof edition' and pdf.metadata['author']=='A. Reader'
        assert pdf.get_toc()==first['toc']
        assert '河道' in pdf[0].get_text()
    epub = c.get(download+'epub').content
    with zipfile.ZipFile(io.BytesIO(epub)) as z:
        docs=[ET.fromstring(z.read(n)) for n in z.namelist() if n.startswith('OEBPS/text/')]
        text = ''.join(''.join(d.itertext()) for d in docs)
        assert 'Corrected <unsafe> & ready' in text and 'Footnote 42' in text
        assert 'Revised 17' in text and '⟦' not in text
        assert any(d.findtext('.//{*}sup')=='2' for d in docs)
        img=next(d.find('.//{*}img') for d in docs if d.find('.//{*}img') is not None)
        assert img.get('alt')=='Revised view'
        crop=fitz.Pixmap(z.read('OEBPS/'+img.get('src').removeprefix('../')))
        assert .66 < crop.width/crop.height < .87
    report = c.get(download+'report').json()
    assert report['remote_calls']==0 and report['edited_pages']==[1,2]
    assert c.post(base+'/reset', json={'revision':2,'page':1}).json()['edited_pages']==[2]
    assert c.post(base+'/export',json={'revision':3}).status_code==202
    wait_done(c,base+'/export')
    assert c.get(base).json()['exports']==[{'revision':3},{'revision':2}]
    assert c.get(download+'epub').content == epub
    assert {p.name:p.read_bytes() for p in (folder/'output').glob('book.*')} == original


def test_old_task_local_recovery_and_invalid_inputs(desk):
    c, base, folder = desk
    saved = folder/'output'/'semantic'/'1.json'
    assert saved.is_file()
    saved.rename(saved.with_suffix('.original'))
    data = page_data(c, base)
    assert saved.is_file() and len(data['blocks']) > 2
    assert not any('image' in b or 'scripts' in b for b in data['blocks'])
    for bad in ([0,0,1001,200], [-1,0,80,80], [4,4,1,1], [False,2,20,30]):
        change = deepcopy(data)
        change['blocks'][0]['box'] = bad
        assert c.put(base,json=change).status_code==400
    for toc in ([], [[2,'x',1]], [[1,'x',3]], [[1,'x',1],[3,'y',1]]):
        assert c.put(base,json={**data,'toc':toc}).status_code==400
    assert c.get(base).json()['revision']==0
    data['blocks'][0]['image'] = '../../outside'
    assert 'image' not in c.put(base,json=data).json()['blocks'][0]
    assert c.get(base+'/exports/1/secret').status_code == 404
    assert c.put(base,json=data, headers={'X-Ebkit':'0'}).status_code==403


def test_extract_region_does_not_write_draft(desk):
    c, base, _ = desk
    original = page_data(c, base)
    para = next(b for b in original['blocks'] if 'measurement' in b['text'])
    for mode in ['pdf', 'ocr']:
        resp = c.post(base + '/pages/1/extract', json={'box': para['box'], 'mode': mode})
        assert resp.status_code == 200 and 'measurement' in resp.json()['text'].lower()
    assert page_data(c, base) == original
    for data in [{'box': para['box'], 'mode': 'remote'}, {'box': [0,10,-1,500], 'mode':'pdf'}]:
        assert c.post(base + '/pages/1/extract', json=data).status_code == 400


def test_same_page_toc_and_revision_reopen(desk):
    c, base, folder = desk
    data = page_data(c, base)
    data['blocks'][0].update(kind='heading', text='One', level=1)
    data['blocks'][1].update(kind='heading', text='Two', level=2)
    data['toc'] = [[1, 'One', 1], [2, 'Two', 1], [1, 'End', 2]]
    next(b for b in data['blocks'] if 'measurement' in b['text'])['excluded'] = True
    assert c.put(base, json=data).status_code == 200
    assert c.post(base + '/export', json={'revision': 1}).status_code == 202
    wait_done(c, base+'/export')
    with zipfile.ZipFile(io.BytesIO(c.get(base+'/exports/1/epub').content)) as z:
        nav = ET.fromstring(z.read('OEBPS/nav.xhtml'))
        hrefs = [x.get('href') for x in nav.findall('.//{*}a')]
        assert hrefs[0] != hrefs[1] and '#heading-' in hrefs[1]
        assert 'measurement' not in z.read('OEBPS/text/page-0001.xhtml').decode()
    with TestClient(create_app(folder.parents[1], folder/'absent'), base_url='http://localhost') as other:
        assert other.get(base).json()['exports'] == [{'revision': 1}]
        assert other.get(base+'/pages/1').json()['blocks'][0]['text'] == 'One'


def test_local_formula_preview_confirm_and_image_fallback(desk):
    pytest.importorskip('ziamath')
    c, base, folder = desk
    data = page_data(c, base, 2)
    endpoint = base + '/pages/2/formula'
    formula = next(b for b in data['blocks'] if b['kind'] == 'formula')
    coords = {'box': formula['box'], 'inline': False}
    response = c.post(endpoint, json={**coords, 'action': 'source'}).json()
    assert list(response) == ['source_png'] and response['source_png'].startswith('iVBOR')
    assert c.post(endpoint, json={**coords, 'action': 'render', 'latex': 'x'*2001}).status_code == 400
    for latex in (r'\input{bad}', r'\frac{broken}'):
        failed = c.post(endpoint, json={**coords, 'action': 'render', 'latex': latex}).json()
        assert failed['status'] == 'failed' and not failed['mathml'] and not failed['rendered_png']
    latex = r'v=\frac{12\,\mathrm{m}}{15\,\mathrm{s}}=0.8\,\mathrm{m/s}'
    reply = c.post(endpoint, json={**coords, 'action': 'render', 'latex': latex}).json()
    assert reply['latex'] == latex and reply['rendered_png'].startswith('iVBOR')
    assert 0 <= reply['score'] <= 1 and '<mfrac' in reply['mathml']
    assert c.get(base).json()['revision'] == 0
    formula['formula'] = dict(latex=latex, mode='mathml', score=1, mathml='<script>unsafe()</script>')
    saved = c.put(base, json=data).json()
    assert saved['revision']==1 and 'unsafe()' not in str(saved)
    assert c.post(base+'/export',json={'revision':1}).status_code==202
    assert wait_done(c,base+'/export')['has_formulas']
    download = base + '/exports/1/'
    with zipfile.ZipFile(io.BytesIO(c.get(download+'epub').content)) as z:
        root = ET.fromstring(z.read('OEBPS/text/page-0002.xhtml'))
        assert root.findtext('.//{*}annotation') == latex
        assert root.find('.//{*}figure[@class="formula"]/{*}img') is not None
    with zipfile.ZipFile(io.BytesIO(c.get(download+'formulas').content)) as z:
        import json
        report = json.loads(z.read('formulas.json'))
        assert report[0]['status'] == 'confirmed' and report[0]['epub'] == 'mathml'
        assert z.read(report[0]['id']+'/expression.tex').decode().strip() == latex
    second = page_data(c, base, 2)
    next(b for b in second['blocks'] if b['kind']=='formula')['formula']={'mode':'image','latex':latex}
    assert c.put(base, json=second).json()['revision']==2
    assert c.post(base+'/export',json={'revision':2}).status_code==202
    wait_done(c, base+'/export')
    assert c.get(base+'/exports/2/report').json()['formula_summary']['mathml']==0
    assert c.get(download+'report').json()['formula_summary']['mathml']==1
    assert sorted(c.get(base).json()['formula_exports']) == [1,2]
