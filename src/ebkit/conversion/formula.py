"""公式识别、视觉回验及原图后备。所有路径均由任务内部生成。"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import tempfile
import zipfile
from collections import Counter
from pathlib import Path

import fitz

from .formula_model import MODEL, FormulaModelError, FormulaReader, installed

PUBLIC = ('latex', 'status', 'score', 'reason', 'mode')


def public_formula(value):
    return {k: value.get(k) for k in PUBLIC}


def clean_prediction(value):
    """模型按 token 插入的数字间隔不代表数字分组。不替换符号或数值。"""
    value = re.sub(r'(?<=\d)\s+(?=[.\d])|(?<=\.)\s+(?=\d)', '', value.strip())
    value = re.sub(r'\\(textrm|mathrm|text)\s*\{\s*([^{}]*?)\s*\}',
                   lambda m: '\\' + m[1] + '{' + m[2] + '}', value)
    value = re.sub(r'\\(begin|end)\s*\{\s*([A-Za-z]+\*?)\s*\}', r'\\\1{\2}', value)
    return re.sub(r'(?<!\\) {2,}', ' ', value)


def _symbols(latex):
    """比较重绘前后的符号序列。只忽略空白与数学间距控制符。"""
    return re.sub(r'\s+|\\[ ,:;!]', '', latex)


def _result(status, reason, latex='', mode='auto', **extra):
    return {'latex': latex, 'mode': mode, 'status': status, 'reason': reason,
            'score': None, 'mathml': None, **extra}


def accepted(result):
    return (result.get('status') in ('verified', 'confirmed') and result.get('mode') != 'image'
            and bool(result.get('mathml')))


class FormulaBook:
    def __init__(self, checkpoints=None):
        self.reader = None
        self.available = installed()
        self.cache = {}
        self.entries = []
        self.checkpoints = checkpoints

    def evaluate(self, source, *, inline=False, latex=None, mode='auto'):
        automatic = latex is None
        facts = {}
        if mode == 'image':
            return _result('image', '已选择保留原图', latex or '', mode), None
        if automatic:
            if not self.available:
                return _result('unavailable', '未安装公式模型，可手动输入 LaTeX 或保留原图'), None
            try:
                if self.reader is None:
                    self.reader = FormulaReader()
                raw, confidence = self.reader.recognize(source)
                facts.update(model=MODEL, raw_latex=raw, token_score=confidence)
                latex = clean_prediction(raw)
            except FormulaModelError as exc:
                return _result('failed', str(exc)), None
            except Exception:
                self.available = self.reader is not None
                return _result('failed', '本地公式模型无法识别该区域，请检查选框或手动输入'), None
        try:
            from .math_render import MathRenderError, compare_render, render_latex

            mathml, rendered = render_latex(latex, inline=inline)
            comparison = compare_render(source, rendered)
            if automatic:
                # 仅比较同一表达式的字距变化，不尝试替换数字或运算符。
                compact = clean_prediction(re.sub(r'(?<!\\)\\[!:;,]', ' ', latex))
                if compact != latex:
                    try:
                        second, raster = render_latex(compact, inline=inline)
                        alternate = compare_render(source, raster)
                        if alternate['score'] > comparison['score']:
                            latex, mathml, rendered, comparison = compact, second, raster, alternate
                    except MathRenderError:
                        pass
        except ImportError:
            return _result('unavailable', '本机缺少数学渲染组件', latex, mode, **facts), None
        except Exception as exc:
            message = str(exc) if isinstance(exc, MathRenderError) else '无法渲染或回验该公式，请检查表达式'
            return _result('failed', message, latex, mode, **facts), None
        score = round(float(comparison['score']), 4)
        local_anomaly = comparison['metrics'].get('local_anomaly', False)
        facts['local_anomaly'] = local_anomaly
        passed = comparison['passed'] and facts.get('token_score', 1) >= .85
        # 对可能采纳的结果再做一次模型回读，排除渲染后运算符、数字等发生改变的情况。
        if automatic and passed:
            try:
                repeat, repeat_conf = self.reader.recognize(rendered)
                facts['roundtrip_match'] = _symbols(clean_prediction(repeat)) == _symbols(latex)
                facts['roundtrip_token_score'] = repeat_conf
                passed = facts['roundtrip_match'] and repeat_conf >= .85
            except Exception:
                facts['roundtrip_match'] = False
                passed = False
        if mode == 'mathml':
            status, reason = 'confirmed', '采用人工校订的 LaTeX'
        elif local_anomaly:
            status, reason = 'review', '整体相似但存在局部笔画差异，请检查符号和上下标'
        elif facts.get('roundtrip_match') is False:
            status, reason = 'review', '重绘后再次识别的符号序列不一致，已保留原图'
        elif passed and (score >= .90 or (score >= .82 and facts.get('roundtrip_match')
                                         and min(facts['token_score'], facts['roundtrip_token_score']) >= .98)):
            status, reason = 'verified', '重绘与原图相近，建议核对数字和正负号'
        else:
            status, reason = 'review', '回验或模型置信度不足，默认保留原图，请人工核对'
        result = _result(status, reason, latex, mode, score=score, mathml=mathml, **facts)
        from .epub import _mathml_fragment
        if not _mathml_fragment({**result, 'status': 'confirmed'}, 'inline' if inline else 'block', ''):
            return _result('failed', '当前 EPUB 不支持此公式结构，已保留原图', latex, mode), None
        return result, rendered

    def _add(self, value, n, block_index, *, inline):
        image = value['image']
        png = image.read_bytes()
        edit = value.pop('formula_edit', {})
        mode = edit.get('mode', 'auto')
        latex = edit.get('latex') if mode != 'auto' else None
        key = hashlib.sha256(png).digest(), inline, mode, latex
        if key not in self.cache:
            # Only auto-recognized crops can be shared between conversions. A human
            # correction must always go through the server's render check again.
            store = self.checkpoints if mode == 'auto' and self.available else None
            ident = key[0].hex()
            saved = store.get('formula', ident, inline) if store else None
            if saved:
                result = saved['result']
                rendered = base64.b64decode(saved['preview'])
            else:
                result, rendered = self.evaluate(png, inline=inline, latex=latex, mode=mode)
                if store and rendered and result['status'] in ('verified', 'review'):
                    store.put('formula', {'result': result, 'preview': base64.b64encode(rendered).decode('ascii')},
                              ident, inline)
            preview = None
            if rendered:
                preview = image.with_name(image.stem + '-render.png')
                preview.write_bytes(rendered)
            self.cache[key] = result, preview
        result, preview = self.cache[key]
        value['formula'] = result
        self.entries.append((n, block_index, inline, image, result, preview))

    def process(self, blocks, page_no, on_formula=None):
        for index, block in enumerate(blocks, 1):
            if block['kind'] == 'formula' and block.get('image'):
                if on_formula:
                    on_formula()
                self._add(block, page_no, index, inline=False)
            for marker, (tag, item) in (block.get('scripts') or {}).items():
                if tag == 'math' and marker in block.get('text', '') and item.get('image'):
                    if on_formula:
                        on_formula()
                    self._add(item, page_no, index, inline=True)

    def finish(self, output, warnings):
        records = []
        counts = Counter()
        review = set()
        if self.entries:
            with zipfile.ZipFile(output/'formulas.zip', 'w', compression=zipfile.ZIP_DEFLATED) as z:
                for i, (page, index, inline, image, value, preview) in enumerate(self.entries, 1):
                    prefix = f'p{page:04d}-formula-{i:04d}'
                    z.write(image, prefix + '/source.png', compress_type=zipfile.ZIP_STORED)
                    if preview:
                        z.write(preview, prefix + '/rendered.png', compress_type=zipfile.ZIP_STORED)
                    if value['mathml']:
                        z.writestr(prefix + '/expression.tex', value['latex'] + '\n')
                        z.writestr(prefix + '/expression.mml', value['mathml'])
                    counts[value['status']] += 1
                    if not accepted(value) and value['status'] != 'image':
                        review.add(page)
                    records.append(dict(**value, id=prefix, page=page, block=index, inline=inline,
                                        epub='mathml' if accepted(value) else 'image'))
                z.writestr('formulas.json', json.dumps(records, ensure_ascii=False, indent=2))
            if review:
                warnings.append(f'有 {len(review)} 页公式需要复核，未通过的表达式已保留原图。')
            if counts['verified']:
                warnings.append('公式的视觉回验不能保证数学等价，使用前请对照原页。')
        summary = {'total': len(records), 'mathml': counts['verified'] + counts['confirmed'],
                   'review_pages': sorted(review), 'statuses': dict(counts)}
        return {'formula_summary': summary, 'formulas': records}


def preview_formula(output, n, coords, action, latex, inline):
    from .layout import _crop
    from .proof import _points

    with fitz.open(output/'book.pdf') as doc, tempfile.TemporaryDirectory(dir=output) as tmp:
        page = doc[n-1]
        box = _points(coords, page.rect)
        if min(box.width, box.height) < .5:
            raise ValueError('选框过小')
        if inline:
            scale = min(6, 1200 / max(box.width, box.height))
            source = page.get_pixmap(clip=box, matrix=fitz.Matrix(scale, scale), annots=False).tobytes('png')
        else:
            path = Path(tmp) / 'source.png'
            _crop(page, box, path, graphic=False)
            source = path.read_bytes()
    response = {'source_png': base64.b64encode(source).decode('ascii')}
    if action != 'source':
        result, png = FormulaBook().evaluate(source, inline=inline, latex=latex if action == 'render' else None)
        response.update(result, rendered_png=base64.b64encode(png).decode('ascii') if png else None)
    return response
