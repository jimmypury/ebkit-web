"""校订历史：版本列表、与当前稿的差异，以及恢复单页或整稿。

历史记录由 ProofStore.commit 写入，本模块只读取历史并生成更高版本的恢复提交。
只依赖 proof_store 的校验辅助函数，避免与 proof_api 形成循环导入。
"""
from __future__ import annotations

import json

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .proof_store import (check, normalize_line_reviews, number, page_line_reviews, string,
                          validate_line_reviews, validate_toc)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _preview(block):
    return {'kind': block.get('kind'), 'text': block.get('text', ''),
            'excluded': bool(block.get('excluded'))}


def _changed_fields(target, current):
    return sorted(key for key in set(target) | set(current) if target.get(key) != current.get(key))


def _effective(state, snapshot, page):
    blocks = state.history_page(snapshot, page)
    return (blocks, True) if blocks is not None else (None, False)


def _page_diff(state, target, current, page, target_reviewed, current_reviewed):
    """比较历史目标页与当前页；added 表示恢复后新增，removed 表示恢复后移除。"""
    target_blocks, target_changed = _effective(state, target, page)
    current_blocks, current_changed = _effective(state, current, page)
    target_reviews = page_line_reviews(target, page)
    current_reviews = page_line_reviews(current, page)
    reviews_changed = target_reviews != current_reviews
    review_diff = {
        'current': current_reviews, 'target': target_reviews,
        'changed': sorted(key for key in set(target_reviews) | set(current_reviews)
                          if target_reviews.get(key) != current_reviews.get(key)),
    }
    original, unavailable = None, False

    def base():
        nonlocal original, unavailable
        if original is None:
            try:
                original = json.loads(state.original(page).read_bytes())['blocks']
            except (OSError, ValueError, KeyError, TypeError):
                original, unavailable = [], True
        return original

    if not target_changed and not current_changed:
        if target_reviewed == current_reviewed and not reviews_changed:
            return None
        return {'page': page, 'changed': True, 'content_changed': False, 'order_changed': False,
                'reviewed': {'current': current_reviewed, 'target': target_reviewed},
                'line_reviews': review_diff,
                'added': [], 'removed': [], 'modified': [], 'blocks': []}
    target_list = target_blocks if target_changed else base()
    current_list = current_blocks if current_changed else base()
    if unavailable:
        return {'page': page, 'changed': True, 'content_changed': True, 'order_changed': False,
                'reviewed': {'current': current_reviewed, 'target': target_reviewed},
                'line_reviews': review_diff,
                'added': [], 'removed': [], 'modified': [], 'blocks': [], 'unknown': True}
    content_changed = _canonical(target_list) != _canonical(current_list)
    if not content_changed and target_reviewed == current_reviewed and not reviews_changed:
        return None

    def index(blocks):
        return {block['id']: block for block in blocks
                if isinstance(block, dict) and isinstance(block.get('id'), str)}

    target_by, current_by = index(target_list), index(current_list)
    target_order = [block['id'] for block in target_list
                    if isinstance(block, dict) and isinstance(block.get('id'), str)]
    current_order = [block['id'] for block in current_list
                     if isinstance(block, dict) and isinstance(block.get('id'), str)]
    added = [ident for ident in target_order if ident not in current_by]
    removed = [ident for ident in current_order if ident not in target_by]
    modified = [ident for ident in target_order
                if ident in current_by and _canonical(target_by[ident]) != _canonical(current_by[ident])]
    order_changed = ([ident for ident in target_order if ident in current_by]
                     != [ident for ident in current_order if ident in target_by])
    blocks = []
    for ident in target_order:
        if ident not in current_by:
            blocks.append({'id': ident, 'status': 'added', 'current': None,
                           'target': _preview(target_by[ident]), 'fields': []})
        elif ident in current_by:
            fields = _changed_fields(target_by[ident], current_by[ident])
            if fields:
                blocks.append({'id': ident, 'status': 'modified',
                               'current': _preview(current_by[ident]),
                               'target': _preview(target_by[ident]), 'fields': fields})
    for ident in current_order:
        if ident not in target_by:
            blocks.append({'id': ident, 'status': 'removed', 'current': _preview(current_by[ident]),
                           'target': None, 'fields': []})
    return {'page': page, 'changed': True, 'content_changed': content_changed,
            'order_changed': order_changed,
            'reviewed': {'current': current_reviewed, 'target': target_reviewed},
            'line_reviews': review_diff,
            'added': added, 'removed': removed, 'modified': modified, 'blocks': blocks}


def _diff(state, target, current):
    total = state.total
    candidates = set()
    for snapshot in (target, current):
        for key in snapshot['changes']:
            if str(key).isdecimal() and 1 <= int(key) <= total:
                candidates.add(int(key))
        candidates.update(n for n in snapshot['reviewed_pages']
                          if type(n) is int and 1 <= n <= total)
        reviews = snapshot.get('line_reviews')
        if isinstance(reviews, dict):
            for key in reviews:
                if str(key).isdecimal() and 1 <= int(key) <= total:
                    candidates.add(int(key))
    target_reviewed = {n for n in target['reviewed_pages'] if type(n) is int}
    current_reviewed = {n for n in current['reviewed_pages'] if type(n) is int}
    pages = []
    for page in sorted(candidates):
        entry = _page_diff(state, target, current, page,
                           page in target_reviewed, page in current_reviewed)
        if entry:
            pages.append(entry)
    title_changed = target['title'] != current['title']
    author_changed = target['author'] != current['author']
    toc_changed = target['toc'] != current['toc']
    reviewed_changed = target_reviewed != current_reviewed
    changed = title_changed or author_changed or toc_changed or reviewed_changed or bool(pages)
    return {
        'revision': current['revision'], 'target': target['revision'],
        'identical': not changed, 'draft_changed': changed,
        'title': {'current': current['title'], 'target': target['title'], 'changed': title_changed},
        'author': {'current': current['author'], 'target': target['author'], 'changed': author_changed},
        'toc': {'current_count': len(current['toc']), 'target_count': len(target['toc']),
                'changed': toc_changed},
        'reviewed': {'current': sorted(current_reviewed), 'target': sorted(target_reviewed),
                     'added': sorted(target_reviewed - current_reviewed),
                     'removed': sorted(current_reviewed - target_reviewed)},
        'pages': pages, 'changed_pages': [page['page'] for page in pages],
    }


