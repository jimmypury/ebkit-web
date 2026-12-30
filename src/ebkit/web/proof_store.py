"""校订稿的严格输入边界。客户端只能提交语义数据，资源和路径来自本机原始任务。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException

from ebkit.conversion.proof import TYPES, VISUAL
from ebkit.infra.jsonio import atomic_write_text

PDF_MODES = ('preserve', 'edited', 'all')
LINE_REVIEW_STATES = ('confirmed', 'corrected', 'ignored')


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


def check_pdf_mode(value):
    """PDF 导出模式：默认保留原文字层，另两种明确选择重建扫描页隐藏文字层。"""
    check(value in (None, *PDF_MODES), '不支持的 PDF 导出模式')
    return value or 'preserve'


def validate_box(box):
    check(isinstance(box, list) and len(box) == 4 and
          all(type(x) in (int, float) and 0 <= x <= 1000 and math.isfinite(x) for x in box)
          and box[0] < box[2] and box[1] < box[3], '请把选框放在页面内，宽度与高度必须大于零')
    return box


def validate_line_reviews(value, lines):
    """校验单页行级复核标记：只接受本页不可变快照中的行 ID 与三种状态。"""
    check(isinstance(value, dict), '行级复核标记格式有误')
    ids = set()
    if isinstance(lines, list):
        for line in lines:
            if isinstance(line, dict) and isinstance(line.get('id'), str):
                ids.add(line['id'])
    result = {}
    for ident, status in value.items():
        check(isinstance(ident, str) and ident in ids, '行级复核标记必须来自本页识别快照')
        check(status in LINE_REVIEW_STATES, '不支持的行级复核状态')
        result[ident] = status
    return {ident: result[ident] for ident in sorted(result)}


def normalize_line_reviews(value, total=None):
    """校验稿级 line_reviews（页码 -> 行 ID -> 状态），并去掉空页。"""
    check(isinstance(value, dict), '行级复核标记格式有误')
    result = {}
    for page, reviews in value.items():
        check(isinstance(page, str) and page.isdecimal(), '行级复核标记页码格式有误')
        check(total is None or 1 <= int(page) <= total, '行级复核标记页码超出范围')
        check(isinstance(reviews, dict), '行级复核标记格式有误')
        cleaned = {}
        for ident, status in reviews.items():
            check(isinstance(ident, str) and ident, '行级复核标记格式有误')
            check(status in LINE_REVIEW_STATES, '行级复核标记格式有误')
            cleaned[ident] = status
        if cleaned:
            result[page] = {ident: cleaned[ident] for ident in sorted(cleaned)}
    return {page: result[page] for page in sorted(result, key=int)}


def page_line_reviews(container, page):
    """从草稿或历史快照读取某一页的行级复核标记（缺省为空）。"""
    reviews = container.get('line_reviews') if isinstance(container, dict) else None
    value = reviews.get(str(page)) if isinstance(reviews, dict) else None
    return dict(value) if isinstance(value, dict) else {}


def _same_data(left, right):
    """严格比较两份已落盘的 JSON 数据，避免复用摘要时混淆类型或 -0.0。"""
    if left is right:
        return True
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _same_data(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _same_data(a, b) for a, b in zip(left, right))
    if isinstance(left, float):
        return left == right and repr(left) == repr(right)
    return left == right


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
        if kind == 'table' and 'grid' in item:
            from ebkit.conversion.table_grid import validate_table

            try:
                block.update(validate_table(item.get('rows'), item['grid']))
            except ValueError as error:
                raise HTTPException(400, str(error)) from None
        elif kind == 'table' and item.get('rows'):
            block['rows'] = _table(item['rows'], old.get('rows'))
        if block.get('rows') and item.get('continue_table') is True:
            block['continue_table'] = True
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
        self.history = folder / 'proof' / 'history'
        self.name = job['name']
        self.total = job['report']['pages']
        self.formula_review = job['report'].get('formula_summary', {}).get('review_pages', [])

    def original(self, n):
        return self.output / 'semantic' / f'{number(n, self.total)}.json'

    def load(self):
        if self.path.is_file():
            draft = json.loads(self.path.read_bytes())
            if isinstance(draft, dict) and not isinstance(draft.get('line_reviews'), dict):
                draft['line_reviews'] = {}
            return draft
        report = json.loads((self.output / 'report.json').read_bytes())
        toc = [[min(6, level), label, page] for level, label, page in report['outline']]
        return {'title': report['title'], 'author': report.get('author') or '', 'revision': 0,
                'toc': toc, 'changes': {}, 'reviewed_pages': [], 'line_reviews': {}}

    def export_dir(self, revision, pdf_mode='preserve'):
        mode = check_pdf_mode(pdf_mode)
        check(type(revision) is int and revision >= 0, '无效的校订版本号')
        return self.exports / (str(revision) if mode == 'preserve' else f'{revision}-{mode}')

    def has_formulas(self, revision, pdf_mode='preserve'):
        return (self.export_dir(revision, pdf_mode) / 'formulas.zip').is_file()

    def _export_index(self):
        # 旧默认模式目录为 "{revision}"，保持原有公开结构以兼容旧客户端；
        # 新增的 edited / all 模式目录为 "{revision}-edited" / "{revision}-all"。
        entries = []
        if self.exports.is_dir():
            for path in self.exports.iterdir():
                match = re.fullmatch(r'(\d+)(?:-(edited|all))?', path.name)
                if not match or not (path / 'report.json').is_file():
                    continue
                revision, mode = int(match.group(1)), match.group(2) or 'preserve'
                if mode == 'preserve':
                    payload = {'revision': revision}
                else:
                    payload = {'revision': revision, 'pdf_mode': mode,
                               'has_formulas': (path / 'formulas.zip').is_file()}
                entries.append((revision, PDF_MODES.index(mode), payload))
        entries.sort(key=lambda item: (-item[0], item[1]))
        return [item[2] for item in entries]

    def public(self, draft):
        revisions = [int(p.name) for p in self.exports.glob('*')
                     if p.name.isdecimal() and (p / 'report.json').is_file()]
        return {k: v for k, v in draft.items() if k not in ('changes', 'line_reviews')} | {
            'name': self.name, 'total': self.total, 'edited_pages': sorted(map(int, draft['changes'])),
            'formula_review': self.formula_review,
            'formula_exports': sorted(rev for rev in revisions
                                      if (self.exports / str(rev) / 'formulas.zip').is_file()),
            'exports': self._export_index()}

    def current(self, data):
        draft = self.load()
        check(isinstance(data, dict) and type(data.get('revision')) is int, '缺少校订版本号')
        if draft['revision'] != data['revision']:
            raise HTTPException(409, '校订稿已更新，请先保留当前修改并刷新，旧版本未覆盖新稿')
        return draft

    def history_has(self, revision):
        return self.history.is_dir() and (self.history / f'{revision}.json').is_file()

    def _history_path(self, revision):
        return self.history / f'{revision}.json'

    def _page_path(self, digest):
        return self.history / 'pages' / f'{digest}.json'

    def _store_page(self, blocks):
        """按内容寻址保存单页校订块；相同内容在多次自动保存间只存一份。"""
        text = json.dumps(blocks, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                          allow_nan=False)
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        path = self._page_path(digest)
        if not path.is_file():
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temp = path.parent / f'.{digest}.tmp-{uuid.uuid4().hex}'
            atomic_write_text(temp, text)
            try:
                os.link(temp, path)  # 原子创建；并发写入相同内容只保留一份。
            except FileExistsError:
                pass
            finally:
                temp.unlink(missing_ok=True)
        return digest

    def _load_page(self, digest):
        if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise HTTPException(409, '该历史版本数据不完整，无法恢复')
        try:
            text = self._page_path(digest).read_text(encoding='utf-8')
        except OSError:
            raise HTTPException(409, '该历史版本内容缺失，无法恢复') from None
        if hashlib.sha256(text.encode('utf-8')).hexdigest() != digest:
            raise HTTPException(409, '该历史版本内容损坏，无法恢复')
        try:
            blocks = json.loads(text)
        except ValueError:
            raise HTTPException(409, '该历史版本内容损坏，无法恢复') from None
        if not isinstance(blocks, list):
            raise HTTPException(409, '该历史版本内容损坏，无法恢复')
        return blocks

    def record_history(self, draft, *, reason='保存校订', created_at=None, reuse=None):
        revision = draft.get('revision')
        check(type(revision) is int and revision >= 0, '无效的校订版本号')
        if self.history_has(revision):
            raise HTTPException(409, '该历史版本已存在，拒绝覆盖')
        changes = {}
        source = draft.get('changes', {})
        check(isinstance(source, dict), '校订稿数据格式无效')
        reuse = reuse if isinstance(reuse, dict) else {}
        for key, blocks in source.items():
            check(isinstance(key, str) and key.isdecimal() and isinstance(blocks, list),
                  '校订稿数据格式无效')
            digest = reuse.get(key)
            if (isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest)
                    and self._page_path(digest).is_file()):
                changes[key] = digest
            else:
                changes[key] = self._store_page(blocks)
        reviews = normalize_line_reviews(draft.get('line_reviews', {}), self.total)
        record = {
            'format': 2,
            'revision': revision,
            'reason': string(reason, 80).strip() or '保存校订',
            'created_at': created_at or datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'title': draft.get('title', ''), 'author': draft.get('author', ''),
            'toc': draft.get('toc', []), 'changes': changes,
            'reviewed_pages': list(draft.get('reviewed_pages', [])),
            'line_reviews': reviews,
        }
        path = self._history_path(revision)
        self.history.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = self.history / f'.{revision}.tmp-{uuid.uuid4().hex}'
        atomic_write_text(temp, json.dumps(record, ensure_ascii=False, allow_nan=False))
        try:
            os.link(temp, path)  # 原子创建，已存在的不可变版本不会被覆盖。
        finally:
            temp.unlink(missing_ok=True)
        return path

    def history_versions(self, upto=None):
        # 只列出已发布的版本：写历史后、发布 draft 前中断留下的更高版本不展示。
        if upto is None:
            upto = self.load()['revision']
        versions = []
        if self.history.is_dir():
            paths = [(int(p.stem), p) for p in self.history.glob('*.json') if p.stem.isdecimal()]
            for revision, path in sorted(paths, reverse=True):
                if revision > upto:
                    continue
                try:
                    record = json.loads(path.read_bytes())
                except (OSError, ValueError):
                    continue
                if (not isinstance(record, dict) or record.get('revision') != revision
                        or not isinstance(record.get('changes'), dict)
                        or not all(str(key).isdecimal()
                                   and (isinstance(value, list) or
                                        (isinstance(value, str)
                                         and re.fullmatch(r'[0-9a-f]{64}', value)))
                                   for key, value in record['changes'].items())
                        or not isinstance(record.get('reviewed_pages'), list)
                        or not isinstance(record.get('toc'), list)
                        or not isinstance(record.get('title'), str)):
                    continue
                try:
                    normalize_line_reviews(record.get('line_reviews', {}))
                except HTTPException:
                    continue
                versions.append({
                    'revision': revision,
                    'reason': record.get('reason') if isinstance(record.get('reason'), str) else '保存校订',
                    'created_at': record.get('created_at') if isinstance(record.get('created_at'), str) else None,
                    'title': record['title'],
                    'author': record.get('author') if isinstance(record.get('author'), str) else '',
                    'edited_pages': sorted(int(k) for k in record['changes'] if str(k).isdecimal()),
                    'reviewed_pages': sorted(n for n in record['reviewed_pages'] if type(n) is int),
                    'toc_count': len(record['toc']),
                })
        return versions

    def history_record(self, revision):
        """读取一条历史记录（页面块仍为内容摘要），校验元数据与引用格式。"""
        if type(revision) is not int or revision < 0:
            raise HTTPException(404, '找不到该历史版本')
        try:
            record = json.loads(self._history_path(revision).read_bytes())
        except (OSError, ValueError):
            raise HTTPException(404, '找不到该历史版本') from None
        if (not isinstance(record, dict) or record.get('revision') != revision
                or not isinstance(record.get('title'), str)
                or not isinstance(record.get('author'), str)
                or not isinstance(record.get('toc'), list)
                or not isinstance(record.get('changes'), dict)
                or not isinstance(record.get('reviewed_pages'), list)):
            raise HTTPException(409, '该历史版本数据不完整，无法恢复')
        for key, value in record['changes'].items():
            if not (isinstance(key, str) and key.isdecimal()
                    and (isinstance(value, list)
                         or (isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value)))):
                raise HTTPException(409, '该历史版本数据不完整，无法恢复')
        try:
            record['line_reviews'] = normalize_line_reviews(record.get('line_reviews', {}))
        except HTTPException:
            raise HTTPException(409, '该历史版本数据不完整，无法恢复') from None
        return record

    def history_page(self, record, page):
        value = record['changes'].get(str(page))
        if value is None:
            return None
        if isinstance(value, list):  # 兼容内联保存的旧格式历史
            return value
        return self._load_page(value)

    def history_snapshot(self, revision):
        record = self.history_record(revision)
        return {**record, 'changes': {key: self.history_page(record, int(key))
                                      for key in record['changes']}}

    def commit(self, draft, *, reason='保存校订'):
        """保存、恢复本页与批量修改的统一提交入口：版本 +1、原子落盘并记录不可变历史。"""
        return self._publish(draft, self.load(), reason)

    def _publish(self, draft, disk, reason):
        """Publish against the version read under the workbench's write lock."""
        check(isinstance(draft, dict) and type(draft.get('revision')) is int and draft['revision'] >= 0,
              '缺少校订版本号')
        base = draft['revision']
        if disk['revision'] != base:
            raise HTTPException(409, '校订稿已更新，请先保留当前修改并刷新，旧版本未覆盖新稿')
        check(isinstance(draft.get('title'), str) and isinstance(draft.get('author'), str)
              and isinstance(draft.get('toc'), list) and isinstance(draft.get('changes'), dict)
              and isinstance(draft.get('reviewed_pages'), list), '校订稿数据格式无效')
        reviews = normalize_line_reviews(draft.get('line_reviews', {}), self.total)
        next_draft = {
            'title': draft['title'], 'author': draft['author'], 'revision': base + 1,
            'toc': draft['toc'], 'changes': draft['changes'],
            'reviewed_pages': draft['reviewed_pages'],
            'line_reviews': reviews,
        }
        # 上次提交若在写历史后、发布 draft 前中断，会留下未发布的 base+1 历史。
        # 它从未成为当前稿，移到隐藏备份后重新记录，避免阻塞后续所有保存。
        orphan = self._history_path(base + 1)
        if orphan.is_file():
            self.history.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.replace(orphan, self.history / f'.orphan-{base + 1}-{uuid.uuid4().hex}.json')
        created = []
        try:
            # 旧草稿首次变更前先成为历史基线；新草稿的 0 版同样可作为初始基线恢复。
            if not self.history_has(base):
                self.record_history(disk, reason='历史基线')
                created.append(base)
            # 未改页复用基线历史中的内容摘要：只需严格比较已落盘数据，不再重复序列化。
            reuse = {}
            disk_changes = disk.get('changes') if isinstance(disk, dict) else None
            disk_changes = disk_changes if isinstance(disk_changes, dict) else {}
            try:
                previous = self.history_record(base)
            except HTTPException:
                previous = None
            if previous is not None:
                for key, digest in previous['changes'].items():
                    if (isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest)
                            and key in next_draft['changes']
                            and _same_data(next_draft['changes'][key], disk_changes.get(key))):
                        reuse[key] = digest
            self.record_history(next_draft, reason=reason, reuse=reuse)
            created.append(base + 1)
            atomic_write_text(self.path, json.dumps(next_draft, ensure_ascii=False, allow_nan=False))
        except BaseException:
            # 只回滚本次失败提交新写的历史文件，不触碰已有历史。
            for revision in created:
                try:
                    self._history_path(revision).unlink()
                except OSError:
                    pass
            raise
        return self.public(next_draft)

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
        schema = original.get('schema', 1)
        lines = original.get('lines')
        lines = lines if isinstance(lines, list) else []
        geometry = original.get('geometry')
        geometry = geometry if isinstance(geometry, dict) else {}
        return dict(page=n, revision=draft['revision'], reviewed=n in draft['reviewed_pages'],
                    blocks=blocks, warnings=original.get('warnings', []),
                    schema=schema, lines=lines, geometry=geometry,
                    line_reviews=page_line_reviews(draft, n))

    def save(self, data, reset=False):
        # The entire call holds jobs.lock. Only this page is replaced, so the
        # unchanged page lists can share identity with the immutable baseline.
        disk = self.current(data)
        draft = dict(disk, changes=disk['changes'].copy(), line_reviews=disk['line_reviews'].copy())
        n = number(data.get('page'), self.total)
        path = self.original(n)
        check(path.is_file(), '请先打开该页，载入原始结果')
        original = json.loads(path.read_bytes())
        reviews = draft.setdefault('line_reviews', {})
        check(isinstance(reviews, dict), '校订稿数据格式无效')
        if reset:
            blocks = original['blocks']
            reason = '恢复本页'
            page_reviews = {}
        else:
            blocks = validate_blocks(data.get('blocks'), original)
            _protect_corrections(blocks, original)
            draft['toc'] = validate_toc(data.get('toc'), self.total)
            draft['title'] = string(data.get('title'), 500).strip()
            draft['author'] = string(data.get('author', ''), 500).strip()
            check(draft['title'], '请填写书名')
            if 'line_reviews' in data:
                page_reviews = validate_line_reviews(data['line_reviews'], original.get('lines', []))
            else:
                page_reviews = page_line_reviews(draft, n)
            reason = '自动保存' if data.get('reason') == '自动保存' else '手动保存'
        if blocks == original['blocks']:
            draft['changes'].pop(str(n), None)
        else:
            draft['changes'][str(n)] = blocks
        if page_reviews:
            reviews[str(n)] = page_reviews
        else:
            reviews.pop(str(n), None)
        reviewed = set(draft['reviewed_pages']) - {n}
        if not reset and data.get('reviewed') is True:
            reviewed.add(n)
        draft['reviewed_pages'] = sorted(reviewed)
        return self._publish(draft, disk, reason) | {
            'blocks': blocks, 'page': n, 'reviewed': n in reviewed,
            'line_reviews': dict(page_reviews)}
