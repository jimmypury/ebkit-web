"""The model wizard supports discovery and offline setup before pip install."""
import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ebkit.conversion import layout_model, ocr_model

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def launch(tmp_path, monkeypatch):
    folder = tmp_path / 'models'
    monkeypatch.setenv('EBKIT_LAYOUT_DIR', str(folder))
    monkeypatch.setenv('EBKIT_FORMULA_DIR', str(folder))
    monkeypatch.setenv('EBKIT_OCR_DIR', str(folder / 'ocr'))
    monkeypatch.delenv('EBKIT_MTMD_CLI', raising=False)

    def run(*args, answers='', code=0):
        proc = subprocess.run([sys.executable, '-S', str(ROOT / 'init.py'), *args],
                              cwd=tmp_path, input=answers, capture_output=True, encoding='utf-8',
                              timeout=20, env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
        assert proc.returncode == code, proc.stdout + proc.stderr
        return proc.stdout + proc.stderr

    return run


def test_menu_preview_and_explicit_status_are_read_only(tmp_path, launch):
    assert 'RapidOCR' in launch('--list')
    preview = launch('--all', '--dry-run', '--mirror')
    assert 'HF Mirror' in preview and 'ModelScope' in preview
    assert preview.count('[待安装] llama.cpp') == 1
    for key in (*layout_model.MODELS, 'pix2text-mfr-1.5', *ocr_model.BUNDLES):
        assert key in preview
    assert '缺失' in launch('--status', '--recommended', code=1)
    assert '缺失' in launch('--status')
    assert '已取消' in launch(answers='99\n1，2，1\nn\n')
    assert '无需下载' in launch(answers='0\n')
    assert not (tmp_path / 'models').exists()


def test_invalid_offline_source_never_installs_or_falls_back_to_network(tmp_path, launch):
    source = tmp_path / 'offline'
    source.mkdir()
    (source / 'pp_doc_layoutv3.onnx').write_bytes(b'invalid')
    result = launch('--source', 'offline', '--recommended', '--yes', code=1)
    assert '校验失败' in result and 'pix2text-mfr-1.5' in result
    assert 'httpx' not in result and not (tmp_path/'models'/'pp_doc_layoutv3.onnx').exists()
    assert 'unknown' in launch('--models', 'unknown', code=2)


def test_offline_bundle_and_idempotent_skip(launch, tmp_path, monkeypatch):
    import runpy

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, 'path', list(sys.path))
    script = runpy.run_path(str(ROOT/'init.py'))
    data = b'small fake fixture'
    digest = hashlib.sha256(data).hexdigest()
    monkeypatch.setitem(layout_model.MODELS, layout_model.PP, ('layout.onnx', digest, len(data)))
    source = tmp_path / 'offline'
    source.mkdir()
    (source / 'layout.onnx').write_bytes(data)
    assert script['main'](['--models', layout_model.PP, '--source', 'offline', '--yes']) == 0
    target = tmp_path/'models'/'layout.onnx'
    initial = target.stat().st_mtime_ns
    assert target.read_bytes() == data
    assert not (tmp_path / 'models' / 'ocr').exists()
    monkeypatch.setattr(layout_model, 'install', lambda *a, **kw: pytest.fail('unexpected reinstall'))
    assert script['main'](['--models', layout_model.PP, '--yes']) == 0
    assert target.stat().st_mtime_ns == initial


def test_expected_model_folders_exist_in_checkout():
    base = ROOT / '.ebkit-web' / 'models'
    for name in ('', 'pix2text-mfr-1.5', 'ocr', 'ocr/llama-b13800', 'ocr/glm-ocr', 'ocr/deepseek-ocr-2'):
        assert (base / name / '.gitkeep').read_bytes() == b''
