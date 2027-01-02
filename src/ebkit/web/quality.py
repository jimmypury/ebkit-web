"""全书质量检查：汇总转换报告、OCR 事件、版面统计、公式回验与当前校订稿。

只读取任务目录中已经生成并校验过的 JSON 文件，不调用模型、不联网、不启动
MuPDF 子进程，也不修改任何校订数据。页面读取放在校订器内按需触发，任务列表
的轮询不会读取全书。

接口：
- ``GET {root}/quality``：返回当前校订版本的完整质量报告；
- ``GET {root}/quality/report?format=json|md``：下载 JSON 或 Markdown 报告。

报告中的异常项均携带页码、类别、严重程度、中文原因与可定位的块标识；
原始识别风险依据（OCR 事件、覆盖检查、公式回验、页边判定、原始文字块证据）
在保存或恢复校订稿后仍会保留，草稿相关的重复、顺序与空块检查按当前草稿计算。
缺少新数据的旧任务在 ``unknowns`` 与 ``unknown_pages`` 中明确标注。
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import unicodedata
from collections import Counter, OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import HTTPException
from fastapi.responses import Response

from ebkit.conversion import document, ocr

#: 版面区域与语义文字块携带的识别置信度阈值（0–1）。OCR 行置信度阈值由转换阶段的
#: ``ocr.LOW_CONFIDENCE`` 决定，报告中的 ``ocr_details`` 已给出低置信度行数。
REGION_LOW_CONFIDENCE = 0.75

#: 与 ``ebkit.conversion.proof.VISUAL`` 保持一致；不导入以保持模块轻量。
VISUAL = frozenset(('figure', 'table', 'formula'))

CATEGORY_ORDER = (
    'missing', 'garbled', 'confidence', 'fallback', 'duplicate', 'order',
    'formula', 'table', 'figure', 'margin', 'outline', 'layout',
)
CATEGORY_LABELS = {
    'missing': '疑似正文缺失',
    'garbled': '乱码与异常字符',
    'confidence': '低置信度',
    'fallback': '识别回退',
    'duplicate': '重复内容',
    'order': '阅读顺序',
    'formula': '公式回验',
    'table': '表格结构',
    'figure': '图表区域',
    'margin': '页眉页脚',
    'outline': '目录书签',
    'layout': '版面与其他提示',
}
SEVERITY_RANK = {'low': 0, 'medium': 1, 'high': 2}
SEVERITY_LABELS = {'high': '高风险', 'medium': '中风险', 'low': '低风险'}

ENGINE_NAMES = {
    'rapidocr': 'RapidOCR',
    'hybrid': '本机混合识别',
    'glm-ocr': 'GLM-OCR',
    'deepseek-ocr-2': 'DeepSeek-OCR 2',
    'remote': '远程多模态 LLM',
    'none': '无可用的识别引擎',
}
MARGIN_NAMES = {'header': '页眉', 'footer': '页脚', 'page_number': '页码'}
VISUAL_NAMES = {'figure': '图表', 'table': '表格', 'formula': '公式'}

#: 替换字符、私用区字符与不可见控制字符（保留换行、制表与回车）。
BAD_TEXT_RE = re.compile(r'[\ufffd\ue000-\uf8ff\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')

GARBLE_WARNING_RE = re.compile(r'第\s*(\d+)\s*页[^。；]*?乱码')
PAGE_HINT_RE = re.compile(r'第\s*(\d+)\s*页')
FALLBACK_WARNING_RE = re.compile(r'第\s*(\d+)\s*页起改用本地\s*OCR')
LAYOUT_FALLBACK_RE = re.compile(r'第\s*(\d+)\s*页起不可用')

#: 转换报告里不需要再生成异常项的汇总性提示（对应明细已单独生成）。
SUMMARY_WARNING_RES = (
    re.compile(r'^\d+\s*页未识别到文字'),
    re.compile(r'^\d+\s*页疑似正文覆盖不全'),
    re.compile(r'^有\s*\d+\s*页公式需要复核'),
)

OUTLINE_PROBLEM_KEYS = (
    '忽略', '无效', '未能', '无法', '不足', '过少', '未采用', '降级', '重复',
    '未找到可靠', '失败', '已去重', '不再',
)
OUTLINE_HARD_KEYS = ('忽略', '未能', '无法', '不足', '过少', '未采用', '降级', '失败', '未找到可靠', '不再')

UNCERTAIN_TITLES = {
    'high_confidence_diff': ('混合识别保留基础文字', 'medium'),
    'unscored_diff': ('无评分行存在分歧', 'medium'),
    'digit_conflict': ('混合识别数字冲突', 'medium'),
    'unit_conflict': ('混合识别单位冲突', 'medium'),
    'suspicious_candidate': ('混合识别字符异常', 'medium'),
    'unreliable_alignment': ('混合识别对齐不可靠', 'low'),
    'unmatched': ('混合识别对齐不可靠', 'low'),
    'uncertain': ('混合识别结果不确定', 'medium'),
}
UNCERTAIN_REASONS = {
    'high_confidence_diff': '专用模型改动了 {n} 处高可信行，已保守保留基础 OCR 文字；请对照原页核对。',
    'unscored_diff': '有 {n} 处差异缺少基础识别分数，已保留原文。',
    'digit_conflict': '专用模型与基础 OCR 在 {n} 处数字、单位或运算符上不一致，已保留基础结果；请重点核对。',
    'unit_conflict': '专用模型与基础 OCR 在 {n} 处单位上不一致，已保留基础结果；请重点核对。',
    'suspicious_candidate': '专用模型候选文字在 {n} 处引入了异常字符，已保留基础结果；请对照原页核对。',
    'unreliable_alignment': '专用模型结果有 {n} 处无法与原页行框可靠对齐，已保留基础结果；请对照原页核对。',
    'unmatched': '专用模型结果有 {n} 处无法与原页行框可靠对齐，已保留基础结果；请对照原页核对。',
    'uncertain': '混合识别有 {n} 处不确定项，已保留基础结果；请对照原页核对。',
}

#: v2 语义页 lines 的行级标记：类型、默认风险、中文标题与简短标记名。
LINE_FLAG_INFO = {
    'low_confidence': ('confidence', 'medium', '识别行置信度偏低', '行分偏低'),
    'low_character': ('confidence', 'medium', '识别行含低分字符', '低分字符'),
    'suspicious': ('garbled', 'high', '识别行含异常字符', '疑似乱码'),
    'digit_conflict': ('confidence', 'medium', '混合识别数字冲突', '数字不一致'),
    'unit_conflict': ('confidence', 'medium', '混合识别单位冲突', '单位不一致'),
    'high_confidence_diff': ('confidence', 'medium', '混合识别保留基础文字', '高分行有分歧'),
    'unscored_diff': ('confidence', 'medium', '无评分行存在分歧', '无分数'),
    'suspicious_candidate': ('confidence', 'medium', '混合识别字符异常', '候选存疑'),
    'unmatched': ('confidence', 'low', '混合识别对齐不可靠', '未匹配候选'),
    'auto_corrected': ('confidence', 'low', '识别行已自动校正', '已自动校正'),
    'weak_detection': ('confidence', 'medium', '识别行检测依据较弱', '疑似漏行'),
}
LINE_FLAG_PRIORITY = (
    'suspicious', 'digit_conflict', 'unit_conflict', 'high_confidence_diff', 'suspicious_candidate',
    'unscored_diff', 'unmatched', 'low_character', 'low_confidence', 'weak_detection', 'auto_corrected',
)
LINE_REVIEW_STATES = ('confirmed', 'corrected', 'ignored')
LINE_REVIEW_LABELS = {
    'pending': '待复核', 'confirmed': '已确认', 'corrected': '已修正', 'ignored': '已忽略',
}
#: 旧 OCR 事件中的不确定类别到 v2 行标记的映射。
UNCERTAIN_FLAG_MAP = {
    'unscored_diff': 'unscored_diff',
    'digit_conflict': 'digit_conflict',
    'unit_conflict': 'unit_conflict',
    'high_confidence_diff': 'high_confidence_diff',
    'suspicious_candidate': 'suspicious_candidate',
    'unreliable_alignment': 'unmatched',
    'unmatched': 'unmatched',
}
UNCERTAIN_FLAG_SET = frozenset(UNCERTAIN_FLAG_MAP.values())

#: 质量报告内存缓存上限（最近若干本）；结果只用于重复打开同一版本，不参与任务轮询。
CACHE_LIMIT = 4


# ---------------------------------------------------------------- 基础工具


def _sentence(text) -> str:
    text = str(text).strip()
    if not text:
        return ''
    return text if text[-1] in '。！？.!?；;' else text + '。'


def _bare(text) -> str:
    return str(text).strip().rstrip('。；;.')


def _snippet(text, limit=18) -> str:
    text = re.sub(r'\s+', ' ', str(text or '')).strip()
    return text if len(text) <= limit else text[:limit] + '…'


def _norm_text(text) -> str:
    value = unicodedata.normalize('NFKC', str(text or ''))
    return re.sub(r'\s+', '', value).casefold()


def _text(block) -> str:
    if not isinstance(block, dict):
        return ''
    value = block.get('text')
    return value if isinstance(value, str) else ''


def _int(value, low, high):
    return value if type(value) is int and low <= value <= high else None


def _number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def _box(value):
    if isinstance(value, (list, tuple)) and len(value) == 4:
        coords = [_number(v) for v in value]
        if all(v is not None for v in coords) and coords[0] < coords[2] and coords[1] < coords[3]:
            return [float(v) for v in coords]
    return None


def _margin_role(block):
    if not isinstance(block, dict):
        return None
    margin = block.get('margin')
    role = (margin.get('role') if isinstance(margin, dict) else None) or block.get('source')
    return role if role in MARGIN_NAMES else None


def _engine_label(value) -> str:
    if not isinstance(value, str) or not value:
        return '未知引擎'
    return ENGINE_NAMES.get(value, value)


def _bad_chars(text):
    return sorted({f'U+{ord(ch):04X}' for ch in BAD_TEXT_RE.findall(text or '')})


def _block_list(value):
    if not isinstance(value, list):
        return None
    return [item for item in value if isinstance(item, dict) and isinstance(item.get('id'), str)]


def _block_index(blocks):
    if not blocks:
        return {}
    return {item['id']: item for item in blocks if isinstance(item, dict) and isinstance(item.get('id'), str)}


def _boxes_overlap(first, second):
    if first is None or second is None:
        return False
    if all(abs(a - b) <= 1.0 for a, b in zip(first, second)):
        return True
    width = min(first[2], second[2]) - max(first[0], second[0])
    height = min(first[3], second[3]) - max(first[1], second[1])
    if width <= 0 or height <= 0:
        return False
    a = (first[2] - first[0]) * (first[3] - first[1])
    b = (second[2] - second[0]) * (second[3] - second[1])
    return width * height >= .5 * min(a, b)


def _compact_line(raw):
    """只保留定位所需的行摘要；丢弃稠密字符框、完整原文与候选文字。"""
    if not isinstance(raw, dict):
        return None
    ident = raw.get('id')
    if not isinstance(ident, str) or not ident:
        return None
    flags = []
    raw_flags = raw.get('flags')
    if isinstance(raw_flags, list):
        for flag in raw_flags:
            if isinstance(flag, str) and flag and len(flag) <= 64 and flag not in flags:
                flags.append(flag)
    low = []
    raw_chars = raw.get('characters')
    if not isinstance(raw_chars, list) and isinstance(raw.get('low_characters'), list):
        raw_chars = raw['low_characters']
    if isinstance(raw_chars, list):
        for ch in raw_chars:
            if not isinstance(ch, dict):
                continue
            index = _int(ch.get('index'), 0, 10**6)
            confidence = _number(ch.get('confidence'))
            if index is None or confidence is None or confidence >= document.CHARACTER_THRESHOLD:
                continue
            text = ch.get('text')
            if isinstance(text, str) and not text.strip():
                continue
            low.append({'index': index, 'confidence': round(confidence, 3),
                        'box': _box(ch.get('box'))})
    if low:
        seen = set()
        unique = []
        for item in sorted(low, key=lambda item: item['index']):
            if item['index'] in seen:
                continue
            seen.add(item['index'])
            unique.append(item)
        low = unique
    confidence = _number(raw.get('confidence'))
    confidence = round(confidence, 3) if confidence is not None and 0 <= confidence <= 1 else None
    block_id = raw.get('block_id') if isinstance(raw.get('block_id'), str) else None
    engine = raw.get('engine') if isinstance(raw.get('engine'), str) else None
    return {
        'id': ident,
        'box': _box(raw.get('box')),
        'block_id': block_id,
        'flags': flags,
        'confidence': confidence,
        'engine': engine,
        'low_characters': low,
        'has_candidate': bool(raw.get('candidate')) or raw.get('has_candidate') is True,
    }


class _PageSummary(dict):
    """Compact internal representation. No OCR text or dense character arrays in lines."""


def _normalize_page(data):
    """兼容旧任务的 blocks 列表与 v2 页面快照，并在此处完成行摘要压缩。"""
    if isinstance(data, _PageSummary):
        return data
    if isinstance(data, list):
        return _PageSummary(blocks=data, lines=None)
    if not isinstance(data, dict):
        return None
    blocks = data.get('blocks')
    if not isinstance(blocks, list):
        return None
    lines = None
    raw_lines = data.get('lines')
    if isinstance(raw_lines, list):
        lines = []
        for position, raw in enumerate(raw_lines, 1):
            if not isinstance(raw, dict) or not raw.get('flags'):
                continue
            summary = _compact_line(raw)
            if summary is not None:
                summary['order'] = position
                lines.append(summary)
    return _PageSummary(blocks=blocks, lines=lines)


class _Collector:
    """按稳定键去重：同一页同一来源的同类问题只生成一项，原因合并展示。"""

    def __init__(self):
        self.entries = {}
        self.notices = []
        self._notices = set()

    def add(self, key, *, page, category, severity, title, reason, source, block_id=None, evidence=None,
            line_id=None, line_index=None, line_box=None):
        entry = self.entries.get(key)
        if entry is None:
            entry = dict(key=key, page=page, block_id=block_id, category=category, severity=severity,
                         title=title, reasons=[], sources=[], evidence={})
            self.entries[key] = entry
        elif SEVERITY_RANK[severity] > SEVERITY_RANK[entry['severity']]:
            entry['severity'] = severity
        if reason:
            reason = _sentence(reason)
            if reason not in entry['reasons']:
                entry['reasons'].append(reason)
        if source and source not in entry['sources']:
            entry['sources'].append(source)
        if block_id and not entry['block_id']:
            entry['block_id'] = block_id
        if evidence:
            for name, value in evidence.items():
                if value is not None and name not in entry['evidence']:
                    entry['evidence'][name] = value
        if line_id:
            entry['line_id'] = line_id
            entry['line_index'] = line_index
            entry['line_box'] = line_box
        return entry

    def notice(self, message):
        message = str(message or '').strip()
        if message and message not in self._notices:
            self._notices.add(message)
            self.notices.append(message)


class _Context:
    """一次质量分析的共享输入与小工具，避免各检查函数重复解析报告字段。"""

    def __init__(self, total, report, draft, semantic, missing):
        self.total = total
        self.report = report
        self.draft = draft
        self.semantic = {}
        if isinstance(semantic, dict):
            for page, value in semantic.items():
                normalized = _normalize_page(value)
                if normalized is not None:
                    self.semantic[page] = normalized
        self.missing = sorted({p for p in missing if type(p) is int and 1 <= p <= total})
        self.missing_set = set(self.missing)
        self.col = _Collector()
        self.unknowns = []
        self.warnings = report.get('warnings') if isinstance(report.get('warnings'), list) else None
        self.warnings = [w for w in self.warnings if isinstance(w, str)] if self.warnings is not None else []
        self.changes = draft.get('changes') if isinstance(draft.get('changes'), dict) else {}
        reviewed = draft.get('reviewed_pages') if isinstance(draft.get('reviewed_pages'), list) else []
        self.reviewed = sorted({p for p in reviewed if type(p) is int and 1 <= p <= total})
        self.reviewed_set = set(self.reviewed)
        raw_reviews = draft.get('line_reviews') if isinstance(draft.get('line_reviews'), dict) else {}
        self.line_reviews = {}
        for key, mapping in raw_reviews.items():
            if isinstance(key, bool) or not isinstance(key, (str, int)):
                continue
            try:
                page_no = int(key)
            except (TypeError, ValueError):
                continue
            if not 1 <= page_no <= total or not isinstance(mapping, dict):
                continue
            cleaned = {str(line_id): status for line_id, status in mapping.items()
                       if isinstance(line_id, str) and status in LINE_REVIEW_STATES}
            if cleaned:
                self.line_reviews[str(page_no)] = cleaned
        self.details = report.get('ocr_details') if isinstance(report.get('ocr_details'), list) else None
        self.ocr_summary = report.get('ocr_summary') if isinstance(report.get('ocr_summary'), dict) else None
        self.hybrid = (self.ocr_summary.get('hybrid')
                       if isinstance(self.ocr_summary, dict) and isinstance(self.ocr_summary.get('hybrid'), dict) else None)
        self.coverage_pages = report.get('coverage_pages') if isinstance(report.get('coverage_pages'), list) else None
        self.coverage_entries = []
        self.formula_records = report.get('formulas') if isinstance(report.get('formulas'), list) else None
        self.formula_summary = report.get('formula_summary') if isinstance(report.get('formula_summary'), dict) else None
        self.margin_items = report.get('margin_items') if isinstance(report.get('margin_items'), list) else None
        self.epub_regions = report.get('epub_regions') if isinstance(report.get('epub_regions'), list) else None
        self.layout_pages = report.get('layout_pages') if isinstance(report.get('layout_pages'), list) else None
        self.outline_source = report.get('outline_source') if isinstance(report.get('outline_source'), str) else None
        self.toc = draft.get('toc') if isinstance(draft.get('toc'), list) else []
        self.toc_anchor = 1
        if self.toc and isinstance(self.toc[0], list) and len(self.toc[0]) == 3:
            anchor = _int(self.toc[0][2], 1, total)
            if anchor is not None:
                self.toc_anchor = anchor
        self.garbled_pages = set()       # 已有块级乱码项的页码
        self.formula_pages = set()       # 已由公式记录生成项的页码
        self.formula_review_pages = set()
        self.no_specialist_pages = set()  # 混合识别未找到可用专用模型的页码

    # -- 输入访问 ------------------------------------------------------

    def original_blocks(self, page):
        page_data = self.semantic.get(page)
        return page_data.get('blocks') if page_data else None

    def lines(self, page):
        page_data = self.semantic.get(page)
        return page_data.get('lines') if page_data else None

    def line_flag_count(self, page, flag, *, ignore_weak=False):
        return sum(1 for line in (self.lines(page) or [])
                   if flag in line['flags']
                   and not (ignore_weak and 'weak_detection' in line['flags']))

    def line_uncertain_count(self, page, *, ignore_weak=False):
        return sum(1 for line in (self.lines(page) or [])
                   if any(flag in UNCERTAIN_FLAG_SET for flag in line['flags'])
                   and not (ignore_weak and 'weak_detection' in line['flags']))

    def line_suspicious_blocks(self, page):
        return {line['block_id'] for line in (self.lines(page) or [])
                if 'suspicious' in line['flags'] and line.get('block_id')}

    def line_review_status(self, page, line_id):
        return self.line_reviews.get(str(page), {}).get(line_id, 'pending')

    def current_blocks(self, page):
        changed = _block_list(self.changes.get(str(page)))
        if changed is not None:
            return changed
        return self.original_blocks(page)

    # -- 输出辅助 ------------------------------------------------------

    def add(self, category, page, title, reason, severity, source, *, block_id=None, sub=None, evidence=None,
            line_id=None, line_index=None, line_box=None):
        key = (category, page, block_id, sub)
        return self.col.add(key, page=page, category=category, severity=severity, title=title,
                            reason=reason, source=source, block_id=block_id, evidence=evidence,
                            line_id=line_id, line_index=line_index, line_box=line_box)

    def add_missing(self, page, reason, severity, source, *, block_id=None, sub=None, evidence=None):
        self.add('missing', page, '疑似正文缺失', reason, severity, source,
                 block_id=block_id, sub=sub, evidence=evidence)

    def add_garbled_page(self, page, reason, source, evidence=None):
        if page in self.garbled_pages:
            return
        self.add('garbled', page, '检测到乱码或异常字符', reason, 'high', source, evidence=evidence)

    def unknown(self, scope, message, pages=None):
        item = {'scope': scope, 'message': message}
        if pages is not None:
            item['pages'] = pages
        self.unknowns.append(item)

    def notice(self, message):
        self.col.notice(message)


# ---------------------------------------------------------------- 各类型检查


def _check_garbled_blocks(ctx):
    """原始识别与当前草稿中的替换字符、私用区字符与控制字符。"""
    for page in range(1, ctx.total + 1):
        original = _block_index(ctx.original_blocks(page))
        current = _block_index(ctx.current_blocks(page))
        line_covered = ctx.line_suspicious_blocks(page)
        if not original and not current:
            continue
        ordered = list(current) + [bid for bid in original if bid not in current]
        for bid in ordered:
            old, now = original.get(bid), current.get(bid)
            old_bad = _bad_chars(_text(old)) if old else []
            new_bad = _bad_chars(_text(now)) if now else []
            if not old_bad and not new_bad:
                continue
            # v2 行级证据已按行列出原始异常字符，避免同一页码/块重复告警。
            if old_bad and bid in line_covered:
                continue
            if old_bad and now is None:
                reason = '原始识别结果包含替换字符、私用区字符或控制字符；该块已从当前草稿移除，请确认对应内容已正确处理或排除。'
            elif old_bad and not new_bad:
                reason = '原始识别结果包含替换字符、私用区字符或控制字符，当前草稿已改为其他文字；请确认校订正确。'
            elif old_bad and new_bad:
                reason = '原始识别结果与当前草稿均包含替换字符、私用区字符或控制字符，请对照原页逐字校订。'
            else:
                reason = '当前校订文字包含替换字符、私用区字符或控制字符，请检查输入。'
            ctx.add('garbled', page, '文字含异常字符', reason, 'high',
                    'semantic' if old_bad else 'draft', block_id=bid,
                    evidence={'chars': old_bad + [c for c in new_bad if c not in old_bad],
                              'original_bad': bool(old_bad), 'draft_bad': bool(new_bad)})
            ctx.garbled_pages.add(page)


def _line_flag_reason(flag, line, low_chars):
    if flag == 'low_confidence':
        confidence = line.get('confidence')
        if confidence is not None:
            return (f'识别行置信度为 {confidence:.2f}，低于 {ocr.LOW_CONFIDENCE:.2f}，'
                    '请对照原页核对文字。')
        return '识别行置信度偏低，请对照原页核对文字。'
    if flag == 'low_character':
        if low_chars:
            return (f'识别行有 {len(low_chars)} 个字符置信度低于 {document.CHARACTER_THRESHOLD:.2f}，'
                    '请对照原页逐字核对。')
        return '识别行存在低置信度字符，请对照原页逐字核对。'
    reasons = {
        'suspicious': '识别行含异常字符（如替换字符、私用区字符、控制字符或方框），请对照原页核对文字。',
        'digit_conflict': '专用模型与基础 OCR 在数字、单位或运算符上不一致，已保留基础结果；请重点核对。',
        'unit_conflict': '专用模型与基础 OCR 在单位上不一致，已保留基础结果；请重点核对。',
        'high_confidence_diff': '专用模型改动了高可信行，已保守保留基础 OCR 文字；请对照原页核对。',
        'unscored_diff': '识别结果不同且缺少基础分数，已保留原文。',
        'suspicious_candidate': '专用模型候选文字引入了异常字符，已保留基础结果；请对照原页核对。',
        'unmatched': '专用模型结果无法与原页行框可靠对齐，已保留基础结果；请对照原页核对。',
        'auto_corrected': '识别文字经过自动校正，请对照原页确认校正结果。',
        'weak_detection': '本行检测依据较弱或未能可靠归属文字块，请对照原页确认文字与位置。',
    }
    return reasons.get(flag, '识别行存在待复核标记，请对照原页核对。')


def _check_lines(ctx):
    """按行接入 v2 语义页的可定位疑点，每个疑点行单独成项。"""
    direct = {ev.get('page'): _engine_label(ev['requested']) for ev in ctx.details or []
              if isinstance(ev, dict) and type(ev.get('page')) is int
              and ev.get('requested') in ('glm-ocr', 'deepseek-ocr-2')}
    for page in range(1, ctx.total + 1):
        for line in ctx.lines(page) or []:
            flags = list(line.get('flags') or [])
            if not flags:
                continue
            known = [flag for flag in flags if flag in LINE_FLAG_INFO]
            low_chars = line.get('low_characters') or []
            if known:
                ordered = [flag for flag in LINE_FLAG_PRIORITY if flag in known]
                primary = ordered[0]
                category = 'garbled' if any(
                    LINE_FLAG_INFO[flag][0] == 'garbled' for flag in ordered) else 'confidence'
                severity = max((LINE_FLAG_INFO[flag][1] for flag in ordered),
                               key=lambda level: SEVERITY_RANK[level])
                title = LINE_FLAG_INFO[primary][2]
                if page in direct:
                    title = title.replace('混合识别', direct[page] + ' ')
                reason = ''.join(_sentence(_line_flag_reason(flag, line, low_chars)) for flag in ordered)
            else:
                category, severity = 'confidence', 'low'
                title = '识别行带有待复核标记'
                reason = '本行带有未识别的复核标记，请对照原页核对。'
            evidence = {
                'flags': flags,
                'low_characters': low_chars,
                'low_character_indices': [ch['index'] for ch in low_chars],
                'low_character_count': len(low_chars),
                'character_threshold': document.CHARACTER_THRESHOLD,
                'has_candidate': bool(line.get('has_candidate')),
            }
            if line.get('confidence') is not None:
                evidence['confidence'] = line['confidence']
            if line.get('engine'):
                evidence['engine'] = line['engine']
            if line.get('box') is not None:
                evidence['box'] = line['box']
            ctx.add(category, page, title, reason, severity, 'line',
                    block_id=line.get('block_id'), sub=f"line:{line['id']}", evidence=evidence,
                    line_id=line['id'], line_index=line['order'], line_box=line.get('box'))
            if category == 'garbled':
                ctx.garbled_pages.add(page)


def _handle_uncertain(ctx, page, kind, count, evidence=None, reason=None):
    title, severity = UNCERTAIN_TITLES[kind]
    requested = (evidence or {}).get('requested')
    if requested in ('glm-ocr', 'deepseek-ocr-2'):
        title = title.replace('混合识别', _engine_label(requested) + ' ')
    ctx.add('confidence', page, title, reason or UNCERTAIN_REASONS[kind].format(n=count), severity, 'ocr',
            sub=f'uncertain:{kind}', evidence=evidence)


def _handle_event(ctx, ev):
    page = _int(ev.get('page'), 1, ctx.total)
    if page is None:
        return
    outcome = ev.get('hybrid_outcome') if isinstance(ev.get('hybrid_outcome'), str) else None
    why = ev.get('reason') if isinstance(ev.get('reason'), str) else ''
    low = ev.get('low_confidence')
    min_conf = _number(ev.get('min_confidence'))
    suspicious = ev.get('suspicious')

    extra = ev.get('extra_lines')
    if type(extra) is int and extra > 0:
        ctx.add('confidence', page, '专用模型有未定位的转录',
                f'有 {extra} 行转录未能对应原图行框，未写入正文，请核对是否漏行。',
                'medium', 'ocr', sub='unlocated', evidence={'extra_lines': extra})

    if type(low) is int and low > 0:
        lowest = f'（最低 {min_conf:.2f}）' if min_conf is not None else ''
        line_low = ctx.line_flag_count(page, 'low_confidence', ignore_weak=True)
        covered = min(low, line_low) if line_low else 0
        residual = low - covered
        if residual > 0:
            if covered:
                reason = (f'本页有 {low} 行 OCR 识别置信度低于阈值{lowest}，其中 {covered} 行已按识别行列出，'
                          f'另有 {residual} 行未能定位；请对照原页核对文字。')
                evidence = {'low_confidence': residual, 'total': low, 'covered_by_lines': covered,
                            'min_confidence': min_conf, 'engine': ev.get('engine')}
            else:
                reason = f'本页有 {low} 行 OCR 识别置信度低于阈值{lowest}，请对照原页核对文字。'
                evidence = {'low_confidence': low, 'min_confidence': min_conf, 'engine': ev.get('engine')}
            ctx.add('confidence', page, 'OCR 置信度偏低', reason, 'medium', 'ocr',
                    sub='ocr', evidence=evidence)

    if type(suspicious) is int and suspicious > 0:
        line_suspicious = ctx.line_flag_count(page, 'suspicious', ignore_weak=True)
        covered = min(suspicious, line_suspicious) if line_suspicious else 0
        residual = suspicious - covered
        if residual > 0:
            text = f'OCR 输出有 {suspicious} 行含异常字符（如替换字符、私用区字符、控制字符或方框）'
            if covered:
                text += (f'，其中 {covered} 行已按识别行列出，另有 {residual} 行未能定位，'
                         '请对照原页核对。')
                ctx.add('garbled', page, '检测到乱码或异常字符', text, 'high', 'ocr',
                        evidence={'suspicious': residual, 'total': suspicious,
                                  'covered_by_lines': covered, 'engine': ev.get('engine')})
            elif page not in ctx.garbled_pages:
                text += ('，混合识别已尝试用专用模型升级，请对照原页复核。'
                         if outcome == 'upgraded' else '，请对照原页核对。')
                ctx.add_garbled_page(page, text, 'ocr',
                                     {'suspicious': suspicious, 'engine': ev.get('engine')})

    # 混合识别保守保留项：按不确定类型汇总，完整保留已给出的明细与未展开计数。
    uncertain_value = ev.get('uncertain')
    raw_items = ev.get('uncertain_items') if isinstance(ev.get('uncertain_items'), list) else []
    parsed = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        kind = item.get('kind') if isinstance(item.get('kind'), str) else 'uncertain'
        if kind not in UNCERTAIN_TITLES:
            kind = 'uncertain'
        parsed.append({
            'kind': kind,
            'index': _int(item.get('index'), 0, 10**6),
            'box': _box(item.get('box')),
            'confidence': _number(item.get('confidence')),
        })
    # 弱检行是额外漏行证据，不抵扣 OCR 事件中的一般低分/不确定汇总。
    line_list = [line for line in (ctx.lines(page) or [])
                 if 'weak_detection' not in line['flags']]
    used_lines = set()
    residual_items = []
    matched = 0
    for item in parsed:
        match = None
        flag = UNCERTAIN_FLAG_MAP.get(item['kind'])
        if flag and item['box'] is not None:
            for index, line in enumerate(line_list):
                if index in used_lines or flag not in (line.get('flags') or []):
                    continue
                if _boxes_overlap(item['box'], line.get('box')):
                    match = index
                    break
        if match is None:
            residual_items.append(item)
        else:
            used_lines.add(match)
            matched += 1
    grouped = {}
    for item in residual_items:
        grouped.setdefault(item['kind'], []).append(item)
    line_uncertain_flags = sum(
        1 for line in line_list for flag in (line.get('flags') or []) if flag in UNCERTAIN_FLAG_SET)
    extra_line_flags = max(0, line_uncertain_flags - matched)
    total = max(uncertain_value, len(parsed)) if type(uncertain_value) is int and uncertain_value > 0 else len(parsed)
    unlisted = max(0, total - len(parsed) - extra_line_flags)
    counts = {kind: len(group) for kind, group in grouped.items()}
    if unlisted:
        # 被裁掉明细的条目类型未知，只作为未提供明细的不确定项汇总，不猜类型。
        counts['uncertain'] = counts.get('uncertain', 0) + unlisted
        grouped.setdefault('uncertain', [])
    for kind, count in counts.items():
        bucket = {'count': count, 'items': grouped.get(kind, [])}
        reason = None
        if unlisted:
            bucket['total'] = total
            bucket['listed'] = len(parsed)
            if kind == 'uncertain':
                if count > len(bucket['items']):
                    bucket['unlisted'] = count - len(bucket['items'])
                if len(parsed):
                    reason = (f'混合识别共有 {total} 处不确定项，其中 {len(parsed)} 处有明细，'
                              f'另有 {unlisted} 处未提供明细；已保留基础结果，请对照原页核对。')
        if count > len(bucket['items']):
            bucket['unlisted'] = count - len(bucket['items'])
        if ev.get('specialist'):
            bucket['specialist'] = ev.get('specialist')
        if ev.get('requested') in ('glm-ocr', 'deepseek-ocr-2'):
            bucket['requested'] = ev['requested']
        _handle_uncertain(ctx, page, kind, count, bucket, reason)

    if outcome == 'no_specialist':
        ctx.no_specialist_pages.add(page)

    fallback = ev.get('fallback') is True or outcome in ('fallback', 'disabled')
    if fallback:
        requested = _engine_label(ev.get('requested'))
        engine = _engine_label(ev.get('engine'))
        skipped = '跳过该引擎' in why or '先前' in why
        if ev.get('engine') in (None, 'none'):
            base = f'请求的识别引擎 {requested} 未能完成，本页没有可用识别结果。'
        elif outcome == 'disabled' or '此前失败' in why:
            base = f'本书先前专用模型失败，本页不再尝试，已保留 {engine} 基础结果。'
        elif skipped:
            base = f'本书先前 {requested} 请求失败，本页跳过该引擎，已改用 {engine}。'
        elif ev.get('requested') == 'hybrid':
            base = f'本页混合识别尝试专用模型未成功，已保留 {engine} 基础结果。'
        else:
            base = f'请求的识别引擎 {requested} 未能完成，本页已改用 {engine}。'
        if why and not skipped:
            base += f'原因：{_sentence(why)}'
        ctx.add('fallback', page, '识别回退', base, 'medium', 'ocr',
                evidence={'requested': ev.get('requested'), 'engine': ev.get('engine'),
                          'hybrid_outcome': outcome, 'reason': why or None})

    if ev.get('engine') in (None, 'none'):
        text = 'OCR 未识别到文字'
        if why:
            text += f'（{_bare(why)}）'
        text += '；请对照原页确认是否有正文。'
        ctx.add_missing(page, text, 'high', 'ocr')


def _check_ocr(ctx):
    """逐页 OCR 事件与摘要：低置信度、混合识别不确定项、识别回退。"""
    if 'ocr_details' not in ctx.report and 'ocr_summary' not in ctx.report:
        ctx.unknown('ocr', '旧任务未记录逐页 OCR 事件（识别引擎、低置信度、异常字符与识别回退），相关风险未知；可本地重排生成新任务。')
    elif 'ocr_details' not in ctx.report:
        ctx.unknown('ocr_details', '报告缺少逐页 OCR 事件，低置信度与混合识别细节只能依据 OCR 摘要判断。')

    if ctx.details is not None:
        for ev in ctx.details:
            if isinstance(ev, dict):
                _handle_event(ctx, ev)
        no_specialist = ctx.no_specialist_pages
        if ctx.hybrid is not None and isinstance(ctx.hybrid.get('no_specialist_pages'), list):
            for raw in ctx.hybrid['no_specialist_pages']:
                page = _int(raw, 1, ctx.total)
                if page is not None:
                    no_specialist.add(page)
    else:
        no_specialist = ctx.no_specialist_pages
        summary = ctx.ocr_summary or {}
        for raw in summary.get('low_confidence_pages', []) if isinstance(summary.get('low_confidence_pages'), list) else []:
            page = _int(raw, 1, ctx.total)
            if page is not None and ctx.line_flag_count(page, 'low_confidence', ignore_weak=True) == 0:
                ctx.add('confidence', page, 'OCR 置信度偏低',
                        'OCR 摘要记录本页存在低置信度行，请对照原页核对文字。', 'medium', 'ocr',
                        sub='ocr', evidence={'low_confidence': True, 'summary': True})
        for raw in summary.get('suspicious_pages', []) if isinstance(summary.get('suspicious_pages'), list) else []:
            page = _int(raw, 1, ctx.total)
            if page is not None and ctx.line_flag_count(page, 'suspicious', ignore_weak=True) == 0:
                ctx.add_garbled_page(page, 'OCR 摘要记录本页存在含异常字符的识别行，请对照原页核对。', 'ocr',
                                     {'suspicious': True, 'summary': True})
        for raw in summary.get('uncertain_pages', []) if isinstance(summary.get('uncertain_pages'), list) else []:
            page = _int(raw, 1, ctx.total)
            if page is not None and ctx.line_uncertain_count(page, ignore_weak=True) == 0:
                _handle_uncertain(ctx, page, 'uncertain', 1, {'summary': True})
        for raw in summary.get('fallback_pages', []) if isinstance(summary.get('fallback_pages'), list) else []:
            page = _int(raw, 1, ctx.total)
            if page is not None:
                ctx.add('fallback', page, '识别回退', 'OCR 摘要记录本页使用了回退的识别引擎，请对照原页核对。',
                        'medium', 'ocr', evidence={'summary': True})
        if ctx.hybrid is not None and isinstance(ctx.hybrid.get('no_specialist_pages'), list):
            for raw in ctx.hybrid['no_specialist_pages']:
                page = _int(raw, 1, ctx.total)
                if page is not None:
                    no_specialist.add(page)
    if no_specialist:
        pages = sorted(no_specialist)
        shown = '、'.join(str(p) for p in pages[:10]) + (' 等' if len(pages) > 10 else '')
        ctx.notice(f'混合识别有 {len(pages)} 页未找到可用的专用模型（第 {shown} 页），这些页面按基础 OCR 结果处理；低置信度与异常字符仍会单独列出。')


def _check_coverage(ctx):
    """扫描正文覆盖检查：无法补全的页与转换时检测到的乱码。"""
    if 'coverage_pages' not in ctx.report:
        ctx.unknown('coverage', '旧任务未记录扫描正文覆盖与补字结果，疑似正文缺失只依据未识别文字页与空块判断；可本地重排生成新任务。')
    if ctx.coverage_pages is None:
        return
    for entry in ctx.coverage_pages:
        if not isinstance(entry, dict):
            continue
        page = _int(entry.get('page'), 1, ctx.total)
        if page is None:
            continue
        ctx.coverage_entries.append(entry)
        reason = entry.get('reason') if isinstance(entry.get('reason'), str) else ''
        if entry.get('unresolved') is True:
            detail = _sentence(reason) if reason else '疑似正文未补全。'
            ctx.add_missing(page, f'扫描正文覆盖检查：{detail}补字后可能仍有内容未能识别，请对照原页核对。',
                            'high', 'coverage')
        if entry.get('garbled') is True:
            ctx.add_garbled_page(page, '转换时检测到原文字层疑似乱码，PDF 中可能保留原乱码，请对照原页核对。',
                                 'coverage', {'coverage_code': entry.get('code')})


def _check_pages_without_text(ctx):
    raw = ctx.report.get('pages_without_text')
    if not isinstance(raw, list):
        return
    for value in raw:
        page = _int(value, 1, ctx.total)
        if page is not None:
            ctx.add_missing(page, 'OCR 未识别到文字，本页保留整页原图；请对照原页确认是否有正文。', 'high', 'report')


def _warning_page(warn):
    match = PAGE_HINT_RE.search(warn)
    return _int(int(match.group(1)), 1, 10**9) if match else None


def _handle_warning(ctx, warn):
    # 1) 原文字层乱码提示（仅在缺少块级证据时生成页级项）。
    garble = GARBLE_WARNING_RE.search(warn)
    if garble:
        target = _int(int(garble.group(1)), 1, ctx.total)
        if target is not None:
            ctx.add_garbled_page(target, warn, 'warning')
        return
    # 2) 旧任务缺少逐页事件时，从警告中恢复回退页。
    fallback = FALLBACK_WARNING_RE.search(warn)
    if fallback:
        target = _int(int(fallback.group(1)), 1, ctx.total)
        if target is not None and ctx.details is None:
            ctx.add('fallback', target, '识别回退', warn, 'medium', 'warning')
        return
    # 3) 版面模型中途不可用。
    layout = LAYOUT_FALLBACK_RE.search(warn)
    if layout:
        target = _int(int(layout.group(1)), 1, ctx.total)
        if target is not None:
            ctx.add('layout', target, '版面模型回退', warn, 'medium', 'layout',
                    sub='model-fallback', evidence={'layout_engine': ctx.report.get('layout_engine')})
        return
    page = _warning_page(warn)
    # 4) 目录/书签相关提示。
    if any(word in warn for word in ('目录', '书签', '章节')):
        if ctx.outline_source == '按页导航' and '未找到可靠的章节标题' in warn:
            return  # 已由目录来源检查生成同一项
        if any(word in warn for word in OUTLINE_PROBLEM_KEYS):
            target = page if page is not None else ctx.toc_anchor
            severity = 'medium' if any(word in warn for word in OUTLINE_HARD_KEYS) else 'low'
            ctx.add('outline', target, '目录需要检查', warn, severity, 'warning')
        else:
            ctx.notice(warn)
        return
    # 5) 汇总性提示已由明细覆盖，不再重复生成异常项。
    if any(pattern.search(warn) for pattern in SUMMARY_WARNING_RES):
        return
    # 6) 其余带页码的提示归入版面/其他，无页码的作为全书提示。
    if page is not None and 1 <= page <= ctx.total:
        ctx.add('layout', page, '转换提示', warn, 'low', 'warning', sub='warning', evidence={'warning': warn})
    else:
        ctx.notice(warn)


def _check_warnings(ctx):
    if 'warnings' not in ctx.report:
        ctx.unknown('warnings', '旧任务转换报告缺少提示信息，部分转换提示无法汇总。')
    for warn in ctx.warnings:
        _handle_warning(ctx, warn)


def _check_outline(ctx):
    if ctx.outline_source is None and 'outline' not in ctx.report:
        ctx.unknown('outline', '旧任务未记录目录来源，无法判断书签是否由按页导航回退生成。')
    elif ctx.outline_source == '按页导航':
        ctx.add('outline', ctx.toc_anchor, '目录需要检查',
                '未找到可靠的章节标题，目录按页自动生成；请检查目录书签并补充章节标题。', 'medium', 'report')
    previous_page = None
    for index, entry in enumerate(ctx.toc, 1):
        if not (isinstance(entry, list) and len(entry) == 3):
            continue
        title = entry[1] if isinstance(entry[1], str) else ''
        page = _int(entry[2], 1, ctx.total)
        if page is None:
            continue
        if previous_page is not None and page < previous_page:
            ctx.add('outline', page, '目录页码顺序异常',
                    f'目录第 {index} 条“{_snippet(title)}”指向第 {page} 页，早于前一条的第 {previous_page} 页；若并非有意回退，请调整书签顺序或页码。',
                    'low', 'draft', sub=f'order:{index}', evidence={'entry': index, 'previous_page': previous_page})
        previous_page = page


def _formula_block_id(ctx, page, ordinal):
    original = ctx.original_blocks(page)
    if original is None or type(ordinal) is not int or ordinal < 1:
        return None
    non_margin = [b for b in original if _margin_role(b) is None]
    if ordinal > len(non_margin):
        return None
    return non_margin[ordinal - 1].get('id')


def _formula_item(ctx, page, record, status, raw_reason, block_id):
    if status == 'review':
        title = '公式需人工核对'
        reason = f'公式回验提示：{_sentence(raw_reason) or "回验未通过或置信度不足，已保留原图。"}'
    elif status == 'failed':
        title = '公式识别或回验失败'
        reason = f'公式处理失败：{_sentence(raw_reason) or "未能完成识别或回验，已保留原图。"}'
    elif status == 'unavailable':
        title = '公式模型不可用'
        reason = f'公式模型不可用：{_sentence(raw_reason) or "本机缺少公式模型，已保留原图。"}'
    else:
        title = '公式需要核对'
        reason = f'公式状态为 {status}：{_sentence(raw_reason) or "请对照原页核对。"}'
    record_id = str(record.get('id') or f"{record.get('block')}-{record.get('inline')}")
    ctx.add('formula', page, title, reason, 'medium', 'formula', block_id=block_id, sub=record_id,
            evidence={'status': status, 'mode': record.get('mode') if isinstance(record.get('mode'), str) else None,
                      'score': _number(record.get('score')), 'inline': record.get('inline') is True,
                      'record': record_id,
                      'epub': record.get('epub') if isinstance(record.get('epub'), str) else None})
    ctx.formula_pages.add(page)


def _check_formula(ctx):
    if 'formula_summary' not in ctx.report and 'formulas' not in ctx.report:
        ctx.unknown('formula', '旧任务未记录公式回验汇总，公式风险未知；可本地重排生成新任务。')
    summary = ctx.formula_summary
    if isinstance(summary, dict) and isinstance(summary.get('review_pages'), list):
        ctx.formula_review_pages = {p for p in (_int(v, 1, ctx.total) for v in summary['review_pages']) if p is not None}
    if ctx.formula_records is not None:
        for record in ctx.formula_records:
            if not isinstance(record, dict):
                continue
            page = _int(record.get('page'), 1, ctx.total)
            if page is None:
                continue
            status = record.get('status') if isinstance(record.get('status'), str) else 'unknown'
            mode = record.get('mode') if isinstance(record.get('mode'), str) else None
            if (status in ('verified', 'confirmed') and mode != 'image') or status == 'image':
                continue
            raw_reason = record.get('reason') if isinstance(record.get('reason'), str) and record.get('reason').strip() else ''
            block_id = _formula_block_id(ctx, page, record.get('block'))
            _formula_item(ctx, page, record, status, raw_reason, block_id)
    for page in sorted(ctx.formula_review_pages - ctx.formula_pages):
        ctx.add('formula', page, '公式需人工核对',
                '转换报告记录本页有公式未通过回验，已保留原图，请对照原页核对。', 'medium', 'formula',
                evidence={'review_pages': True})


def _check_margins(ctx):
    if 'margin_items' not in ctx.report:
        ctx.unknown('margin', '旧任务未记录页眉页脚识别依据，页边判定是否可靠无法核实。')
    for page in range(1, ctx.total + 1):
        blocks = ctx.current_blocks(page)
        if blocks is None:
            continue
        for block in blocks:
            role = _margin_role(block)
            if not role:
                continue
            info = block.get('margin') if isinstance(block.get('margin'), dict) else {}
            hits = info.get('hits')
            name = MARGIN_NAMES.get(role, '页边')
            snippet = _snippet(_text(block))
            if ctx.total >= 4 and type(hits) is int and hits <= 1:
                ctx.add('margin', page, '页边判定依据较弱',
                        f'本页{name}“{snippet}”仅出现 {hits} 次，自动排除依据较弱；请确认它不是正文、图注或公式。',
                        'medium', 'semantic', block_id=block.get('id'), sub='weak',
                        evidence={'role': role, 'reason': info.get('reason'), 'hits': hits,
                                  'printed': info.get('printed'), 'box': _box(block.get('box'))})
            norm = _norm_text(_text(block))
            box = _box(block.get('box'))
            height = (box[3] - box[1]) if box else 0
            if role != 'page_number' and (len(norm) >= 50 or height >= 90):
                ctx.add('margin', page, '页边区域可能包含正文',
                        f'本页{name}“{snippet}”文字较长或区域较高（高 {round(height)}/1000），可能误含正文；请确认是否应在 EPUB 中排除。',
                        'low', 'semantic', block_id=block.get('id'), sub='wide',
                        evidence={'role': role, 'text_length': len(norm), 'box_height': height, 'hits': hits})
    if ctx.margin_items is None:
        return
    for item in ctx.margin_items:
        if not isinstance(item, dict):
            continue
        page = _int(item.get('page'), 1, ctx.total)
        if page is None or ctx.original_blocks(page) is not None:
            continue
        hits = item.get('hits')
        if ctx.total >= 4 and type(hits) is int and hits <= 1:
            role = item.get('role') if isinstance(item.get('role'), str) else ''
            name = MARGIN_NAMES.get(role, '页边')
            ctx.add('margin', page, '页边判定依据较弱',
                    f'本页{name}判定仅出现 {hits} 次，自动排除依据较弱；请打开本页确认未误排除正文。',
                    'medium', 'report', sub='weak',
                    evidence={'role': role, 'hits': hits, 'reason': item.get('reason')})


def _low_confidence_item(ctx, page, block, kind, role):
    confidence = _number(block.get('confidence'))
    if confidence is None or confidence >= REGION_LOW_CONFIDENCE or role:
        return
    bid = block.get('id')
    if kind in VISUAL:
        label = VISUAL_NAMES[kind]
        ctx.add(kind, page, f'{label}区域置信度偏低',
                f'原始识别的{label}区域置信度为 {confidence:.2f}，低于 {REGION_LOW_CONFIDENCE:.2f}，请对照原页确认区域范围与内容。',
                'medium', 'semantic', block_id=bid, evidence={'confidence': round(confidence, 3), 'kind': kind})
    else:
        ctx.add('confidence', page, '文字块置信度偏低',
                f'原始识别文字块的置信度为 {confidence:.2f}，低于 {REGION_LOW_CONFIDENCE:.2f}，请对照原页核对文字。',
                'medium', 'semantic', block_id=bid, evidence={'confidence': round(confidence, 3)})


def _table_has_structure(block):
    return isinstance(block, dict) and isinstance(block.get('rows'), list) and bool(block['rows'])


def _check_visual(ctx):
    """语义页中的区域置信度、未保留结构的表格，以及旧任务的区域证据。"""
    for page in range(1, ctx.total + 1):
        original = ctx.original_blocks(page)
        if original is None:
            continue
        current = _block_index(ctx.current_blocks(page))
        for block in original:
            kind = block.get('kind')
            bid = block.get('id')
            _low_confidence_item(ctx, page, block, kind, _margin_role(block))
            if kind == 'table' and not block.get('rows'):
                now = current.get(bid) if bid else None
                structured = _table_has_structure(now)
                if structured:
                    title = '原始识别未保留表格结构'
                    reason = ('原始识别未保留表格的单元格结构；当前校订稿已生成表格结构，'
                              '可直接逐格编辑并核对单元格内容。')
                elif now is None or now.get('excluded'):
                    title = '表格未保留单元格结构'
                    reason = ('原始识别未保留表格的单元格结构；当前校订稿已移除或排除该表格，'
                              '如需保留可编辑表格，请恢复后点击“编辑表格”生成表格结构。')
                else:
                    title = '表格未保留单元格结构'
                    reason = ('原始识别未保留表格的单元格结构，本页表格将以图片保留；'
                              '如需逐格校对，请点击“编辑表格”生成表格结构。')
                ctx.add('table', page, title, reason, 'low', 'semantic', block_id=bid,
                        evidence={'format': 'image', 'draft_structured': structured})
    if ctx.epub_regions is None:
        return
    for region in ctx.epub_regions:
        if not isinstance(region, dict):
            continue
        page = _int(region.get('page'), 1, ctx.total)
        if page is None or ctx.original_blocks(page) is not None:
            continue
        kind = region.get('kind') if isinstance(region.get('kind'), str) else ''
        confidence = _number(region.get('confidence'))
        if kind == 'table' and region.get('format') == 'image':
            structured = any(
                _table_has_structure(block) for block in (ctx.current_blocks(page) or [])
                if isinstance(block, dict) and block.get('kind') == 'table' and not block.get('excluded'))
            if structured:
                title = '原始识别未保留表格结构'
                reason = ('转换报告显示本页表格原始以图片保留；当前校订稿已生成表格结构，'
                          '可直接逐格编辑并核对单元格内容。')
            else:
                title = '表格未保留单元格结构'
                reason = ('转换报告显示本页表格以图片保留，未保留单元格结构；'
                          '如需逐格校对，请点击“编辑表格”生成表格结构。')
            ctx.add('table', page, title, reason, 'low', 'report',
                    evidence={'format': 'image', 'confidence': confidence,
                              'draft_structured': structured})
        if kind in VISUAL and confidence is not None and confidence < REGION_LOW_CONFIDENCE:
            label = VISUAL_NAMES[kind]
            ctx.add(kind, page, f'{label}区域置信度偏低',
                    f'转换报告记录本页{label}区域置信度为 {confidence:.2f}，低于 {REGION_LOW_CONFIDENCE:.2f}，请对照原页确认区域范围与内容。',
                    'medium', 'report', sub='region', evidence={'confidence': round(confidence, 3), 'kind': kind})


def _check_draft_page(ctx, page, blocks):
    """当前草稿的页内检查：空块、整页无正文、重复文字、区域重叠与顺序。"""
    text_blocks = []
    visual_blocks = []
    for index, block in enumerate(blocks):
        bid = block.get('id')
        kind = block.get('kind')
        role = _margin_role(block)
        if kind in VISUAL:
            if not block.get('excluded'):
                visual_blocks.append(block)
            continue
        if role:
            continue
        if not block.get('excluded') and not _text(block).strip():
            ctx.add_missing(page, '当前校订稿的文字块没有内容；请补充文字、排除或删除该块。',
                            'medium', 'draft', block_id=bid, sub='empty')
        if not block.get('excluded') and _text(block).strip():
            text_blocks.append((index, block))
    # 整页由未排除的图表/表格/公式构成时属于正常的图片页，不据此推断正文缺失；
    # 覆盖检查、未识别文字页与 OCR 事件另行提供扫描缺字证据。
    if blocks and not text_blocks and not visual_blocks:
        ctx.add_missing(page, '当前校订稿本页没有可导出的正文文字（仅有图表或已全部排除）；若原页有正文，请检查是否漏识别。',
                        'medium', 'draft')

    # 重复文字：同一页内忽略空白与全半角差异后内容相同，且两块位置相邻或重叠
    # （表单里重复的短标签往往相距较远，不属于重复识别）。
    seen = {}
    candidates = []
    for index, block in enumerate(blocks):
        bid = block.get('id')
        kind = block.get('kind')
        if block.get('excluded') or _margin_role(block) or kind in VISUAL:
            continue
        norm = _norm_text(_text(block))
        if len(norm) >= 12:
            if norm in seen:
                first_index, first_id = seen[norm]
                first_box = _box(blocks[first_index].get('box'))
                box = _box(block.get('box'))
                if first_box is None or box is None or _near(first_box, box):
                    ctx.add('duplicate', page, '本页内容重复',
                            f'本页第 {index + 1} 块与第 {first_index + 1} 块文字相同，可能是重复识别或重复排版，请确认是否保留。',
                            'medium', 'draft', block_id=bid, sub='repeat',
                            evidence={'first_block': first_id, 'length': len(norm)})
            else:
                seen[norm] = (index, bid)
        box = _box(block.get('box'))
        if box:
            area = (box[2] - box[0]) * (box[3] - box[1])
            if area > 400:
                candidates.append((index, block, box, area, norm))
    _check_overlaps(ctx, page, candidates)
    _check_reading_order(ctx, page, candidates)


def _near(first, second, limit=60):
    """两个区域在横纵方向都相距不超过 ``limit``（千分比）或相交。"""
    x_gap = max(0.0, max(first[0], second[0]) - min(first[2], second[2]))
    y_gap = max(0.0, max(first[1], second[1]) - min(first[3], second[3]))
    return x_gap <= limit and y_gap <= limit


def _check_overlaps(ctx, page, candidates):
    flagged = set()
    for x in range(len(candidates)):
        ai, a, abox, aarea, anorm = candidates[x]
        for y in range(x + 1, len(candidates)):
            bi, b, bbox, barea, bnorm = candidates[y]
            if b.get('id') in flagged:
                continue
            width = min(abox[2], bbox[2]) - max(abox[0], bbox[0])
            height = min(abox[3], bbox[3]) - max(abox[1], bbox[1])
            if width <= 0 or height <= 0:
                continue
            ratio = (width * height) / min(aarea, barea)
            if ratio < .6:
                continue
            if anorm == bnorm and len(anorm) >= 12:
                continue  # 已由重复文字项覆盖
            ctx.add('duplicate', page, '内容块区域重叠',
                    f'第 {bi + 1} 块与第 {ai + 1} 块的内容区域重叠超过 60%，可能重复框选了同一区域；请检查阅读顺序或合并内容。',
                    'low', 'draft', block_id=b.get('id'), sub='overlap',
                    evidence={'overlap': round(ratio, 2), 'with': a.get('id')})
            flagged.add(b.get('id'))


def _check_reading_order(ctx, page, candidates):
    ordered = [(index, block, box) for index, block, box, _area, _norm in candidates
               if box[2] - box[0] >= 350]
    for k in range(len(ordered) - 1):
        ai, a, abox = ordered[k]
        bi, b, bbox = ordered[k + 1]
        overlap = min(abox[2], bbox[2]) - max(abox[0], bbox[0])
        if overlap / min(abox[2] - abox[0], bbox[2] - bbox[0]) < .5:
            continue
        if bbox[1] < abox[1] - 40:
            ctx.add('order', page, '阅读顺序可能异常',
                    f'第 {bi + 1} 块位于第 {ai + 1} 块上方，但阅读顺序排在其后；请确认段落顺序或调整框位置。',
                    'low', 'draft', block_id=b.get('id'),
                    evidence={'previous_block': a.get('id'), 'previous_box': abox, 'box': bbox})


def _check_draft(ctx):
    for page in range(1, ctx.total + 1):
        blocks = ctx.current_blocks(page)
        if blocks is not None:
            _check_draft_page(ctx, page, blocks)


def _check_layout(ctx):
    if 'layout_pages' not in ctx.report:
        ctx.unknown('layout', '旧任务未记录逐页版面统计，版面与阅读顺序只能依据语义页判断。')


# ---------------------------------------------------------------- 汇总与输出


def _facts(ctx):
    regions_count = {'figure': 0, 'table': 0, 'formula': 0}
    region_known = False
    for page in range(1, ctx.total + 1):
        blocks = ctx.original_blocks(page)
        if blocks is None:
            continue
        region_known = True
        for block in blocks:
            if block.get('kind') in regions_count:
                regions_count[block['kind']] += 1
    if ctx.epub_regions is not None:
        for region in ctx.epub_regions:
            if not isinstance(region, dict) or region.get('kind') not in regions_count:
                continue
            page = _int(region.get('page'), 1, ctx.total)
            if page is None or ctx.original_blocks(page) is not None:
                continue
            region_known = True
            regions_count[region['kind']] += 1
    coverage = None
    if ctx.coverage_pages is not None:
        coverage = {
            'pages': len(ctx.coverage_entries),
            'supplemented': sum(1 for e in ctx.coverage_entries if e.get('supplement') is True),
            'unresolved': sum(1 for e in ctx.coverage_entries if e.get('unresolved') is True),
        }
    formula = None
    if ctx.formula_summary is not None or ctx.formula_records is not None:
        summary = ctx.formula_summary or {}
        formula = {
            'total': _int(summary.get('total'), 0, 10**6) if ctx.formula_summary is not None else (
                len(ctx.formula_records) if ctx.formula_records is not None else None),
            'mathml': _int(summary.get('mathml'), 0, 10**6) if ctx.formula_summary is not None else None,
            'review_pages': sorted(ctx.formula_review_pages),
            'statuses': summary.get('statuses') if isinstance(summary.get('statuses'), dict) else None,
        }
    layout = None
    if 'layout_pages' in ctx.report or ctx.report.get('layout_engine'):
        layout = {
            'engine': ctx.report.get('layout_engine') if isinstance(ctx.report.get('layout_engine'), str) else None,
            'model_pages': _int(ctx.report.get('layout_model_pages'), 0, 10**6),
            'pages': len(ctx.layout_pages) if ctx.layout_pages is not None else None,
        }
    return {
        'pages': ctx.total,
        'ocr_pages': _int(ctx.report.get('ocr_pages'), 0, 10**6),
        'text_pages': _int(ctx.report.get('text_pages'), 0, 10**6),
        'vision_calls': _int(ctx.report.get('vision_calls'), 0, 10**6),
        'decision_calls': _int(ctx.report.get('decision_calls'), 0, 10**6),
        'ocr_engine': ctx.ocr_summary.get('engine') if isinstance(ctx.ocr_summary, dict) and isinstance(ctx.ocr_summary.get('engine'), str) else None,
        'coverage': coverage,
        'formula': formula,
        'layout': layout,
        'margins': len(ctx.margin_items) if ctx.margin_items is not None else None,
        'regions': regions_count if region_known else None,
        'warnings': len(ctx.warnings) if 'warnings' in ctx.report else None,
    }


def _dedupe_unknowns(unknowns):
    seen = set()
    unique = []
    for item in unknowns:
        key = (item['scope'], item['message'])
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def _summarize(ctx):
    rank = {}
    for page in range(1, ctx.total + 1):
        for index, block in enumerate(ctx.current_blocks(page) or []):
            rank[(page, block.get('id'))] = index
    category_rank = {name: i for i, name in enumerate(CATEGORY_ORDER)}

    def block_index(page, block_id):
        """当前草稿中的块序号（1 起）；已删除的块回退解析原始块标识。"""
        if not block_id:
            return None
        if (page, block_id) in rank:
            return rank[(page, block_id)] + 1
        match = re.search(r'-b(\d+)$', block_id)
        return int(match.group(1)) if match else None

    def sort_key(entry):
        _, page, block_id, sub = entry['key']
        return (page, category_rank[entry['category']],
                -1 if block_id is None else rank.get((page, block_id), 10**6),
                entry.get('line_index') or 0, str(sub or ''))

    per_page_category = Counter()
    items = []
    for entry in sorted(ctx.col.entries.values(), key=sort_key):
        key = (entry['page'], entry['category'])
        per_page_category[key] += 1
        item = {
            'id': f"q{entry['page']:04d}-{entry['category']}-{per_page_category[key]}",
            'page': entry['page'],
            'block_id': entry['block_id'],
            'block_index': block_index(entry['page'], entry['block_id']),
            'category': entry['category'],
            'category_label': CATEGORY_LABELS[entry['category']],
            'severity': entry['severity'],
            'severity_label': SEVERITY_LABELS[entry['severity']],
            'title': entry['title'],
            'reason': ''.join(entry['reasons']),
            'source': '+'.join(entry['sources']),
            'evidence': entry['evidence'],
        }
        if entry.get('line_id'):
            item['line_id'] = entry['line_id']
            item['review_status'] = ctx.line_review_status(entry['page'], entry['line_id'])
            if entry.get('line_index') is not None:
                item['line_index'] = entry['line_index']
            if 'box' not in item['evidence']:
                item['evidence']['box'] = entry.get('line_box')
        items.append(item)

    all_pages = set(range(1, ctx.total + 1))
    item_pages = {item['page'] for item in items}
    clean_pages = all_pages - item_pages
    summary = {
        'items': len(items),
        'anomaly_pages': len(item_pages),
        'reviewed_pages': len(ctx.reviewed),
        'unreviewed_pages': ctx.total - len(ctx.reviewed),
        'reviewed_anomaly_pages': len(item_pages & ctx.reviewed_set),
        'unreviewed_anomaly_pages': len(item_pages - ctx.reviewed_set),
        'clean_pages': len(clean_pages),
        'clean_reviewed_pages': len(clean_pages & ctx.reviewed_set),
        'clean_unreviewed_pages': len(clean_pages - ctx.reviewed_set),
        'unknown_pages': len(ctx.missing_set),
        'verified_pages': ctx.total - len(ctx.missing_set),
    }
    category_items = Counter(item['category'] for item in items)
    category_pages = {}
    for item in items:
        category_pages.setdefault(item['category'], set()).add(item['page'])
    categories = [{
        'key': name,
        'label': CATEGORY_LABELS[name],
        'items': category_items.get(name, 0),
        'pages': len(category_pages.get(name, ())),
    } for name in CATEGORY_ORDER]
    severity_counts = {level: sum(1 for item in items if item['severity'] == level)
                       for level in ('high', 'medium', 'low')}
    return {
        'revision': ctx.draft.get('revision') if type(ctx.draft.get('revision')) is int else 0,
        'title': ctx.draft.get('title') if isinstance(ctx.draft.get('title'), str) else '',
        'total_pages': ctx.total,
        'reviewed_pages': ctx.reviewed,
        'summary': summary,
        'categories': categories,
        'severity_counts': severity_counts,
        'items': items,
        'unknowns': _dedupe_unknowns(ctx.unknowns),
        'unknown_pages': ctx.missing,
        'notices': ctx.col.notices,
        'facts': _facts(ctx),
        'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
    }


def build_report(total, report, draft, semantic, missing_semantic):
    """根据报告、草稿与语义页生成质量报告。所有输入均已由调用方限定在任务目录内。"""
    ctx = _Context(total, report, draft, semantic, missing_semantic)
    if ctx.missing:
        ctx.unknown('semantic',
                    f'缺少或无法读取 {len(ctx.missing)} 页语义页数据，无法检查这些页的文字块、重复、阅读顺序、空块与表格结构；打开对应页或本地重排后可补全。',
                    pages=ctx.missing)
    # 顺序有意义：行级与块级乱码先生成，后续页级乱码提示据此避免重复；
    # 旧任务没有 lines 时保持原有页级聚合。
    _check_lines(ctx)
    _check_garbled_blocks(ctx)
    _check_ocr(ctx)
    _check_coverage(ctx)
    _check_pages_without_text(ctx)
    _check_warnings(ctx)
    _check_outline(ctx)
    _check_formula(ctx)
    _check_margins(ctx)
    _check_visual(ctx)
    _check_draft(ctx)
    _check_layout(ctx)
    return _summarize(ctx)


# ---------------------------------------------------------------- 文字报告


def render_markdown(data: dict) -> str:
    summary = data.get('summary', {})
    title = data.get('title') or '未命名书籍'
    items = data.get('items', [])
    line_items = [item for item in items if item.get('line_id')]
    line_review_note = []
    if line_items:
        pending = sum(1 for item in line_items if (item.get('review_status') or 'pending') == 'pending')
        handled = len(line_items) - pending
        line_review_note = [
            f"- 识别行异常：{len(line_items)} 行（待复核 {pending} 行，已处理 {handled} 行）；"
            "整页已核对与行级处理分别统计",
        ]
    lines = [
        f'# 《{title}》全书质量报告',
        '',
        f"- 校订版本：v{data.get('revision', 0)}",
        f"- 生成时间：{data.get('generated_at', '')}",
        f"- 页数：共 {data.get('total_pages', 0)} 页",
        f"- 异常：{summary.get('items', 0)} 项，涉及 {summary.get('anomaly_pages', 0)} 页",
        f"- 已核对：{summary.get('reviewed_pages', 0)} 页，其中 {summary.get('reviewed_anomaly_pages', 0)} 页仍有异常记录",
        f"- 未发现异常：{summary.get('clean_pages', 0)} 页（已核对 {summary.get('clean_reviewed_pages', 0)} 页，未核对 {summary.get('clean_unreviewed_pages', 0)} 页）",
        *line_review_note,
        '',
        '## 类型统计',
        '',
        '| 类型 | 项数 | 涉及页数 |',
        '| --- | --- | --- |',
    ]
    for category in data.get('categories', []):
        lines.append(f"| {category['label']} | {category['items']} | {category['pages']} |")
    counts = data.get('severity_counts', {})
    lines += [
        '',
        '## 风险统计',
        '',
        f"- 高风险：{counts.get('high', 0)} 项",
        f"- 中风险：{counts.get('medium', 0)} 项",
        f"- 低风险：{counts.get('low', 0)} 项",
    ]
    unknowns = data.get('unknowns', [])
    if unknowns:
        lines += ['', '## 旧任务或缺失数据（未检查项）', '']
        for item in unknowns:
            suffix = ''
            pages = item.get('pages')
            if isinstance(pages, list) and pages:
                shown = '、'.join(str(p) for p in pages[:30]) + (' 等' if len(pages) > 30 else '')
                suffix = f'（页码：{shown}）'
            lines.append(f"- {item.get('message', '')}{suffix}")
    notices = data.get('notices', [])
    if notices:
        lines += ['', '## 全书提示', '']
        lines += [f'- {note}' for note in notices]
    reviewed = set(data.get('reviewed_pages', []))
    lines += ['', '## 异常明细', '']
    if not items:
        lines.append('未发现异常。')
    current_page = None
    for item in items:
        if item['page'] != current_page:
            current_page = item['page']
            state = '已核对' if current_page in reviewed else '未核对'
            lines += ['', f"### 第 {current_page} 页（{state}）", '']
        if item.get('block_index') is not None:
            block = f"，第 {item['block_index']} 块"
        elif item.get('block_id'):
            block = f"，块 `{item['block_id']}`"
        else:
            block = ''
        line_part = ''
        if item.get('line_id'):
            status = item.get('review_status')
            if status not in LINE_REVIEW_LABELS:
                status = 'pending'
            line_part = f"，识别行 `{item['line_id']}`（{LINE_REVIEW_LABELS[status]}）"
        lines.append(
            f"- **{item['severity_label']} · {item['category_label']}**：{item['title']}{block}{line_part}")
        lines.append(f"  - {item['reason']}")
        if item.get('line_id'):
            evidence = item.get('evidence') if isinstance(item.get('evidence'), dict) else {}
            extra = []
            flags = evidence.get('flags')
            if isinstance(flags, list) and flags:
                extra.append('标记：' + '、'.join(str(flag) for flag in flags))
            positions = evidence.get('low_character_indices')
            if isinstance(positions, list) and positions:
                shown = '、'.join(str(position) for position in positions[:30])
                extra.append('低分字符序号：' + shown + (' 等' if len(positions) > 30 else ''))
            elif evidence.get('low_character_count'):
                extra.append(f"低分字符：{evidence['low_character_count']} 个")
            if extra:
                lines.append('  - ' + '；'.join(extra))
    lines.append('')
    return '\n'.join(lines)


# ---------------------------------------------------------------- Web 接口


def _semantic_signature(semantic_dir: Path):
    count = 0
    latest = 0
    size = 0
    try:
        with os.scandir(semantic_dir) as entries:
            for entry in entries:
                if not entry.name.endswith('.json'):
                    continue
                try:
                    stat = entry.stat()
                except OSError:
                    continue
                count += 1
                latest = max(latest, stat.st_mtime_ns)
                size += stat.st_size
    except OSError:
        pass
    return count, latest, size


def _file_signature(path: Path):
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def mount_quality(app, root, jobs, store, read_json):
    """挂载质量报告接口。``root`` 为校订前缀（/api/jobs/{ident}/proof）。"""
    cache: OrderedDict = OrderedDict()
    cache_lock = threading.Lock()
    # Only retain one book's compact evidence across draft revisions. The cache
    # is scoped to the local workbench, and never contains candidate text.
    recent = None

    def signature(state):
        return (
            _file_signature(state.output / 'report.json'),
            _semantic_signature(state.output / 'semantic'),
            _file_signature(state.path),
        )

    def load_semantic(state):
        semantic, missing = {}, []
        folder = state.output / 'semantic'
        for page in range(1, state.total + 1):
            try:
                data = json.loads((folder / f'{page}.json').read_bytes())
            except (OSError, ValueError):
                missing.append(page)
                continue
            page_data = _normalize_page(data)
            if page_data is not None:
                # 读取时即压缩行摘要，整书质量检查不常驻字符框等稠密证据。
                semantic[page] = page_data
            else:
                missing.append(page)
        return semantic, missing

    def get_report(ident: str):
        nonlocal recent
        with jobs.lock:
            state = store(ident)
        # 目录扫描与统计在锁外进行，避免阻塞后台任务状态更新。
        sig = signature(state)
        source_key = (ident, state.total, sig[:2])
        with cache_lock:
            cached = cache.get(ident)
            if cached is not None and cached[0] == sig:
                cache.move_to_end(ident)
                return cached[1]
            evidence = recent[1] if recent and recent[0] == source_key else None
        try:
            report = json.loads((state.output / 'report.json').read_bytes())
        except (OSError, ValueError):
            raise HTTPException(422, '转换报告缺失或损坏，无法进行质量检查；请重新转换或本地重排') from None
        if not isinstance(report, dict):
            raise HTTPException(422, '转换报告格式异常，无法进行质量检查；请重新转换或本地重排')
        try:
            draft = state.load()
        except (OSError, ValueError, KeyError, TypeError):
            raise HTTPException(422, '无法读取校订稿或转换报告，无法进行质量检查') from None
        if not isinstance(draft, dict):
            raise HTTPException(422, '校订稿格式异常，无法进行质量检查')
        if evidence is None:
            evidence = load_semantic(state)
            with cache_lock:
                recent = (source_key, evidence)
        semantic, missing = evidence
        result = build_report(state.total, report, draft, semantic, missing)
        with cache_lock:
            cache[ident] = (sig, result)
            cache.move_to_end(ident)
            while len(cache) > CACHE_LIMIT:
                cache.popitem(last=False)
        return result

    @app.get(root + '/quality')
    def quality(ident: str):
        return get_report(ident)

    @app.get(root + '/quality/report')
    def download(ident: str, format: str = 'json'):
        if format not in ('json', 'md'):
            raise HTTPException(422, '报告格式仅支持 json 或 md')
        with jobs.lock:
            state = store(ident)
        data = get_report(ident)
        if format == 'json':
            body = json.dumps(data, ensure_ascii=False, indent=2)
            media, ext = 'application/json; charset=utf-8', 'json'
        else:
            body = render_markdown(data)
            media, ext = 'text/markdown; charset=utf-8', 'md'
        title = Path(state.name).stem[:60].strip() or '未命名'
        revision = data.get('revision', 0)
        disposition = (
            f'attachment; filename="quality-report-v{revision}.{ext}"; '
            f"filename*=UTF-8''{quote(f'{title}-质量报告-v{revision}.{ext}', safe='')}"
        )
        return Response(body, media_type=media, headers={'Content-Disposition': disposition})
