"""OCR policy shared by whole-book jobs, explicit crop previews and synthetic probes.

``rapidocr``, the two specialist GGUF engines and ``remote`` are explicit choices.
``hybrid`` is local-only: RapidOCR first supplies boxes and confidences, and an
installed specialist engine is consulted only when a page has low-confidence or
abnormal text. Anything the specialist proposes on high-confidence text, any
numeric/unit/operator conflict and anything that cannot be aligned reliably is
kept as RapidOCR text and recorded for review; ``hybrid`` never sends images out.
"""
from __future__ import annotations

import io
import math
import re
from collections import Counter
from contextlib import closing
from importlib.util import find_spec

from . import models, ocr_model
from .models import ModelError

NAMES = {'rapidocr': 'RapidOCR', 'hybrid': '智能混合', 'deepseek-ocr-2': 'DeepSeek-OCR 2',
         'glm-ocr': 'GLM-OCR', 'remote': '远程多模态 LLM'}
# Hybrid prefers the smaller and faster bundle when both specialist engines are installed.
HYBRID_ORDER = ('glm-ocr', 'deepseek-ocr-2')
# Bump whenever hybrid thresholds or its conflict policy change; checkpoints key on it.
HYBRID_POLICY_VERSION = 1
# RapidOCR rows below this confidence trigger a specialist review in hybrid mode.
LOW_CONFIDENCE = 0.80
# At least one base line needs this many normalized characters before alignment is attempted.
MIN_ALIGNABLE = 4
# Uncertain differences are counted in full but only this many compact items are reported.
MAX_UNCERTAIN_ITEMS = 20
# Replacement/private-use/control characters and empty boxes hint at garbled recognition.
SUSPICIOUS_RE = re.compile('[\ufffd\ue000-\uf8ff\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f\u25a1\u25af]')


def _installed(rapid, runtime):
    if not rapid or not runtime:
        return None
    return next((key for key in HYBRID_ORDER if ocr_model.installed(key)), None)


def hybrid_engine():
    """Return the installed specialist engine hybrid mode can upgrade to, or None.

    Cache keys include this value so a later install never reuses a base-only page.
    """
    return _installed(find_spec('rapidocr_onnxruntime') is not None, bool(ocr_model.runtime()))


def choices():
    rapid = find_spec('rapidocr_onnxruntime') is not None
    runtime = bool(ocr_model.runtime())
    rows = [dict(id='rapidocr', name=NAMES['rapidocr'], available=rapid,
                 detail='本机 CPU · ONNX Runtime · 中英文文字及行框', install="pip install -e '.[web]'")]
    specialist = _installed(rapid, runtime)
    detail = ['本机 · RapidOCR 取行框，低置信度或异常文字才调用专用模型，不会外发']
    install = []
    if not rapid:
        detail.append('缺少 RapidOCR 基础识别')
        install.append("pip install -e '.[web]'")
    elif specialist:
        detail.append(f'当前可用专用模型：{NAMES[specialist]}')
    else:
        detail.append('未安装可用的专用模型，仅使用 RapidOCR 基础结果')
    rows.append(dict(id='hybrid', name=NAMES['hybrid'], available=rapid,
                     detail='，'.join(detail), install='\n'.join(install)))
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


def _confidence(row):
    value = row.get('confidence') if isinstance(row, dict) else None
    return round(value, 3) if type(value) in (int, float) and math.isfinite(value) else None


def _low(row):
    value = row.get('confidence') if isinstance(row, dict) else None
    return type(value) in (int, float) and math.isfinite(value) and value < LOW_CONFIDENCE


def _suspicious(text):
    return isinstance(text, str) and SUSPICIOUS_RE.search(text) is not None


def _base_stats(event, rows):
    scores = [value for value in (_confidence(row) for row in rows) if value is not None]
    event['low_confidence'] = sum(1 for row in rows if _low(row))
    event['min_confidence'] = min(scores) if scores else None


def _final_stats(event, rows):
    event['lines'] = len(rows)
    event['suspicious'] = sum(1 for row in rows if _suspicious(row.get('text')))


