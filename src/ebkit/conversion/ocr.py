"""OCR policy shared by whole-book jobs, explicit crop previews and synthetic probes."""
from __future__ import annotations

import io
from collections import Counter
from importlib.util import find_spec

from . import models, ocr_model
from .models import ModelError

NAMES = {'rapidocr': 'RapidOCR', 'deepseek-ocr-2': 'DeepSeek-OCR 2',
         'glm-ocr': 'GLM-OCR', 'remote': '远程多模态 LLM'}


def choices():
    rapid = find_spec('rapidocr_onnxruntime') is not None
    runtime = bool(ocr_model.runtime())
    rows = [dict(id='rapidocr', name=NAMES['rapidocr'], available=rapid,
                 detail='本机 CPU · ONNX Runtime · 中英文文字及行框', install="pip install -e '.[web]'")]
    for key in ('deepseek-ocr-2', 'glm-ocr'):
        installed = ocr_model.installed(key)
        bundle = ocr_model.BUNDLES[key]
        size = sum(x[1] for x in bundle.files) / 1e9
        detail = [f'本机 CPU · GGUF {size:.2f} GB', '权重已就绪' if installed else '未安装完整权重']
        install = []
        if not runtime:
            detail.append('缺少 llama.cpp 运行程序')
            install.append('ebkit-ocr runtime')
        if not installed:
            install.append('ebkit-ocr install ' + key)
        if not rapid:
            detail.append('缺少 RapidOCR 行定位')
            install.append("pip install -e '.[web]'")
        rows.append(dict(id=key, name=NAMES[key], available=installed and runtime and rapid,
                         detail='，'.join(detail), install='\n'.join(install)))
    rows.append(dict(id='remote', name=NAMES['remote'], available=True,
                     detail='需配置支持图片和逐行坐标的 OpenAI Chat 兼容接口', install=''))
    return rows


def validate(engine, *, available=False):
    if not isinstance(engine, str) or engine not in NAMES:
        raise ModelError('请选择有效的 OCR 引擎')
    if available and not next(item['available'] for item in choices() if item['id'] == engine):
        raise ModelError(f'{NAMES[engine]} 暂不可用，请检查本机 OCR 安装状态')
    return engine


class Reader:
    def __init__(self, config, rapid):
        policy = config.get('ocr', {})
        self.engine = validate(policy.get('engine', 'remote' if 'vision' in config else 'rapidocr'))
        self.fallback = policy.get('fallback', True)
        self.remote = config.get('vision') if self.engine == 'remote' else None
        if self.engine == 'remote' and not self.remote:
            raise ModelError('远程 OCR 尚未启用')
        self.rapid = rapid
        self.local = None
        self.disabled = False
        self.events = []

    def transcribe(self, image):
        if self.local is None:
            self.local = ocr_model.LocalTranscriber(self.engine)
        return self.local(image)

    def page(self, image, width, height, page_no, warnings):
        """Transcribe once. A model error stops later external requests for this book."""
        event = dict(page=page_no, requested=self.engine, attempted=not self.disabled,
                     engine=self.engine, fallback=False, matched_lines=0)
        self.events.append(event)
        anchors = None
        rows = None
        if self.disabled:
            event['reason'] = '先前请求失败，本书后续页跳过该引擎'
        elif self.engine == 'rapidocr':
            rows = self.rapid(image, width, height)
        else:
            try:
                if self.remote:
                    rows = models.recognize(self.remote, image)
                else:
                    from .ocr_alignment import align_text

                    anchors = self.rapid(image, width, height)
                    if anchors:
                        rows, matched = align_text(self.transcribe(image), anchors)
                        event['matched_lines'] = matched
                        event['anchor_lines'] = len(anchors)
                        if not matched:
                            rows = None
                            event['reason'] = '转录内容与原页行框不匹配'
                    else:
                        event.update(attempted=False, reason='未检测到可靠行框，跳过专用转录')
                if not rows:
                    event.setdefault('reason', '未返回可用文字')
            except ModelError as error:
                self.disabled = True
                event['reason'] = str(error)
                if self.fallback:
                    warnings.append(f'第 {page_no} 页起改用本地 OCR（RapidOCR）。{error}')
        if not rows and self.engine != 'rapidocr' and anchors != []:
            if not self.fallback:
                raise ModelError(f'第 {page_no} 页 {NAMES[self.engine]} 失败，未允许回退。{event["reason"]}')
            event.update(engine='rapidocr', fallback=True)
            rows = anchors if anchors is not None else self.rapid(image, width, height)
        if not rows:
            event['engine'] = 'none'
            rows = []
        event['lines'] = len(rows)
        return rows

    def crop(self, image, width, height):
        """The user supplied the geometry. Use the specialist output directly, without matching."""
        from .reflow import join_text

        engine = self.engine
        warning = ''
        try:
            if engine in ocr_model.BUNDLES:
                return dict(mode='ocr', engine=engine, text=self.transcribe(image))
            if self.remote:
                rows = models.recognize(self.remote, image)
                if not rows:
                    raise ModelError('远程服务没有返回文字')
            else:
                rows = self.rapid(image, width, height)
        except ModelError as error:
            if not self.fallback or engine == 'rapidocr':
                raise
            warning = f'{error}。已改用本机 RapidOCR。'
            engine = 'rapidocr'
            rows = self.rapid(image, width, height)
        text = ''
        for row in rows:
            text = join_text(text, row['text'])
        return dict(mode='ocr', engine=engine, text=text, warning=warning)

    def report(self):
        events = self.events
        return dict(ocr_summary=dict(engine=self.engine, fallback=self.fallback,
                                     attempted=sum(e['attempted'] for e in events),
                                     used=dict(Counter(e['engine'] for e in events if e['lines'])),
                                     fallback_pages=[e['page'] for e in events if e['fallback']]),
                    ocr_details=events)


def probe(config):
    from PIL import Image, ImageDraw
    from .pipeline import LocalReader

    engine = config['ocr']['engine']
    if engine == 'remote':
        return models.probe('vision', config['vision'])
    image = Image.new('RGB', (640, 192), 'white')
    ImageDraw.Draw(image).text((50, 36), 'BOOK 782', font_size=70, fill='black')
    buffer = io.BytesIO()
    image.save(buffer, 'JPEG', quality=94)
    try:
        result = Reader(config, LocalReader()).crop(buffer.getvalue(), *image.size)
    except ModelError:
        raise
    except Exception:
        raise ModelError('本机 OCR 测试未完成，请检查依赖或运行环境') from None
    if result['engine'] != engine or '782' not in result['text'].replace(' ', ''):
        raise ModelError('合成图片上的数字未通过回验')
    return '已在本机读出合成测试图中的数字 782。'
