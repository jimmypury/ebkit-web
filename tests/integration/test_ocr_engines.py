"""Engine selection, local-only fallback and real optional GGUF smoke tests."""
import json
import zipfile

import fitz
import pytest

pytest.importorskip('rapidocr_onnxruntime')
pytest.importorskip('httpx')

from ebkit.conversion import models, ocr, ocr_model
from ebkit.conversion.ingest import InputError
from ebkit.conversion.pipeline import convert
from ebkit.web.settings import Settings
from tests.integration.test_web_conversion import _image


def test_legacy_settings_migrate_without_secret_or_routing_changes(tmp_path, monkeypatch):
    monkeypatch.setenv('API_KEY', 'test-only-hidden')
    monkeypatch.setenv('API_URL', 'https://example.org/v1')
    settings = Settings(tmp_path, tmp_path/'missing')
    assert settings.public()['ocr']['engine'] == 'rapidocr'
    assert 'vision' not in settings.snapshot()
    initial = settings.save({'vision': {'enabled': True}, 'decision': {'enabled': True}})
    assert initial['ocr']['engine']=='remote'
    legacy = json.loads(settings.path.read_bytes())
    legacy.pop('ocr')
    settings.path.write_text(json.dumps(legacy))
    migrated = Settings(tmp_path, tmp_path/'missing')
    previous = migrated.snapshot()
    assert migrated.public()['ocr']['engine'] == 'remote'
    assert migrated.snapshot(local=True) == {'layout_engine':'auto'}
    local = migrated.save({'ocr':{'engine':'rapidocr'}})
    assert not local['vision']['enabled'] and local['decision']['enabled']
    assert 'test-only-hidden' not in json.dumps(local) + migrated.path.read_text()
    assert previous['vision']['api_key'] == 'test-only-hidden' and previous['ocr']['engine']=='remote'
    assert 'vision' not in migrated.snapshot()
    assert Settings(tmp_path, tmp_path/'missing').public()['ocr']['engine']=='rapidocr'
    assert migrated.save({'ocr':{'engine':'remote'}})['vision']['enabled']
    with pytest.raises(models.ModelError):
        migrated.save({'vision':{'api_url':'https://example.net/v1'}})


def test_reject_invalid_or_missing_engine_and_do_not_change_revision(tmp_path, monkeypatch):
    monkeypatch.setenv('EBKIT_OCR_DIR', str(tmp_path/'absent'))
    s = Settings(tmp_path, tmp_path/'env')
    first = s.public()
    for bad in ({'engine':[]}, {'engine':'../fake'}, {'engine':'deepseek-ocr-2'},
                {'engine':'glm-ocr'}, {'fallback':1}, {'api_key':'abc'}, 'remote'):
        with pytest.raises(models.ModelError):
            s.save({'ocr':bad})
    with pytest.raises(models.ModelError):
        s.save({'ocr':{'engine':'rapidocr'}, 'vision':{'enabled':True}})
    assert first == s.public() and not s.path.exists()
    assert not any(o['available'] for o in first['ocr']['engines'] if o['id'] in ocr_model.BUNDLES)


def test_install_validates_entire_pair_and_rejects_same_size_corruption(tmp_path, monkeypatch):
    import hashlib
    src = tmp_path/'src'
    src.mkdir()
    monkeypatch.setenv('EBKIT_OCR_DIR', str(tmp_path/'models'))
    files = (('model.gguf', 3, hashlib.sha256(b'abc').hexdigest()),
             ('mmproj.gguf', 3, hashlib.sha256(b'def').hexdigest()))
    monkeypatch.setitem(ocr_model.BUNDLES, 'test', ocr_model.Bundle('test','unused','rev','OCR',files))
    (src/'model.gguf').write_bytes(b'abc')
    (src/'mmproj.gguf').write_bytes(b'XXX')
    with pytest.raises(models.ModelError):
        ocr_model.install('test',src)
    assert not ocr_model.installed('test')
    (src/'mmproj.gguf').write_bytes(b'def')
    folder = ocr_model.install('test',src)
    assert ocr_model.installed('test',checksum=True)
    (folder/'model.gguf').write_bytes(b'xyz')
    with pytest.raises(models.ModelError):
        ocr_model.LocalTranscriber('test')