def row_stats(rows):
    """OCR statistics for callers that build their own page event (e.g. supplemental RapidOCR)."""
    event = {}
    _base_stats(event, rows)
    _final_stats(event, rows)
    return event


def _alignable(rows):
    from .ocr_alignment import core

    return any(len(core(row.get('text'))) >= MIN_ALIGNABLE for row in rows)


def _temporary(error):
    kind = getattr(ocr_model, 'TemporaryModelError', None)
    return isinstance(kind, type) and isinstance(error, kind)


def _empty_output(error):
    """A single empty/invalid transcription is retried on the next page, not treated as corruption."""
    return getattr(error, 'empty_result', False) is True or str(error) == '本地 OCR 未返回可用文字'


def _compare(base, aligned):
    """Adopt specialist changes only for low-confidence or suspicious lines without conflicts."""
    from .ocr_alignment import numeric_conflict

    applied, kept = 0, []
    for index, (old, new) in enumerate(zip(base, aligned)):
        before, after = old.get('text'), new.get('text')
        if not isinstance(before, str) or before == after:
            continue
        box = old.get('box')
        item = dict(index=index, box=list(box) if isinstance(box, (list, tuple)) else None,
                    confidence=_confidence(old))
        if not (_low(old) or _suspicious(before)):
            kept.append(dict(kind='high_confidence_diff', **item))
            new['text'] = before
            continue
        if not isinstance(after, str) or numeric_conflict(before, after):
            kept.append(dict(kind='digit_conflict', **item))
            new['text'] = before
            continue
        if _suspicious(after) and not _suspicious(before):
            kept.append(dict(kind='suspicious_candidate', **item))
            new['text'] = before
            continue
        applied += 1
    return applied, kept


