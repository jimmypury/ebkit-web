"""模型适配、区域合并和用户选择的离线回归。可用本地权重时额外执行真实推理。"""
import hashlib

import fitz
import pytest

pytest.importorskip('rapidocr_onnxruntime')
pytest.importorskip('httpx')

from ebkit.conversion import layout_model as lm
from ebkit.conversion.layout import _simple_table
from ebkit.conversion.pipeline import _render
from ebkit.conversion.region_fusion import fuse, text_hints
from ebkit.web.settings import Settings
from tests.fixtures.illustrated import illustrated_book


def test_offline_install_and_bad_checksum(tmp_path, monkeypatch):
    monkeypatch.setenv('EBKIT_LAYOUT_DIR', str(tmp_path / 'engine'))
    src = tmp_path / 'source.onnx'
    src.write_bytes(b'model')
    monkeypatch.setitem(lm.MODELS, lm.PP, ('pp.onnx', hashlib.sha256(b'model').hexdigest(), 5))
    assert lm.status()['active'] == 'rules'
    installed = lm.install(lm.PP, src)
    assert lm.status()['active'] == lm.PP and lm.verified(lm.PP)
    installed.write_bytes(b'other')
    src.write_bytes(b'wrong')
    with pytest.raises(ValueError):
        lm.install(lm.PP, src)
    assert installed.read_bytes() == b'other'
    warnings = []
    engine = lm.LayoutReader(lm.PP, warnings)
    assert engine.engine == 'rules' and warnings and engine.pages == 0


@pytest.mark.parametrize('name', [lm.PP, lm.YOLO])
def test_real_specialist_model_when_installed(name, tmp_path):
    if not lm.weights(name).exists():
        pytest.skip('本地未安装该权重')
    pdf, _ = illustrated_book(tmp_path)
    reader = lm.LayoutReader(name, [])
    with fitz.open(pdf) as doc:
        illustrations = reader.detect(doc[0], _render)
        facts = reader.detect(doc[1], _render)
    assert any(x.label == 'image' and x.box.contains((200, 300)) for x in illustrations)
    assert any(x.label == 'table' and x.box.contains((150, 250)) for x in facts)
    assert any(x.label == 'display_formula' and x.box.contains((200, 490)) for x in facts)
    assert reader.pages == 2 and not reader.warnings


def test_cover_text_and_adjacent_graphs():
    rect = fitz.Rect(0, 0, 600, 800)
    predictions = [lm.Detection('chart', .93, fitz.Rect(x, 300, x+130, 400)) for x in [80, 225, 370]]
    predictions += [lm.Detection('text', .88, fitz.Rect(80, y, 490, y+24)) for y in (40, 70, 100)]
    regions = [('table', fitz.Rect(76, 34, 500, 130)), ('figure', fitz.Rect(70, 293, 510, 410)),
               ('figure', fitz.Rect(160, 760, 440, 778))]
    fused = fuse(regions, predictions, rect, [], False)
    assert len(fused) == 3
    assert all(k == 'figure' and box.width == 130 for k, box, _, _ in fused)


def test_text_and_footer_are_not_pictures():
    rect = fitz.Rect(0, 0, 600, 800)
    preds = [lm.Detection('footer', .84, fitz.Rect(40, 755, 500, 793)),
             lm.Detection('text', .86, fitz.Rect(45, 40, 555, 590))]
    lines = [('Body text', 12, fitz.Rect(50, 110, 430, 130)),
             ('Page 1', 10, fitz.Rect(155, 768, 201, 781))]
    assert not fuse([('figure', fitz.Rect(110, 120, 207, 147))], preds, rect, lines, True)
    body, _, groups = text_hints(lines, preds, rect, [])
    assert body == lines[:1] and groups == [preds[1].box]


def test_scan_border_connected_to_footer_keeps_prose():
    rect = fitz.Rect(0, 0, 600, 840)
    preds = [lm.Detection('text', .85, fitz.Rect(80, 650, 417, 682))]
    assert fuse([('figure', fitz.Rect(4, 645, 597, 837))], preds, rect, [], True) == []


def test_cell_spans_and_wrapped_contents():
    with fitz.open() as doc:
        p = doc.new_page()
        for x in [80, 205, 390]:
            p.draw_line((x, 100), (x, 255))
        for y in [100, 150, 200, 255]:
            p.draw_line((205 if y == 200 else 80, y), (390, y))
        for x, y, t in [(86, 123, 'Site'), (211, 123, 'Depth'), (87, 177, 'North'),
                        (211, 169, 'Average'), (211, 183, 'reading'), (211, 221, '24')]:
            p.insert_text((x, y), t, fontsize=10)
        rows = _simple_table(p, fitz.Rect(80, 100, 390, 255))
        assert rows and rows[1][0]['rowspan'] == 2
        assert rows[1][1]['text'] == 'Average reading' and rows[2][0]['text'] == '24'


def test_layout_selection_persists_without_exporting_remote_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv('EBKIT_LAYOUT_DIR', str(tmp_path / 'empty'))
    env = tmp_path / 'noenv'
    settings = Settings(tmp_path, env)
    assert settings.public()['layout']['active'] == 'rules'
    with pytest.raises(ValueError):
        settings.save({'layout': {'engine': lm.PP}})
    settings.save({'layout': {'engine': 'rules'}})
    assert Settings(tmp_path, env).snapshot(local=True) == {'layout_engine': 'rules'}
