"""校订稿的严格输入边界。客户端只能提交语义数据，资源和路径来自本机原始任务。"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

from fastapi import HTTPException

from ebkit.conversion.proof import TYPES, VISUAL
from ebkit.infra.jsonio import atomic_write_text


def check(condition, detail):
    if not condition:
        raise HTTPException(400, detail)


def string(value, length=100000):
    check(isinstance(value, str) and len(value) <= length and not re.search(
        r'[\x00-\x08\x0b-\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]', value), '文字长度或字符格式不符合要求')
    return value


def number(value, maximum):
    check(type(value) is int and 1 <= value <= maximum, f'数值必须为 1 至 {maximum} 的整数')
    return value


def validate_box(box):
    check(isinstance(box, list) and len(box) == 4 and
          all(type(x) in (int, float) and 0 <= x <= 1000 and math.isfinite(x) for x in box)
          and box[0] < box[2] and box[1] < box[3], '请把选框放在页面内，宽度与高度必须大于零')
    return box


def validate_toc(toc, total):
    check(isinstance(toc, list) and 0 < len(toc) <= 12000, '目录应包含 1 至 12000 条书签')
    result, level = [], 0
    for i, entry in enumerate(toc, 1):
        check(isinstance(entry, list) and len(entry) == 3, f'第 {i} 条书签格式错误')
        depth, title, page = entry
        check(type(depth) is int and 1 <= depth <= min(6, level + 1), f'第 {i} 条书签层级错误，首条应为一级，后续不能跳级')
        title = string(title, 500).strip()
        check(title and '\n' not in title and '\r' not in title, f'第 {i} 条书签应有单行标题')
        result.append([depth, title, number(page, total)])
        level = depth
    return result


def _table(rows, original):
    # 客户端可校正单元格文字，不允许以伪造的合并关系破坏表格网格。
    check(isinstance(rows, list) and original and len(rows) == len(original), '表格行数与识别结果不一致')
    result = []
    for row, orig in zip(rows, original):
        check(isinstance(row, list) and len(row) == len(orig), '表格列数与识别结果不一致')
        cells = []
        for cell, old in zip(row, orig):
            check(isinstance(cell, dict), '表格单元格格式错误')
            cells.append({**old, 'text': string(cell.get('text'), 5000)})
        result.append(cells)
    return result


def _formula(data, old, *, preview=False):
    # 自动识别结果仅来自本地快照。确认稿重新解析并渲染，不接受客户端给出的 XML、图片或分数。
    if data is None:
        return old
    check(isinstance(data, dict), '无效的公式数据')
    mode = data.get('mode', 'auto')
    check(mode in ('image', 'mathml', 'auto'), '无效的公式模式')
    if mode == 'auto':
        if preview and not old and data.get('latex'):
            # Retain only the suggested transcription. Export runs the recognizer
            # again on the saved rectangle and never trusts a browser's verdict.
            return dict(latex=string(data['latex'], 2000), mode='auto', status='review',
                        score=None, reason='自动识别候选，导出时重新回验')
        return old
    latex = string(data.get('latex', ''), 2000)
    if mode == 'mathml':
        check(latex.strip(), '请填写需要确认的 LaTeX')
        from ebkit.conversion.math_render import MathRenderError, _validate_latex
        try:
            _validate_latex(latex)
        except MathRenderError as exc:
            raise HTTPException(400, str(exc)) from None
    return dict(latex=latex, mode=mode, status='confirmed' if mode == 'mathml' else 'image',
                score=None, reason='按校订选择导出')


def _inline_candidates(blocks, original):
    by_token = {f['token']: f.get('formula') for b in original['blocks'] for f in b.get('inline_formulas', [])}
    for block in blocks:
        if block['kind'] in VISUAL:
            continue
        submitted = block.pop('inline_formulas', [])
        check(isinstance(submitted, list) and all(isinstance(f, dict) and isinstance(f.get('token'), str)
                                                for f in submitted), '行内公式格式不正确')
        edits = {item['token']: item.get('formula') for item in submitted}
        items = []
        for token, spec in original.get('inline', {}).items():
            if spec['tag'] == 'math' and token in block['text']:
                item = dict(token=token, box=spec['box'])
                value = _formula(edits.get(token), by_token.get(token))
                if value:
                    item['formula'] = value
                items.append(item)
        if items:
            block['inline_formulas'] = items


def _protect_corrections(blocks, original):
    """Older drafts have no provenance. Treat changed text as a human correction."""
    old_text = {b['id']: b['text'] for b in original['blocks']}
    for block in blocks:
        if block['text'] and block['text'] != old_text.get(block['id']):
            block.setdefault('text_edited', True)


def validate_blocks(blocks, original):
    check(isinstance(blocks, list) and len(blocks) <= 2000, '单页最多可保存 2000 个内容块')
    by_id = {b['id']: b for b in original['blocks']}
    result, seen = [], set()
    for item in blocks:
        check(isinstance(item, dict), '无效内容块')
        ident = string(item.get('id'), 96)
        check(re.fullmatch('[A-Za-z0-9_-]+', ident) and ident not in seen, '内容块标识无效或重复')
        seen.add(ident)
        kind = item.get('kind')
        check(kind in TYPES, '不支持的内容类型')
        box = validate_box(item.get('box'))
        old = by_id.get(ident, {})
        block = dict(id=ident, kind=kind, text=string(item.get('text', '')), box=box,
                     level=number(item.get('level', 1), 6), excluded=item.get('excluded', False),
                     break_before=item.get('break_before', False),
                     source=old.get('source', 'manual'), confidence=old.get('confidence'))
        check(type(block['excluded']) is bool and type(block['break_before']) is bool, '排除或分段选项无效')
        if 'text_edited' in item:
            check(type(item['text_edited']) is bool, '手动校文标志格式有误')
            block['text_edited'] = item['text_edited']
        if 'margin' in old:
            block['margin'] = old['margin']
        if kind == 'table' and item.get('rows'):
            block['rows'] = _table(item['rows'], old.get('rows'))
        if kind == 'formula':
            formula = _formula(item.get('formula'), old.get('formula') if old.get('box') == box else None,
                               preview=True)
            if formula:
                block['formula'] = formula
        if kind not in VISUAL and 'inline_formulas' in item:
            block['inline_formulas'] = item['inline_formulas']
        if kind not in VISUAL and not block['excluded']:
            check(block['text'].strip(), '文字块不能为空，请补充内容或排除空块')
        result.append(block)
    _inline_candidates(result, original)
    text = '\n'.join(b['text'] for b in result if b['kind'] not in VISUAL and not b['excluded'])
    for token in original.get('inline', {}):
        check(text.count(token) <= 1, '同一个行内标记不能重复使用')
    return result


class ProofStore:
    def __init__(self, folder: Path, job: dict):
        self.folder = folder
        self.output = folder / 'output'
        self.path = folder / 'proof' / 'draft.json'
        self.exports = folder / 'proof' / 'exports'
        self.name = job['name']
        self.total = job['report']['pages']
        self.formula_review = job['report'].get('formula_summary', {}).get('review_pages', [])

    def original(self, n):
        return self.output / 'semantic' / f'{number(n, self.total)}.json'

    def load(self):
        if self.path.is_file():
            return json.loads(self.path.read_bytes())
        report = json.loads((self.output / 'report.json').read_bytes())
        toc = [[min(6, level), label, page] for level, label, page in report['outline']]
        return {'title': report['title'], 'author': report.get('author') or '', 'revision': 0,
                'toc': toc, 'changes': {}, 'reviewed_pages': []}

    def public(self, draft):
        revisions = [int(p.name) for p in self.exports.glob('*') if p.name.isdecimal() and (p/'report.json').is_file()]
        return {k: v for k, v in draft.items() if k != 'changes'} | {
            'name': self.name, 'total': self.total, 'edited_pages': sorted(map(int, draft['changes'])),
            'formula_review': self.formula_review,
            'formula_exports': [rev for rev in revisions if (self.exports / str(rev) / 'formulas.zip').is_file()],
            'exports': [{'revision': rev} for rev in sorted(revisions, reverse=True)]}

    def current(self, data):
        draft = self.load()
        check(isinstance(data, dict) and type(data.get('revision')) is int, '缺少校订版本号')
        if draft['revision'] != data['revision']:
            raise HTTPException(409, '校订稿已更新，请先保留当前修改并刷新，旧版本未覆盖新稿')
        return draft

    def page(self, n):
        original = json.loads(self.original(n).read_bytes())
        draft = self.load()
        blocks = draft['changes'].get(str(n), original['blocks'])
        margin_info = {b['id']: b['margin'] for b in original['blocks'] if 'margin' in b}
        _protect_corrections(blocks, original)
        for b in blocks:
            if b['id'] in margin_info:
                b['margin'] = margin_info[b['id']]
        _inline_candidates(blocks, original)
        return dict(page=n, revision=draft['revision'], reviewed=n in draft['reviewed_pages'],
                    blocks=blocks, warnings=original.get('warnings', []))

    def save(self, data, reset=False):
        draft = self.current(data)
        n = number(data.get('page'), self.total)
        path = self.original(n)
        check(path.is_file(), '请先打开该页，载入原始结果')
        original = json.loads(path.read_bytes())
        if reset:
            blocks = original['blocks']
        else:
            blocks = validate_blocks(data.get('blocks'), original)
            _protect_corrections(blocks, original)
            draft['toc'] = validate_toc(data.get('toc'), self.total)
            draft['title'] = string(data.get('title'), 500).strip()
            draft['author'] = string(data.get('author', ''), 500).strip()
            check(draft['title'], '请填写书名')
        if blocks == original['blocks']:
            draft['changes'].pop(str(n), None)
        else:
            draft['changes'][str(n)] = blocks
        reviewed = set(draft['reviewed_pages']) - {n}
        if not reset and data.get('reviewed') is True:
            reviewed.add(n)
        draft['reviewed_pages'] = sorted(reviewed)
        draft['revision'] += 1
        atomic_write_text(self.path, json.dumps(draft, ensure_ascii=False, allow_nan=False))
        return self.public(draft) | {'blocks': blocks, 'page': n, 'reviewed': n in reviewed}
