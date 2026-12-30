"""全书批量校订：受限查找替换、中文空格整理、标题层级与页眉页脚处理。

预览只读取当前草稿与页面快照，不写盘；应用时服务端重新计算，校验草稿版本、
预览令牌与所选命中项，整批通过一次 ``commit`` 写入同一版本。修改页会退出
“已校订”状态，并可在历史入口中按整批恢复。
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import multiprocessing as mp
import re
import time
from collections import Counter

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from ebkit.conversion.proof import VISUAL
from .proof_store import _protect_corrections, string, validate_blocks

MAX_ITEMS = 500
MAX_SCAN_CHARS = 2_000_000
MAX_REGEX_BLOCK = 20_000
MAX_BLOCK_TEXT = 100_000
MAX_PATTERN = 200
MAX_FIND = 500
MAX_REPLACE = 1000
REGEX_TIMEOUT = 10
CONTEXT = 30
CLIP = 80
TOKEN = re.compile(r'⟦[^⟧\n]*⟧')
MARGIN_ROLES = ('header', 'footer', 'page_number')
MARGIN_LABELS = {'header': '页眉', 'footer': '页脚', 'page_number': '页码'}
# 汉字（含兼容区）与常见中文标点之间多余的空格；不触碰中英文或数字之间的空格。
CJK_CLASS = ('\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3005\u3007'
             '，。；：！？、（）《》〈〉「」『』【】“”‘’…—～·')
CJK_SPACE = re.compile(f'(?<=[{CJK_CLASS}])[ \t\u3000\u00a0]+(?=[{CJK_CLASS}])')
CONFLICT = '校订稿已更新，已保留最新稿；请重新生成预览后再应用。'
STALE = '预览已过期，草稿或选中内容已变化，请重新生成预览后再应用。'


def _fail(detail):
    raise HTTPException(400, detail)


def _bool(data, key, label):
    value = data.get(key, False)
    if type(value) is not bool:
        _fail(f'{label}选项格式有误')
    return value


def _text_field(data, key, label, maximum, default=None):
    value = data.get(key, default)
    if not isinstance(value, str):
        _fail(f'{label}格式有误')
    try:
        return string(value, maximum)
    except HTTPException:
        raise HTTPException(400, f'{label}过长或包含无效字符') from None


def normalize_spec(data):
    """校验并规范化批量操作；返回可序列化并纳入预览令牌的规格。"""
    if not isinstance(data, dict):
        _fail('批量请求格式有误')
    kind = data.get('type')
    if kind not in ('replace', 'cjk_spaces', 'heading_level', 'margin'):
        _fail('不支持的批量操作类型')
    start, end = data.get('from'), data.get('to')
    if type(start) is not int or type(end) is not int:
        _fail('请填写有效的起始和结束页码')
    if start < 1 or end < 1:
        _fail('页码范围从 1 开始')
    if start > end:
        _fail('起始页码不能大于结束页码')
    spec = {'type': kind, 'from': start, 'to': end}
    if kind == 'replace':
        find = _text_field(data, 'find', '查找内容', MAX_FIND, '')
        if not find:
            _fail('请输入要查找的内容')
        spec |= {
            'find': find,
            'replace': _text_field(data, 'replace', '替换内容', MAX_REPLACE, ''),
            'regex': _bool(data, 'regex', '正则'),
            'ignore_case': _bool(data, 'ignore_case', '忽略大小写'),
            'include_excluded': _bool(data, 'include_excluded', '已排除内容'),
            'include_edited': _bool(data, 'include_edited', '人工校订内容'),
        }
    elif kind == 'cjk_spaces':
        spec |= {'include_excluded': _bool(data, 'include_excluded', '已排除内容'),
                 'include_edited': _bool(data, 'include_edited', '人工校订内容')}
    elif kind == 'heading_level':
        action = data.get('action')
        if action not in ('up', 'down', 'set'):
            _fail('请选择标题层级调整方式')
        spec |= {'action': action,
                 'include_excluded': _bool(data, 'include_excluded', '已排除内容')}
        if action == 'set':
            level = data.get('level')
            if type(level) is not int or not 1 <= level <= 6:
                _fail('目标标题级别必须为 1 至 6 的整数')
            spec['level'] = level
    else:
        action = data.get('action')
        if action not in ('keep', 'exclude'):
            _fail('请选择保留或排除页眉、页脚与页码')
        roles = data.get('roles', list(MARGIN_ROLES))
        if (not isinstance(roles, list) or not roles
                or any(role not in MARGIN_ROLES for role in roles)
                or len(set(roles)) != len(roles)):
            _fail('请选择有效的页眉、页脚或页码类型')
        spec |= {'action': action, 'roles': [role for role in MARGIN_ROLES if role in roles]}
    return spec


# ---- 受限正则 ---------------------------------------------------------------


def _matcher(spec):
    """编译查找表达式。正则匹配放在带硬超时的独立进程内运行。"""
    flags = re.IGNORECASE if spec['ignore_case'] else 0
    source = spec['find']
    if spec['regex']:
        if len(source) > MAX_PATTERN:
            _fail(f'正则表达式最多 {MAX_PATTERN} 个字符')
    else:
        source = re.escape(source)
    try:
        return re.compile(source, flags)
    except re.error:
        raise HTTPException(400, '正则表达式格式错误，请检查括号、方括号和转义符') from None


def _prepare(body):
    spec = normalize_spec(body)
    if spec['type'] == 'replace':
        _matcher(spec)
    return spec


def _regex_worker(tx, spec, pages):
    try:
        tx.send(('done', _scan(spec, pages)))
    except HTTPException as exc:
        tx.send(('http', exc.status_code, str(exc.detail)))
    except Exception as exc:  # 子进程不把可能的书页内容带回父进程日志。
        tx.send(('failed', type(exc).__name__))
    finally:
        tx.close()


def _regex_scan(spec, pages):
    """在独立子进程中运行正则匹配，超时强制回收，避免回溯拖住服务。"""
    ctx = mp.get_context('spawn')
    rx, tx = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_regex_worker, args=(tx, spec, [(n, blocks) for n, blocks in pages]),
                       daemon=True)
    try:
        proc.start()
        tx.close()
        deadline = time.monotonic() + REGEX_TIMEOUT
        while not rx.poll(0.1):
            if time.monotonic() > deadline:
                raise HTTPException(400, '正则匹配超时，请简化表达式或缩小页码范围后重试')
        try:
            message = rx.recv()
        except EOFError:
            raise HTTPException(400, '正则匹配失败，请简化表达式后重试') from None
        if message[0] == 'done':
            return message[1]
        if message[0] == 'http':
            raise HTTPException(message[1], message[2])
        raise HTTPException(400, '正则匹配失败，请检查表达式后重试')
    finally:
        tx.close()
        rx.close()
        if proc.pid:
            if proc.is_alive():
                proc.kill()
            proc.join()
            proc.close()


def _compute(spec, pages):
    if spec['type'] == 'replace' and spec['regex']:
        return _regex_scan(spec, pages)
    return _scan(spec, pages)


# ---- 预览计算 ---------------------------------------------------------------


def _margin_role(block):
    margin = block.get('margin')
    role = margin.get('role') if isinstance(margin, dict) else None
    role = role or block.get('source')
    return role if role in MARGIN_ROLES else None


def _segments(text):
    """行内公式、上下标标记不参与匹配，作为普通文字段的分隔符。"""
    result, pos = [], 0
    for match in TOKEN.finditer(text):
        if match.start() > pos:
            result.append((pos, match.start()))
        pos = match.end()
    if pos < len(text):
        result.append((pos, len(text)))
    return result


def _clip(value, limit=CLIP):
    if len(value) <= limit:
        return value
    half = limit // 2
    return value[:half] + '…' + value[-half:]


def _snippet(text, start, end, replacement):
    left = text[max(0, start - CONTEXT):start]
    right = text[end:end + CONTEXT]
    lead = '…' if start > CONTEXT else ''
    tail = '…' if end + CONTEXT < len(text) else ''
    before = lead + left + _clip(text[start:end]) + right + tail
    after = lead + left + _clip(replacement) + right + tail
    return before, after


def _key(*parts):
    return hashlib.sha256('\x1f'.join(map(str, parts)).encode('utf-8')).hexdigest()[:20]


def _token(revision, spec, items):
    payload = {'revision': revision, 'spec': spec, 'items': [
        [item['key'], item['page'], item['block_id'], item['type'], item['count'],
         item['before'], item['after']] for item in items]}
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()


def _skip_counts(skipped):
    return {key: skipped.get(key, 0) for key in ('excluded', 'edited', 'visual', 'margin')}


def _scan(spec, pages):
    """按页码范围计算命中项与内部编辑。pages 为 (页码, 当前块) 对。"""
    matcher = _matcher(spec) if spec['type'] == 'replace' else None
    items, edits = [], {}
    skipped, hits = Counter(), Counter()
    scanned = 0

    def add(item, edit):
        if len(items) >= MAX_ITEMS:
            _fail(f'命中项超过 {MAX_ITEMS} 项，请缩小页码范围分段处理，或使用更精确的查找内容')
        items.append(item)
        edits[item['key']] = edit
        hits[item['page']] += 1

    if spec['type'] == 'margin':
        target = spec['action'] == 'exclude'
        for page, blocks in pages:
            for index, block in enumerate(blocks):
                role = _margin_role(block)
                if role not in spec['roles']:
                    continue
                old = bool(block.get('excluded'))
                if old == target:
                    continue
                label = MARGIN_LABELS[role]
                text = _clip(str(block.get('text', '')))
                key = _key(page, block['id'], 'margin', old, target)
                add({'key': key, 'page': page, 'block_id': block['id'],
                     'block_kind': block.get('kind'), 'type': 'margin', 'count': 1,
                     'before': f'{label}（{"已排除" if old else "已保留"}）：{text}',
                     'after': f'{label}（{"已排除" if target else "已保留"}）：{text}'},
                    {'page': page, 'block_index': index, 'block_id': block['id'],
                     'kind': 'excluded', 'value': target})
        return items, edits, skipped, hits

    for page, blocks in pages:
        for index, block in enumerate(blocks):
            if _margin_role(block):
                skipped['margin'] += 1
                continue
            if block.get('kind') in VISUAL:
                skipped['visual'] += 1
                continue
            if block.get('excluded') and not spec['include_excluded']:
                skipped['excluded'] += 1
                continue
            # 文字类操作默认保护人工校订；标题层级只改结构，不阻止人工改过的标题。
            if (spec['type'] in ('replace', 'cjk_spaces') and block.get('text_edited')
                    and not spec['include_edited']):
                skipped['edited'] += 1
                continue
            text = str(block.get('text', ''))
            if spec['type'] == 'heading_level':
                if block.get('kind') != 'heading':
                    continue
                old = block.get('level', 1)
                if type(old) is not int or not 1 <= old <= 6:
                    old = 1
                if spec['action'] == 'up':
                    new = old - 1
                elif spec['action'] == 'down':
                    new = old + 1
                else:
                    new = spec['level']
                if new == old or not 1 <= new <= 6:
                    continue
                key = _key(page, block['id'], 'heading', old, new)
                body = _clip(text)
                add({'key': key, 'page': page, 'block_id': block['id'],
                     'block_kind': block.get('kind'), 'type': 'heading_level', 'count': 1,
                     'before': f'标题 {old} 级：{body}', 'after': f'标题 {new} 级：{body}'},
                    {'page': page, 'block_index': index, 'block_id': block['id'],
                     'kind': 'level', 'value': new})
                continue
            if not text:
                continue
            scanned += len(text)
            if scanned > MAX_SCAN_CHARS:
                _fail(f'所选范围内容超过 {MAX_SCAN_CHARS} 字符，请缩小页码范围后重试')
            if spec['type'] == 'replace':
                if spec['regex'] and len(text) > MAX_REGEX_BLOCK:
                    _fail(f'第 {page} 页有超过 {MAX_REGEX_BLOCK} 字符的块，'
                          '无法使用正则，请缩小范围或改用普通查找')
                matches = []
                for start, end in _segments(text):
                    chunk = text[start:end]
                    for match in matcher.finditer(chunk):
                        left, right = start + match.start(), start + match.end()
                        if spec['regex']:
                            try:
                                replacement = match.expand(spec['replace'])
                            except (re.error, IndexError):
                                _fail('替换内容引用了不存在或格式错误的分组')
                        else:
                            replacement = spec['replace']
                        if replacement == text[left:right]:
                            continue
                        matches.append((left, right, replacement))
                delta = sum(len(rep) - (right - left) for left, right, rep in matches)
                if len(text) + delta > MAX_BLOCK_TEXT:
                    _fail(f'第 {page} 页存在替换后超过 {MAX_BLOCK_TEXT} 字符上限的块，'
                          '请缩小替换范围')
                for left, right, replacement in matches:
                    key = _key(page, block['id'], 'replace', left, right, replacement)
                    before, after = _snippet(text, left, right, replacement)
                    add({'key': key, 'page': page, 'block_id': block['id'],
                         'block_kind': block.get('kind'), 'type': 'replace', 'count': 1,
                         'before': before, 'after': after},
                        {'page': page, 'block_index': index, 'block_id': block['id'],
                         'kind': 'text', 'start': left, 'end': right,
                         'replacement': replacement})
            else:
                for start, end in _segments(text):
                    chunk = text[start:end]
                    for match in CJK_SPACE.finditer(chunk):
                        left, right = start + match.start(), start + match.end()
                        key = _key(page, block['id'], 'cjk_spaces', left, right)
                        before, after = _snippet(text, left, right, '')
                        add({'key': key, 'page': page, 'block_id': block['id'],
                             'block_kind': block.get('kind'), 'type': 'cjk_spaces', 'count': 1,
                             'before': before, 'after': after},
                            {'page': page, 'block_index': index, 'block_id': block['id'],
                             'kind': 'text', 'start': left, 'end': right, 'replacement': ''})
    return items, edits, skipped, hits


def _payload(spec, revision, items, skipped, hits, unavailable):
    return {
        'revision': revision, 'type': spec['type'], 'from': spec['from'], 'to': spec['to'],
        'token': _token(revision, spec, items),
        'items': items,
        'pages': [{'page': page, 'hits': hits[page]} for page in sorted(hits)],
        'total_hits': len(items),
        'skipped': _skip_counts(skipped),
        'unavailable': list(unavailable),
    }


def build_preview(spec, revision, pages, unavailable=()):
    items, _edits, skipped, hits = _compute(spec, [(page, blocks) for page, blocks, *_ in pages])
    return _payload(spec, revision, items, skipped, hits, unavailable)


# ---- 读写与提交 -------------------------------------------------------------


def _revision(data):
    revision = data.get('revision')
    if type(revision) is not int or revision < 0:
        _fail('缺少校订版本号')
    return revision


def _check_range(spec, total):
    if spec['to'] > total:
        _fail(f'页码范围不能超过总页数 {total}')


def _current(state, body):
    try:
        return state.current(body)
    except HTTPException as exc:
        if exc.status_code == 409:
            raise HTTPException(409, CONFLICT) from None
        raise


def _snapshot(state, spec, draft):
    """在锁内一次性读取草稿与原始页，避免逐页重复读取整份草稿。"""
    pages, unavailable = [], []
    for page in range(spec['from'], spec['to'] + 1):
        path = state.original(page)
        if not path.is_file():
            unavailable.append(page)
            continue
        try:
            original = json.loads(path.read_bytes())
            # Text replacement only touches blocks. Never retain a whole book's
            # character positions in the preview or pass them to the regex worker.
            if isinstance(original, dict):
                original.pop('lines', None)
            blocks = copy.deepcopy(draft['changes'].get(str(page), original['blocks']))
            _protect_corrections(blocks, original)
            margins = {b['id']: b['margin'] for b in original['blocks'] if 'margin' in b}
            for block in blocks:
                if block['id'] in margins:
                    block['margin'] = margins[block['id']]
        except (OSError, ValueError, KeyError, TypeError):
            raise HTTPException(422, f'第 {page} 页读取失败，请检查本地文件或先打开该页') from None
        pages.append((page, blocks, original))
    return pages, unavailable


def preview(ident, body, jobs, store):
    spec = _prepare(body)
    _revision(body)
    with jobs.lock:
        state = store(ident)
        draft = _current(state, body)
        _check_range(spec, state.total)
        pages, unavailable = _snapshot(state, spec, draft)
        revision = draft['revision']
    return build_preview(spec, revision, pages, unavailable)


def _selected(body):
    selected = body.get('selected')
    if not isinstance(selected, list) or not selected:
        _fail('请至少选择一个要应用的修改项')
    if len(selected) > MAX_ITEMS:
        _fail('选择的修改项过多，请分批应用')
    if any(not isinstance(key, str) or not re.fullmatch('[0-9a-f]{20}', key) for key in selected):
        _fail('选择的修改项格式有误')
    if len(set(selected)) != len(selected):
        _fail('选择的修改项不能重复')
    return selected


def apply(ident, body, jobs, store):
    spec = _prepare(body)
    _revision(body)
    token = body.get('token')
    if not isinstance(token, str) or not re.fullmatch('[0-9a-f]{64}', token):
        _fail('缺少预览标识，请先生成预览')
    selected = _selected(body)

    with jobs.lock:
        state = store(ident)
        draft = _current(state, body)
        _check_range(spec, state.total)
        pages, unavailable = _snapshot(state, spec, draft)
        revision = draft['revision']

    # 正则匹配与差异计算不持有全局锁；提交前会再次核对版本。
    items, edits, skipped, hits = _compute(spec, [(p, b) for p, b, _ in pages])
    built = _payload(spec, revision, items, skipped, hits, unavailable)
    if not hmac.compare_digest(built['token'], token):
        raise HTTPException(412, STALE)
    known = {item['key'] for item in items}
    if any(key not in known for key in selected):
        raise HTTPException(412, STALE)
    by_page = {}
    for key in selected:
        edit = edits[key]
        by_page.setdefault(edit['page'], []).append(edit)

    originals = {page: original for page, _blocks, original in pages}
    prepared = {}
    for page, blocks, original in pages:
        page_edits = by_page.get(page)
        if not page_edits:
            continue
        changed = copy.deepcopy(blocks)
        if spec['type'] in ('replace', 'cjk_spaces'):
            grouped = {}
            for edit in page_edits:
                grouped.setdefault(edit['block_index'], []).append(edit)
            for index, block_edits in grouped.items():
                if index >= len(changed) or changed[index]['id'] != block_edits[0]['block_id']:
                    raise HTTPException(412, STALE)
                text = changed[index]['text']
                for edit in sorted(block_edits, key=lambda item: item['start'], reverse=True):
                    text = text[:edit['start']] + edit['replacement'] + text[edit['end']:]
                changed[index]['text'] = text
                changed[index]['text_edited'] = True
        elif spec['type'] == 'heading_level':
            for edit in page_edits:
                index = edit['block_index']
                if index >= len(changed) or changed[index]['id'] != edit['block_id']:
                    raise HTTPException(412, STALE)
                changed[index]['level'] = edit['value']
        else:
            for edit in page_edits:
                index = edit['block_index']
                if index >= len(changed) or changed[index]['id'] != edit['block_id']:
                    raise HTTPException(412, STALE)
                changed[index]['excluded'] = edit['value']
        try:
            validated = validate_blocks(changed, original)
        except HTTPException as exc:
            raise HTTPException(400, f'第 {page} 页无法应用批量修改：{exc.detail}') from None
        _protect_corrections(validated, original)
        prepared[page] = validated
    if not prepared:
        raise HTTPException(412, STALE)

    changed_pages = sorted(prepared)
    with jobs.lock:
        fresh = store(ident)
        try:
            current = fresh.current(body)
        except HTTPException as exc:
            if exc.status_code == 409:
                raise HTTPException(409, CONFLICT) from None
            raise
        if current['revision'] != revision:
            raise HTTPException(409, CONFLICT)
        for page in changed_pages:
            blocks = prepared[page]
            if blocks == originals[page]['blocks']:
                current['changes'].pop(str(page), None)
            else:
                current['changes'][str(page)] = blocks
        current['reviewed_pages'] = sorted(
            n for n in current['reviewed_pages'] if n not in prepared)
        # 批量改动的页可能改变行文本或块结构，相关行级复核标记作废，待重新核对。
        reviews = current.get('line_reviews')
        reviews = reviews if isinstance(reviews, dict) else {}
        for page in changed_pages:
            reviews.pop(str(page), None)
        current['line_reviews'] = reviews
        public = fresh.commit(current, reason='批量校订')
    return public | {'batch': {
        'pages': changed_pages, 'items': len(selected), 'type': spec['type'],
        'from': spec['from'], 'to': spec['to'], 'reason': '批量校订',
    }}


def mount_batch(app, root, jobs, store, read_json):
    @app.post(root + '/batch/preview')
    async def batch_preview(ident: str, request: Request):
        return await run_in_threadpool(preview, ident, await read_json(request), jobs, store)

    @app.post(root + '/batch/apply')
    async def batch_apply(ident: str, request: Request):
        return await run_in_threadpool(apply, ident, await read_json(request), jobs, store)