class Reader:
    def __init__(self, config, rapid):
        policy = config.get('ocr', {})
        self.engine = validate(policy.get('engine', 'remote' if 'vision' in config else 'rapidocr'))
        self.fallback = policy.get('fallback', True)
        self.resident = policy.get('resident')
        self.remote = config.get('vision') if self.engine == 'remote' else None
        if self.engine == 'remote' and not self.remote:
            raise ModelError('远程 OCR 尚未启用')
        if self.engine == 'hybrid' and find_spec('rapidocr_onnxruntime') is None:
            raise ModelError('智能混合需要 RapidOCR 基础识别，请先安装 Web 依赖')
        self.rapid = rapid
        self.local = None
        # Set once the requested specialist/remote engine must not be tried again in this book.
        self.disabled = False
        self.events = []
        self._specialist = None
        self._resolved = False
        self._warned_no_specialist = False

    def close(self):
        """Release any local inference process held by this reader. Idempotent."""
        local, self.local = self.local, None
        if local is not None and hasattr(local, 'close'):
            local.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def _specialist_engine(self):
        if not self._resolved:
            self._specialist = hybrid_engine()
            self._resolved = True
        return self._specialist

    def transcribe(self, image, engine=None):
        if self.local is None:
            options = {} if self.resident is None else {'resident': self.resident}
            self.local = ocr_model.LocalTranscriber(engine or self.engine, **options)
        return self.local(image)

    def _local_fields(self):
        local = self.local
        path = getattr(local, 'last_path', None)
        notice = getattr(local, 'notice', '')
        return (path if path in ('resident', 'short') else None,
                notice if isinstance(notice, str) and notice else '')

    def _note_local(self, event):
        path, notice = self._local_fields()
        if path:
            event['local_path'] = path
        if notice:
            event['local_notice'] = notice

    def _with_local(self, result):
        path, notice = self._local_fields()
        if path:
            result['local_path'] = path
        if notice:
            result['local_notice'] = notice
            result['warning'] = ' '.join(part for part in (result.get('warning'), notice) if part)
        return result

    def page(self, image, width, height, page_no, warnings):
        """Transcribe once. A model error stops later external requests for this book."""
        event = dict(page=page_no, requested=self.engine, attempted=not self.disabled,
                     engine=self.engine, fallback=False, matched_lines=0,
                     low_confidence=0, min_confidence=None, suspicious=0)
        self.events.append(event)
        if self.engine == 'hybrid':
            rows = self._hybrid(image, width, height, page_no, warnings, event)
            _final_stats(event, rows)
            return rows
        anchors = None
        rows = None
        if self.disabled:
            event['reason'] = '先前请求失败，本书后续页跳过该引擎'
        elif self.engine == 'rapidocr':
            rows = self.rapid(image, width, height)
            _base_stats(event, rows)
        else:
            try:
                if self.remote:
                    rows = models.recognize(self.remote, image)
                else:
                    from .ocr_alignment import align_text

                    anchors = self.rapid(image, width, height)
                    _base_stats(event, anchors)
                    if anchors:
                        rows, matched = align_text(self.transcribe(image), anchors)
                        self._note_local(event)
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
                self._note_local(event)
                event['reason'] = str(error)
                # Remote failures stop all later external requests; local busy/timeouts skip one page.
                temporary = self.remote is None and _temporary(error)
                if not self.fallback:
                    raise ModelError(f'第 {page_no} 页 {NAMES[self.engine]} 失败，未允许回退。{error}') from None
                if temporary:
                    warnings.append(f'第 {page_no} 页 {NAMES[self.engine]} 暂时不可用，本页改用 RapidOCR。{error}')
                else:
                    self.disabled = True
                    warnings.append(f'第 {page_no} 页起改用本地 OCR（RapidOCR）。{error}')
        if not rows and self.engine != 'rapidocr' and anchors != []:
            if not self.fallback:
                raise ModelError(f'第 {page_no} 页 {NAMES[self.engine]} 失败，未允许回退。{event["reason"]}')
            event.update(engine='rapidocr', fallback=True)
            rows = anchors if anchors is not None else self.rapid(image, width, height)
        if not rows:
            event['engine'] = 'none'
            rows = []
        _final_stats(event, rows)
        return rows

    def _hybrid_failure(self, event, base, specialist, page_no, warnings, error, *, disable=None,
                        uncertain=None):
        """Keep base text after an attempted upgrade. Temporary failures never disable later pages."""
        reason = str(error)
        temporary = (_temporary(error) or _empty_output(error)) if disable is None else not disable
        if uncertain:
            event['uncertain'] += 1
            event['uncertain_items'].append(dict(kind=uncertain, index=None, box=None, confidence=None))
        event.update(engine='rapidocr', fallback=True, hybrid_outcome='fallback', reason=reason)
        if not self.fallback:
            raise ModelError(f'第 {page_no} 页 {NAMES[specialist]} 失败，未允许回退。{reason}')
        if temporary:
            label = '结果未采用' if disable is False or _empty_output(error) else '暂时不可用'
            warnings.append(f'第 {page_no} 页 {NAMES[specialist]} {label}，已保留 RapidOCR 基础结果。{reason}')
        else:
            self.disabled = True
            warnings.append(f'第 {page_no} 页起停用本机专用 OCR（{NAMES[specialist]}），改用 RapidOCR 基础结果。{reason}')
        return base

    def _hybrid(self, image, width, height, page_no, warnings, event):
        from .ocr_alignment import align_text

        event['attempted'] = True
        event.update(specialist=self._specialist_engine(), upgraded=False, upgrade_reasons=[],
                     uncertain=0, uncertain_items=[])
        base = self.rapid(image, width, height)
        _base_stats(event, base)
        event['anchor_lines'] = len(base)
        if not base:
            event.update(engine='none', hybrid_outcome='skipped', reason='未检测到可靠行框，跳过专用模型')
            return []
        reasons = []
        if event['low_confidence']:
            reasons.append('low_confidence')
        if any(_suspicious(row.get('text')) for row in base):
            reasons.append('suspicious')
        event['upgrade_reasons'] = reasons
        if not reasons:
            event.update(engine='rapidocr', hybrid_outcome='skipped',
                         reason='置信度充足且无异常字符，未调用专用模型')
            return base
        if self.disabled:
            event.update(engine='rapidocr', fallback=True, hybrid_outcome='disabled',
                         reason='专用模型此前失败，本页使用 RapidOCR 基础结果')
            return base
        specialist = event['specialist']
        if specialist is None:
            if not self._warned_no_specialist:
                self._warned_no_specialist = True
                warnings.append('未安装可用的本机专用 OCR 模型，混合模式仅使用 RapidOCR 基础结果。')
            event.update(engine='rapidocr', hybrid_outcome='no_specialist',
                         reason='未安装可用的专用模型，使用 RapidOCR 基础结果')
            return base
        if not _alignable(base):
            event.update(engine='rapidocr', hybrid_outcome='skipped',
                         reason='行框可对齐内容不足，保留 RapidOCR 基础结果')
            return base
        try:
            transcript = self.transcribe(image, specialist)
            self._note_local(event)
        except ModelError as error:
            self._note_local(event)
            return self._hybrid_failure(event, base, specialist, page_no, warnings, error)
        aligned, matched = align_text(transcript, base)
        event['matched_lines'] = matched
        if not matched:
            return self._hybrid_failure(event, base, specialist, page_no, warnings,
                                        ModelError('转录内容与原页行框不匹配'), disable=False)
        if matched * 2 < len(base):
            return self._hybrid_failure(event, base, specialist, page_no, warnings,
                                        ModelError('专用转录与原页行框可靠匹配不足'), disable=False,
                                        uncertain='unreliable_alignment')
        applied, kept = _compare(base, aligned)
        event['uncertain'] = len(kept)
        event['uncertain_items'] = kept[:MAX_UNCERTAIN_ITEMS]
        event['upgraded'] = applied > 0
        if applied:
            event.update(engine=specialist, hybrid_outcome='upgraded',
                         reason='低分或异常行已由专用模型复核替换' if not kept else
                         '部分低分或异常行已由专用模型替换，风险差异保留基础文字')
        else:
            event.update(engine='rapidocr', hybrid_outcome='reviewed',
                         reason='专用结果与基础结果存在风险差异，保留基础文字并标记复核' if kept else
                         '专用模型复核一致，保留基础文字')
        return aligned

    def _hybrid_crop(self, image, width, height, join_text):
        from .ocr_alignment import align_text

        def joined(rows):
            text = ''
            for row in rows:
                text = join_text(text, row['text'])
            return text

        def result(engine, text, warning='', upgraded=False, reason=''):
            return self._with_local(dict(mode='ocr', engine=engine, text=text, warning=warning,
                                         requested='hybrid', upgraded=upgraded, reason=reason))

        stats = dict(page=0, low_confidence=0, min_confidence=None)
        base = self.rapid(image, width, height)
        _base_stats(stats, base)
        if not base:
            return result('rapidocr', '', reason='未检测到可靠行框')
        reasons = []
        if stats['low_confidence']:
            reasons.append('low_confidence')
        if any(_suspicious(row.get('text')) for row in base):
            reasons.append('suspicious')
        if not reasons:
            return result('rapidocr', joined(base), reason='置信度充足且无异常字符，未调用专用模型')
        if self.disabled:
            reason = '专用模型此前失败，本次使用 RapidOCR 基础结果'
            return result('rapidocr', joined(base), warning=reason + '。', reason=reason)
        specialist = self._specialist_engine()
        if specialist is None:
            reason = '未安装可用的专用模型，使用 RapidOCR 基础结果'
            return result('rapidocr', joined(base), warning=reason + '。', reason=reason)
        if not _alignable(base):
            reason = '行框可对齐内容不足，保留 RapidOCR 基础结果'
            return result('rapidocr', joined(base), warning=reason + '。', reason=reason)
        try:
            transcript = self.transcribe(image, specialist)
        except ModelError as error:
            if not self.fallback:
                raise ModelError(f'{NAMES[specialist]} 失败，未允许回退。{error}') from None
            if not (_temporary(error) or _empty_output(error)):
                self.disabled = True
            reason = str(error)
            return result('rapidocr', joined(base), warning=f'{reason}。已保留 RapidOCR 基础结果。',
                          reason=reason)
        aligned, matched = align_text(transcript, base)
        if not matched or matched * 2 < len(base):
            reason = '转录内容与原页行框不匹配' if not matched else '专用转录与原页行框可靠匹配不足'
            if not self.fallback:
                raise ModelError(f'{NAMES[specialist]} 失败，未允许回退。{reason}')
            return result('rapidocr', joined(base), warning=f'{reason}。已保留 RapidOCR 基础结果。',
                          reason=reason)
        applied, kept = _compare(base, aligned)
        if applied:
            reason = ('部分低分或异常行已由专用模型替换，风险差异保留基础文字' if kept else
                      '低分或异常行已由专用模型复核替换')
            return result(specialist, joined(aligned), upgraded=True, reason=reason)
        reason = ('专用结果与基础结果存在风险差异，保留基础文字' if kept else '专用模型复核一致，保留基础文字')
        warning = '专用结果与基础结果存在风险差异，已保守保留基础文字。' if kept else ''
        return result('rapidocr', joined(aligned), warning=warning, reason=reason)

    def crop(self, image, width, height):
        """The user supplied the geometry. Use the specialist output directly, without matching."""
        from .reflow import join_text

        if self.engine == 'hybrid':
            return self._hybrid_crop(image, width, height, join_text)
        engine = self.engine
        warning = ''
        try:
            if engine in ocr_model.BUNDLES:
                text = self.transcribe(image)
                return self._with_local(dict(mode='ocr', engine=engine, text=text, warning='',
                                             requested=engine))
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
        return self._with_local(dict(mode='ocr', engine=engine, text=text, warning=warning,
                                     requested=self.engine))

    def report(self):
        events = self.events
        summary = dict(
            engine=self.engine, fallback=self.fallback,
            attempted=sum(1 for event in events if event.get('attempted')),
            used=dict(Counter(event.get('engine') for event in events if event.get('lines'))),
            fallback_pages=[event.get('page') for event in events if event.get('fallback')],
            cached_pages=[event.get('page') for event in events if event.get('cached')],
            low_confidence_threshold=LOW_CONFIDENCE,
            low_confidence_pages=[event.get('page') for event in events if event.get('low_confidence')],
            suspicious_pages=[event.get('page') for event in events if event.get('suspicious')],
            upgraded_pages=[event.get('page') for event in events if event.get('upgraded')],
            uncertain_pages=[event.get('page') for event in events if event.get('uncertain')],
            hybrid=None)
        if self.engine == 'hybrid':
            def pages(*outcomes):
                return [event.get('page') for event in events
                        if event.get('hybrid_outcome') in outcomes]

            summary['hybrid'] = dict(
                policy=HYBRID_POLICY_VERSION,
                specialist=self._specialist if self._resolved else None,
                upgraded_pages=pages('upgraded'),
                reviewed_pages=pages('reviewed'),
                skipped_pages=pages('skipped'),
                no_specialist_pages=pages('no_specialist'),
                disabled_pages=pages('disabled'),
                fallback_pages=summary['fallback_pages'],
                low_confidence_pages=summary['low_confidence_pages'],
                suspicious_pages=summary['suspicious_pages'],
                uncertain_pages=summary['uncertain_pages'])
        return dict(ocr_summary=summary, ocr_details=events)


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
        with closing(Reader(config, LocalReader())) as reader:
            result = reader.crop(buffer.getvalue(), *image.size)
    except ModelError:
        raise
    except Exception:
        raise ModelError('本机 OCR 测试未完成，请检查依赖或运行环境') from None
    actual = result['engine']
    allowed = {'rapidocr', *ocr_model.BUNDLES} if engine == 'hybrid' else {engine}
    if actual not in allowed or '782' not in result['text'].replace(' ', ''):
        raise ModelError('合成图片上的数字未通过回验')
    if engine == 'hybrid':
        return f'已在本机读出合成测试图中的数字 782（实际引擎：{NAMES[actual]}）。'
    return '已在本机读出合成测试图中的数字 782。'