def _restore(ident, body, jobs, store):
    check(isinstance(body, dict), '无效的恢复请求')
    with jobs.lock:
        state = store(ident)
        draft = state.current(body)
        target = body.get('target')
        check(type(target) is int and target >= 0, '请选择要恢复的历史版本')
        check(target < draft['revision'], '请选择早于当前版本的历史版本')
        snapshot = state.history_record(target)
        # 历史记录来自本机已保存的稿；恢复前仍按当前任务校验书目、目录与页码。
        toc = validate_toc(snapshot['toc'], state.total)
        title = string(snapshot['title'], 500).strip()
        check(title, '该历史版本缺少书名，无法恢复')
        author = string(snapshot['author'], 500).strip()
        reviewed_pages = [n for n in snapshot['reviewed_pages']
                          if type(n) is int and 1 <= n <= state.total]
        check(len(reviewed_pages) == len(snapshot['reviewed_pages']),
              '该历史版本包含无效页码，无法恢复')
        for key in snapshot['changes']:
            check(isinstance(key, str) and key.isdecimal() and 1 <= int(key) <= state.total,
                  '该历史版本包含无效页面，无法恢复')
        try:
            raw_reviews = normalize_line_reviews(snapshot.get('line_reviews', {}))
        except HTTPException:
            raise HTTPException(409, '该历史版本数据不完整，无法恢复') from None
        restored_reviews = {}
        single = number(body['page'], state.total) if body.get('page') is not None else None
        for key, reviews in raw_reviews.items():
            if single is not None and key != str(single):
                continue
            check(1 <= int(key) <= state.total, '该历史版本包含无效页面，无法恢复')
            try:
                original = json.loads(state.original(int(key)).read_bytes())
            except (OSError, ValueError):
                raise HTTPException(409, '该历史版本包含无效的行级复核标记，无法恢复') from None
            if not isinstance(original, dict):
                raise HTTPException(409, '该历史版本包含无效的行级复核标记，无法恢复')
            try:
                checked = validate_line_reviews(reviews, original.get('lines', []))
            except HTTPException:
                raise HTTPException(409, '该历史版本包含无效的行级复核标记，无法恢复') from None
            if checked:
                restored_reviews[key] = checked
        if single is not None:
            page = single
            current_blocks = draft['changes'].get(str(page))
            restored_blocks = state.history_page(snapshot, page)
            target_reviewed = page in reviewed_pages
            current_reviewed = page in draft['reviewed_pages']
            target_reviews = restored_reviews.get(str(page), {})
            current_reviews = page_line_reviews(draft, page)
            check(current_blocks != restored_blocks or current_reviewed != target_reviewed
                  or current_reviews != target_reviews,
                  '该页在此历史版本中与当前一致，无需恢复')
            if restored_blocks is None:
                draft['changes'].pop(str(page), None)
            else:
                draft['changes'][str(page)] = restored_blocks
            reviewed = set(draft['reviewed_pages'])
            if target_reviewed:
                reviewed.add(page)
            else:
                reviewed.discard(page)
            draft['reviewed_pages'] = sorted(reviewed)
            book_reviews = draft.setdefault('line_reviews', {})
            check(isinstance(book_reviews, dict), '校订稿数据格式无效')
            if target_reviews:
                book_reviews[str(page)] = target_reviews
            else:
                book_reviews.pop(str(page), None)
            result = state.commit(draft, reason=f'恢复第 {page} 页至版本 {target}')
            page_data = state.page(page) if state.original(page).is_file() else None
            blocks = page_data['blocks'] if page_data else []
            page_reviews = page_data['line_reviews'] if page_data else dict(target_reviews)
            return result | {'blocks': blocks, 'page': page, 'reviewed': page in reviewed,
                             'line_reviews': page_reviews,
                             'restored': {'scope': 'page', 'target': target, 'page': page}}
        draft['title'] = title
        draft['author'] = author
        draft['toc'] = toc
        draft['changes'] = {key: state.history_page(snapshot, int(key))
                            for key in snapshot['changes']}
        draft['reviewed_pages'] = sorted(set(reviewed_pages))
        draft['line_reviews'] = restored_reviews
        result = state.commit(draft, reason=f'恢复整稿至版本 {target}')
        return result | {'restored': {'scope': 'draft', 'target': target}}


def mount_history(app, root, jobs, store, read_json):
    @app.get(root + '/history')
    def versions(ident: str):
        with jobs.lock:
            state = store(ident)
            draft = state.load()
            return {'current': draft['revision'],
                    'versions': state.history_versions(draft['revision'])}

    @app.get(root + '/history/{revision}/diff')
    def diff(ident: str, revision: int):
        with jobs.lock:
            state = store(ident)
            current = state.load()
            if revision < 0 or revision > current['revision']:
                raise HTTPException(404, '找不到该历史版本')
            target = state.history_record(revision)
        return _diff(state, target, current)

    @app.post(root + '/history/restore')
    async def restore(ident: str, request: Request):
        return await run_in_threadpool(_restore, ident, await read_json(request), jobs, store)
