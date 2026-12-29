"""公式模型、原图后备、校订保存、离线安装与实际 EPUB 回读。"""
import json
import zipfile
from xml.etree import ElementTree as ET

import fitz
import pytest

pytest.importorskip('ziamath')
pytest.importorskip('rapidocr_onnxruntime')
pytest.importorskip('fastapi')

from ebkit.conversion import formula_model as model
from ebkit.conversion.epub import write_epub
from ebkit.conversion.formula import FormulaBook, clean_prediction
from ebkit.conversion.layout_model import status
from ebkit.conversion.math_render import render_latex
from ebkit.conversion.pipeline import convert, _verify_epub
from ebkit.conversion.proof import snapshot, _restore
from ebkit.web.proof_store import validate_blocks, _inline_candidates
from tests.fixtures.math_book import math_book


def test_formula_model_install_integrity(tmp_path, monkeypatch):
    monkeypatch.setenv('EBKIT_FORMULA_DIR', str(tmp_path / 'models'))
    source = tmp_path / 'files'
    source.mkdir()
    (source / 'encoder_model.onnx').write_bytes(b'bad')
    with pytest.raises(model.FormulaModelError):
        model.install(source)
    assert not model.installed() and not list(model.model_dir().iterdir())
    _, png = render_latex('x^2')
    engine = FormulaBook()
    assert engine.evaluate(png)[0]['status'] == 'unavailable'
    manual, image = engine.evaluate(png, latex='x^2', mode='mathml')
    assert manual['status'] == 'confirmed' and image and manual['mathml']
    assert engine.evaluate(png, latex=r'\input{missing}', mode='mathml')[0]['status']=='failed'


def test_model_text_cleanup_only_touches_formatting():
    assert clean_prediction(r'0 . 8 \textrm { s }') == r'0.8 \textrm{s}'
    assert clean_prediction(r'\begin { matrix }') == r'\begin{matrix}'


def test_second_recognition_must_preserve_signs():
    source = render_latex('a+b')[1]
    engine = FormulaBook()
    engine.available = True
    values = iter([('a+b', .999), ('a-b', .999)])
    engine.reader = type('Inconsistent', (), {'recognize': lambda self, data: next(values)})()
    result, _ = engine.evaluate(source)
    assert result['score'] == 1 and not result['roundtrip_match']
    assert result['status'] == 'review'


def test_disagreement_is_image_and_preserves_candidates(tmp_path, monkeypatch):
    _, png = render_latex(r'\frac{a+b}{c}')
    image = tmp_path / 'src.png'
    image.write_bytes(png)
    engine = FormulaBook()
    engine.available = True
    engine.reader = type('Wrong', (), {'recognize': lambda self, data: ('z = 8', .999)})()
    blocks = [{'kind':'formula','image':image}]
    engine.process(blocks,1)
    report = engine.finish(tmp_path, [])
    assert report['formula_summary']['review_pages'] == [1]
    assert report['formulas'][0]['status'] == 'review'
    with zipfile.ZipFile(tmp_path/'formulas.zip') as z:
        assert z.testzip() is None
        assert any(x.endswith('/rendered.png') for x in z.namelist())
        assert json.loads(z.read('formulas.json'))[0]['epub'] == 'image'
    target = tmp_path / 'out.epub'
    write_epub(target,title='test',author='',pages=[{'blocks':blocks,'text':''}],toc=[[1,'test',1]])
    _verify_epub(target,1,[[1,'test',1]],0)


def test_inline_manual_edit_uses_original_clip_not_client_xml(tmp_path):
    with fitz.open() as doc:
        page = doc.new_page(width=350, height=200)
        page.insert_text((55,85), 'x = y',fontsize=20)
        box = fitz.Rect(50,60,140,95)
        original = snapshot(tmp_path, page, [{'kind':'paragraph','box':box,'text':'Formula \ue000 here.',
                             'scripts':{'\ue000':('math',{'box':box,'em':4})}}])
        import copy
        blocks=copy.deepcopy(original['blocks'])
        candidate = blocks[0]['inline_formulas'][0]
        candidate['box']=[0,0,1000,1000]
        candidate['formula']={'mode':'mathml','latex':'x=y','mathml':'<script>broken</script>', 'score':1}
        safe=validate_blocks(blocks, original)
        assert safe[0]['inline_formulas'][0]['box'] != candidate['box']
        assert 'mathml' not in safe[0]['inline_formulas'][0]['formula']
        result = _restore(page,safe,original['inline'],tmp_path)
        engine=FormulaBook();engine.process(result['blocks'],1)
        record=engine.finish(tmp_path,[])['formulas'][0]
        assert record['inline'] and record['epub']=='mathml' and 'script' not in record['mathml']
        assert ET.fromstring(record['mathml']).get('display')=='inline'
        legacy=[{'kind':'paragraph','text':blocks[0]['text']}]
        _inline_candidates(legacy,original)
        assert legacy[0]['inline_formulas'][0]['token']==candidate['token']


@pytest.mark.skipif(not model.installed(), reason='未安装 Pix2Text 专用模型')
def test_real_onnx_recognition():
    reader = model.FormulaReader()
    for latex, required in [(r'E=mc^2',['E','=','m','c','^','2']), (r'\frac{a+b}{c}',['\\frac','a+b','c']),
                            (r'\sqrt{x^2+y^2}', ['\\sqrt','x','y','+'])]:
        _, png=render_latex(latex)
        value, score=reader.recognize(png)
        assert all(s in value.replace(' ', '') for s in required), value
        assert 0 < score <= 1


@pytest.mark.skipif(not model.installed() or status()['active']=='rules', reason='需安装公式和版面模型')
def test_real_model_full_book(tmp_path):
    src=tmp_path/'math.pdf'
    math_book(src)
    report=convert(src,tmp_path,src.name,{},lambda *_:None)
    assert report['formula_summary']['total']==4
    assert report['formula_summary']['mathml'] >= 2
    assert report['vision_calls']==report['decision_calls']==0
    with zipfile.ZipFile(tmp_path/'formulas.zip') as z:
        assert len([x for x in z.namelist() if x.endswith('.mml')])==4
        assert len([x for x in z.namelist() if x.endswith('.tex')])==4
        for item in report['formulas']:
            data = z.read(item['id']+'/expression.mml')
            assert ET.fromstring(data).findtext('.//{*}annotation')==item['latex']