def test_real_page_anchors_and_crop_take_different_paths(monkeypatch):
    anchors = [{'text':'HELLO', 'box':[10,12,200,35]}, {'text':'Year 2024','box':[32,51,260,87]}]
    def no_network(*args):
        pytest.fail('unexpected remote call')
    monkeypatch.setattr(models, 'recognize', no_network)
    monkeypatch.setattr(ocr_model, 'LocalTranscriber', lambda k: lambda img: 'Hello\nYear 2028')
    reader = ocr.Reader({'ocr':{'engine':'glm-ocr'}},lambda *_:anchors)
    result = reader.page(b'',300,200,3,[])
    # Missing confidence does not authorize an automatic rewrite. Keep both
    # alternatives for review, including the rejected number in the second row.
    assert result == [dict(anchors[0], original_text='HELLO', candidate='Hello',
                           engine='rapidocr', candidate_engine='glm-ocr', flags=['unscored_diff']),
                      dict(anchors[1], original_text='Year 2024', candidate='Year 2028',
                           engine='rapidocr', candidate_engine='glm-ocr', flags=['digit_conflict'])]
    assert reader.events[0]['uncertain'] == 2
    assert reader.events[0]['matched_lines']==1 and reader.events[0]['anchor_lines']==2
    assert reader.crop(b'',300,200)['text']=='Hello\nYear 2028'
    assert reader.report()['ocr_summary']['used']=={'glm-ocr':1}


def test_remote_failure_stops_requests_and_respects_strict_policy(tmp_path, monkeypatch):
    source=tmp_path/'scans.zip'
    with zipfile.ZipFile(source,'w') as z:
        for i in range(2):
            z.writestr(f'{i}.png', _image('Test 782'))
    calls = []
    def bad(*_):
        calls.append(1)
        raise models.ModelError('上游请求失败')
    monkeypatch.setattr(models, 'recognize', bad)
    cfg = {'ocr':{'engine':'remote','fallback':True}, 'vision':{'model':'vision', 'api_key':'sensitive'}}
    r=convert(source,tmp_path,source.name,cfg,lambda *_:None,layout_engine='rules')
    assert len(calls)==1 and r['vision_attempted_pages']==[1]
    assert r['ocr_summary']['used']=={'rapidocr':2} and r['ocr_summary']['fallback_pages']==[1,2]
    assert 'sensitive' not in json.dumps(r)
    cfg['ocr']['fallback']=False
    with pytest.raises(InputError,match='未允许回退'):
        convert(source,tmp_path,source.name,cfg,lambda *_:None,layout_engine='rules')


@pytest.mark.parametrize('engine', ['glm-ocr','deepseek-ocr-2'])
def test_optional_local_ocr_end_to_end(engine,tmp_path):
    if not (ocr_model.installed(engine) and ocr_model.runtime()):
        pytest.skip('未安装可选本机 OCR 运行时和权重')
    path = tmp_path/'sample.zip'
    with zipfile.ZipFile(path,'w') as z:
        z.writestr('scan.png',_image('Chapter 1 Sun'))
    config = {'ocr':{'engine':engine, 'fallback':False}}
    result=convert(path,tmp_path,path.name,config,lambda *_:None,layout_engine='rules')
    assert result['vision_calls']==0 and result['ocr_summary']['used']=={engine:1}
    assert result['ocr_details'][0]['matched_lines'] >= 1
    with fitz.open(tmp_path/'book.pdf') as pdf:
        assert 'valley' in pdf[0].get_text()
    with zipfile.ZipFile(tmp_path/'book.epub') as epub:
        assert b'valley' in epub.read('OEBPS/text/page-0001.xhtml')
