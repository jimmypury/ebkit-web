"""架构阶段持久层：schema 2 不可变页面快照、行级复核标记、历史与批量失效。"""
from __future__ import annotations

import json

import pytest

pytest.importorskip('fastapi')
from fastapi import HTTPException
from fastapi.testclient import TestClient

from ebkit.web.job_state import save_job
from ebkit.web.proof_store import ProofStore
from ebkit.web.server import create_app

IDENT = 'c' * 32


def block(ident, kind, text, *, level=1, excluded=False, **extra):
    return {'id': ident, 'kind': kind, 'text': text, 'box': [40, 40, 500, 100],
            'level': level, 'excluded': excluded, 'break_before': True,
            'source': extra.pop('source', 'ocr'), 'confidence': extra.pop('confidence', 0.9)} | extra


def line(ident, block_id, text, **extra):
    return {'id': ident, 'block_id': block_id, 'text': text, 'original_text': text,
            'confidence': 0.92, 'box': [40, 40, 500, 80], 'engine': 'rapidocr',
            'flags': [], **extra}


def default_pages():
    first = {
        'schema': 2, 'page': 1,
        'blocks': [
            block('p1-b1', 'heading', '第一章 河道'),
            block('p1-b2', 'paragraph', '错字 出现在 这里。'),
        ],
        'lines': [
            line('p1-l1', 'p1-b1', '第一章 河道', flags=['heading']),
            line('p1-l2', 'p1-b2', '错字 出现在 这里。', candidate='错字出现在这里。'),
            line('p1-l3', None, '页边注'),
        ],
        # line 2 intentionally points at a block that does not exist in the blocks list:
        # lines are immutable recognition evidence, not derived from editable blocks.
        'geometry': {'width': 1000, 'height': 1400},
        'inline': {}, 'warnings': [],
    }
    second = {
        'schema': 2, 'page': 2,
        'blocks': [block('p2-b1', 'paragraph', '第二页 错字')],
        'lines': [line('p2-l1', 'p2-b1', '第二页 错字')],
        'geometry': {'width': 1000, 'height': 1400},
        'inline': {}, 'warnings': [],
    }
    third = {
        'schema': 1, 'page': 3,
        'blocks': [block('p3-b1', 'paragraph', '第三页 旧快照')],
        'inline': {}, 'warnings': [],
    }
    return [first, second, third]


def make_library(tmp_path, pages=None, *, name='home'):
    pages = default_pages() if pages is None else pages
    home = tmp_path / name
    folder = home / 'jobs' / IDENT
    output = folder / 'output'
    (output / 'semantic').mkdir(parents=True)
    (folder / 'proof').mkdir()
    outline = [[1, '第一章 河道', 1], [1, '第二页', 2]]
    report = {
        'pages': len(pages), 'ocr_pages': len(pages), 'bookmarks': len(outline), 'warnings': [],
        'vision_calls': 0, 'decision_calls': 0, 'outline_source': 'pdf',
        'text_pages': len(pages), 'title': '测试书', 'author': '', 'outline': outline,
        'formula_summary': {'review_pages': []},
    }
    for number, page in enumerate(pages, 1):
        (output / 'semantic' / f'{number}.json').write_text(
            json.dumps(page, ensure_ascii=False), encoding='utf-8')
    (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False), encoding='utf-8')
    summary = {'pages': len(pages), 'ocr_pages': len(pages), 'bookmarks': len(outline), 'warnings': [],
               'vision_calls': 0, 'decision_calls': 0, 'outline_source': 'pdf',
               'text_pages': len(pages)}
    save_job(folder, {'id': IDENT, 'name': '测试书.pdf', 'status': 'done', 'stage': '转换完成',
                      'created_at': '2026-01-01T00:00:00+00:00', 'progress': 100,
                      'report': summary, 'error': None})
    # 初始稿保持旧格式：没有 line_reviews 字段，验证旧数据兼容。
    draft = {'title': '测试书', 'author': '', 'revision': 0,
             'toc': outline, 'changes': {}, 'reviewed_pages': []}
    (folder / 'proof' / 'draft.json').write_text(
        json.dumps(draft, ensure_ascii=False), encoding='utf-8')
    return folder, report


@pytest.fixture
def desk(tmp_path):
    clients = []

    def build(pages=None, **kwargs):
        folder, report = make_library(tmp_path, pages, **kwargs)
        client = TestClient(create_app(folder.parents[1], tmp_path / 'empty.env'),
                            base_url='http://localhost', headers={'X-Ebkit': '1'})
        client.__enter__()
        clients.append(client)
        state = ProofStore(folder, {'name': '测试书.pdf', 'report': report})
        return client, f'/api/jobs/{IDENT}/proof', folder, state

    yield build
    for client in clients:
        client.__exit__(None, None, None)


def page_body(client, base, page, **extra):
    """像旧客户端一样从总览与当前页拼出 PUT 请求体。"""
    return {**client.get(base).json(), **client.get(f'{base}/pages/{page}').json(), **extra}


def draft_reviews(folder):
    return json.loads((folder / 'proof' / 'draft.json').read_text('utf-8'))['line_reviews']


def test_page_exposes_schema_lines_geometry_and_line_reviews(desk):
    c, base, folder, state = desk()
    semantic = folder / 'output' / 'semantic'
    originals = {p.name: p.read_bytes() for p in semantic.glob('*.json')}

    first = c.get(base + '/pages/1').json()
    assert first['schema'] == 2
    assert first['geometry'] == {'width': 1000, 'height': 1400}
    assert first['lines'] == default_pages()[0]['lines']
    assert first['lines'][1]['candidate'] == '错字出现在这里。'
    assert first['line_reviews'] == {}

    old = c.get(base + '/pages/3').json()
    assert old['schema'] == 1 and old['lines'] == [] and old['geometry'] == {}
    assert old['line_reviews'] == {}

    # 整本行级复核只保存在草稿与历史中，不在总览 public 中泄露。
    assert 'line_reviews' not in c.get(base).json()
    assert 'line_reviews' not in state.public(state.load())
    assert state.load()['line_reviews'] == {}

    # PUT 顶层的 line_reviews 只保存本页复核；客户端伪造的 lines/geometry 被忽略。
    saved = c.put(base, json=page_body(
        c, base, 1, line_reviews={'p1-l2': 'confirmed', 'p1-l3': 'ignored'},
        lines=[{'id': 'p1-l9', 'text': '伪造行'}], geometry={'width': 1}))
    assert saved.status_code == 200, saved.text
    result = saved.json()
    assert result['revision'] == 1
    assert result['line_reviews'] == {'p1-l2': 'confirmed', 'p1-l3': 'ignored'}
    assert draft_reviews(folder) == {'1': {'p1-l2': 'confirmed', 'p1-l3': 'ignored'}}
    assert 'line_reviews' not in c.get(base).json()
    after = c.get(base + '/pages/1').json()
    assert after['lines'] == default_pages()[0]['lines']
    assert after['geometry'] == {'width': 1000, 'height': 1400}
    assert after['line_reviews'] == {'p1-l2': 'confirmed', 'p1-l3': 'ignored'}
    assert {p.name: p.read_bytes() for p in semantic.glob('*.json')} == originals

    # corrected 也可保存；未知行 ID、跨页行 ID、非法状态与旧快照均被拒绝。
    accepted = c.put(base, json=page_body(c, base, 1, line_reviews={'p1-l1': 'corrected'}))
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()['line_reviews'] == {'p1-l1': 'corrected'}
    assert c.get(base).json()['revision'] == 2
    for bad in ({'p9-l9': 'confirmed'}, {'p2-l1': 'confirmed'}, {'p1-l1': 'done'},
                {'p1-l1': None}, {'p1-l1': []}, {'p1-l1': {}}, {'p1-l1': ['confirmed']},
                ['p1-l1'], None):
        response = c.put(base, json=page_body(c, base, 1, line_reviews=bad))
        assert response.status_code == 400, (bad, response.text)
    old_bad = c.put(base, json=page_body(c, base, 3, line_reviews={'p3-l1': 'confirmed'}))
    assert old_bad.status_code == 400
    assert c.get(base).json()['revision'] == 2
    assert draft_reviews(folder) == {'1': {'p1-l1': 'corrected'}}
    malformed = state.load()
    malformed['line_reviews'] = {'1': []}
    with pytest.raises(HTTPException) as exc:
        state.commit(malformed)
    assert exc.value.status_code == 400
    assert state.load()['revision'] == 2

    # 省略 line_reviews 的旧客户端保存保持向后兼容，并保留已有标记。
    legacy = {k: page_body(c, base, 1)[k] for k in ('revision', 'page', 'blocks', 'title', 'author', 'toc')}
    legacy['reviewed'] = False
    legacy.pop('line_reviews', None)
    kept = c.put(base, json=legacy)
    assert kept.status_code == 200, kept.text
    assert kept.json()['revision'] == 3
    assert kept.json()['line_reviews'] == {'p1-l1': 'corrected'}
    assert c.get(base + '/pages/1').json()['line_reviews'] == {'p1-l1': 'corrected'}

    # 显式空字典清除本页标记。
    cleared = c.put(base, json=page_body(c, base, 1, line_reviews={}))
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()['line_reviews'] == {}
    assert c.get(base + '/pages/1').json()['line_reviews'] == {}
    assert draft_reviews(folder) == {}


def test_reset_and_batch_invalidate_line_reviews(desk):
    c, base, folder, state = desk()

    def save_reviews(page, reviews):
        response = c.put(base, json=page_body(c, base, page, line_reviews=reviews))
        assert response.status_code == 200, response.text
        return response.json()

    save_reviews(1, {'p1-l1': 'confirmed', 'p1-l2': 'corrected'})
    save_reviews(2, {'p2-l1': 'ignored'})
    assert draft_reviews(folder) == {
        '1': {'p1-l1': 'confirmed', 'p1-l2': 'corrected'},
        '2': {'p2-l1': 'ignored'}}

    # 单页重置只清空该页的行级复核。
    reset = c.post(base + '/reset', json={'revision': c.get(base).json()['revision'], 'page': 1})
    assert reset.status_code == 200, reset.text
    assert reset.json()['line_reviews'] == {}
    assert c.get(base + '/pages/1').json()['line_reviews'] == {}
    assert c.get(base + '/pages/2').json()['line_reviews'] == {'p2-l1': 'ignored'}
    assert draft_reviews(folder) == {'2': {'p2-l1': 'ignored'}}

    save_reviews(1, {'p1-l2': 'confirmed'})
    before = draft_reviews(folder)
    spec = {'type': 'replace', 'from': 1, 'to': 2, 'find': '错字', 'replace': '正字',
            'regex': False, 'ignore_case': False, 'include_excluded': False,
            'include_edited': False}
    revision = c.get(base).json()['revision']
    preview = c.post(base + '/batch/preview', json=spec | {'revision': revision})
    assert preview.status_code == 200, preview.text
    found = preview.json()
    # 预览只读，不触碰行级复核。
    assert draft_reviews(folder) == before
    selected = [item['key'] for item in found['items'] if item['page'] == 1]
    assert selected
    applied = c.post(base + '/batch/apply', json=spec | {
        'revision': revision, 'token': found['token'], 'selected': selected})
    assert applied.status_code == 200, applied.text
    assert applied.json()['batch']['pages'] == [1]
    # 批量改动的第 1 页复核标记作废，未改动的第 2 页保留。
    assert c.get(base + '/pages/1').json()['line_reviews'] == {}
    assert c.get(base + '/pages/2').json()['line_reviews'] == {'p2-l1': 'ignored'}
    assert draft_reviews(folder) == {'2': {'p2-l1': 'ignored'}}

    # 再改第 2 页后，其标记也作废。
    spec2 = spec | {'from': 2, 'to': 2}
    revision = c.get(base).json()['revision']
    found2 = c.post(base + '/batch/preview', json=spec2 | {'revision': revision}).json()
    selected2 = [item['key'] for item in found2['items']]
    assert selected2
    applied2 = c.post(base + '/batch/apply', json=spec2 | {
        'revision': revision, 'token': found2['token'], 'selected': selected2})
    assert applied2.status_code == 200, applied2.text
    assert c.get(base + '/pages/2').json()['line_reviews'] == {}
    assert draft_reviews(folder) == {}


def test_history_records_diff_and_restores_line_reviews(desk):
    c, base, folder, state = desk()

    def save_page(page, *, text=None, reviews=None, reviewed=False, reason='手动保存',
                  omit_reviews=False):
        body = page_body(c, base, page, reviewed=reviewed, reason=reason)
        if text is not None:
            paragraph = next(b for b in body['blocks'] if b['kind'] == 'paragraph')
            paragraph['text'] = text
            paragraph['text_edited'] = True
        if not omit_reviews:
            body['line_reviews'] = body['line_reviews'] if reviews is None else reviews
        response = c.put(base, json=body)
        assert response.status_code == 200, response.text
        return response.json()

    first = save_page(1, text='第一版校订', reviews={'p1-l1': 'confirmed'})
    assert first['revision'] == 1
    second = save_page(1, reviews={'p1-l1': 'corrected', 'p1-l2': 'ignored'})
    assert second['revision'] == 2
    third = save_page(2, reviews={'p2-l1': 'ignored'})
    assert third['revision'] == 3

    record = json.loads((folder / 'proof' / 'history' / '3.json').read_text('utf-8'))
    assert record['format'] == 2
    assert record['line_reviews'] == {
        '1': {'p1-l1': 'corrected', 'p1-l2': 'ignored'},
        '2': {'p2-l1': 'ignored'}}
    snapshot = state.history_snapshot(3)
    assert snapshot['line_reviews'] == record['line_reviews']
    assert [v['revision'] for v in c.get(base + '/history').json()['versions']] == [3, 2, 1, 0]

    # 版本 2 与当前版本 3 只有第 2 页的复核不同：diff 仍识别差异。
    diff23 = c.get(base + '/history/2/diff').json()
    assert diff23['identical'] is False and diff23['changed_pages'] == [2]
    page2 = diff23['pages'][0]
    assert page2['content_changed'] is False and page2['modified'] == [] and page2['blocks'] == []
    assert page2['line_reviews'] == {
        'current': {'p2-l1': 'ignored'}, 'target': {}, 'changed': ['p2-l1']}

    # 版本 1 与当前版本 3：第 1 页块内容相同，但复核不同；第 2 页新增复核。
    diff13 = c.get(base + '/history/1/diff').json()
    assert diff13['identical'] is False
    pages = {p['page']: p for p in diff13['pages']}
    assert sorted(pages) == [1, 2]
    assert pages[1]['content_changed'] is False and pages[1]['modified'] == []
    assert pages[1]['line_reviews'] == {
        'current': {'p1-l1': 'corrected', 'p1-l2': 'ignored'},
        'target': {'p1-l1': 'confirmed'},
        'changed': ['p1-l1', 'p1-l2']}
    assert pages[2]['line_reviews']['changed'] == ['p2-l1']
    assert c.get(base + '/history/3/diff').json()['identical'] is True

    # 单页恢复可以只恢复行级复核；其他页的复核保持不变。
    restored = c.post(base + '/history/restore',
                      json={'revision': 3, 'target': 1, 'page': 1})
    assert restored.status_code == 200, restored.text
    data = restored.json()
    assert data['revision'] == 4 and data['page'] == 1
    assert data['line_reviews'] == {'p1-l1': 'confirmed'}
    assert c.get(base + '/pages/1').json()['line_reviews'] == {'p1-l1': 'confirmed'}
    assert c.get(base + '/pages/2').json()['line_reviews'] == {'p2-l1': 'ignored'}
    assert draft_reviews(folder) == {
        '1': {'p1-l1': 'confirmed'}, '2': {'p2-l1': 'ignored'}}
    again = c.post(base + '/history/restore',
                   json={'revision': 4, 'target': 1, 'page': 1})
    assert again.status_code == 400

    # 整稿恢复同步恢复 line_reviews，并清掉目标版本没有标记的页。
    whole = c.post(base + '/history/restore', json={'revision': 4, 'target': 1})
    assert whole.status_code == 200, whole.text
    assert whole.json()['revision'] == 5
    assert draft_reviews(folder) == {'1': {'p1-l1': 'confirmed'}}
    assert c.get(base + '/pages/1').json()['line_reviews'] == {'p1-l1': 'confirmed'}
    assert c.get(base + '/pages/2').json()['line_reviews'] == {}
    assert c.get(base + '/history/1/diff').json()['identical'] is True


def test_legacy_history_and_tampered_line_reviews(desk):
    c, base, folder, state = desk()

    def save_page(page, *, text=None, reviews=None):
        body = page_body(c, base, page)
        if text is not None:
            paragraph = next(b for b in body['blocks'] if b['kind'] == 'paragraph')
            paragraph['text'] = text
            paragraph['text_edited'] = True
        if reviews is not None:
            body['line_reviews'] = reviews
        response = c.put(base, json=body)
        assert response.status_code == 200, response.text
        return response.json()

    save_page(1, text='第一版校订', reviews={'p1-l1': 'confirmed'})
    save_page(1, text='第二版校订', reviews={'p1-l1': 'corrected'})

    # 旧历史记录没有 line_reviews：照常读取、对比与恢复。
    record_path = folder / 'proof' / 'history' / '1.json'
    legacy = json.loads(record_path.read_text('utf-8'))
    legacy.pop('line_reviews')
    record_path.write_text(json.dumps(legacy, ensure_ascii=False), 'utf-8')
    assert state.history_record(1)['line_reviews'] == {}
    assert state.history_snapshot(1)['line_reviews'] == {}
    assert [v['revision'] for v in c.get(base + '/history').json()['versions']] == [2, 1, 0]
    restored = c.post(base + '/history/restore', json={'revision': 2, 'target': 1, 'page': 1})
    assert restored.status_code == 200, restored.text
    assert restored.json()['line_reviews'] == {}
    assert c.get(base + '/pages/1').json()['line_reviews'] == {}
    assert c.get(base + '/pages/1').json()['blocks'][1]['text'] == '第一版校订'

    # 被篡改的历史记录若引用了快照中不存在的行 ID，恢复被拒绝且不改变当前稿。
    save_page(1, reviews={'p1-l1': 'ignored'})
    current_revision = c.get(base).json()['revision']
    record_path = folder / 'proof' / 'history' / '2.json'
    tampered = json.loads(record_path.read_text('utf-8'))
    tampered['line_reviews'] = {'1': {'p9-l9': 'confirmed'}}
    record_path.write_text(json.dumps(tampered, ensure_ascii=False), 'utf-8')
    before = draft_reviews(folder)
    rejected = c.post(base + '/history/restore',
                      json={'revision': current_revision, 'target': 2})
    assert rejected.status_code == 409
    assert draft_reviews(folder) == before
    assert c.get(base).json()['revision'] == current_revision


def test_unchanged_pages_reuse_history_digests_without_reserializing(desk, monkeypatch):
    _client, _base, folder, state = desk()
    stored = []
    original_store = ProofStore._store_page

    def spy(self, blocks):
        stored.append(blocks)
        return original_store(self, blocks)

    monkeypatch.setattr(ProofStore, '_store_page', spy)

    def save_page(page, text):
        meta = state.public(state.load())
        current = state.page(page)
        blocks = current['blocks']
        paragraph = next(b for b in blocks if b['kind'] == 'paragraph')
        paragraph['text'] = text
        paragraph['text_edited'] = True
        result = state.save({**meta, **current, 'blocks': blocks, 'reason': '手动保存'})
        assert result['revision'] == meta['revision'] + 1
        return result

    save_page(1, '第一页改动')
    assert len(stored) == 1
    first_digest = state.history_record(1)['changes']['1']
    stored.clear()

    # 第二次保存只序列化新改的第 2 页；未改的第 1 页直接复用历史内容摘要。
    save_page(2, '第二页改动')
    assert len(stored) == 1
    assert next(b for b in stored[0] if b['kind'] == 'paragraph')['text'] == '第二页改动'
    second = state.history_record(2)['changes']
    assert second['1'] == first_digest and second['2'] != first_digest

    stored.clear()
    save_page(1, '第一页再改')
    assert len(stored) == 1
    assert next(b for b in stored[0] if b['kind'] == 'paragraph')['text'] == '第一页再改'
    third = state.history_record(3)['changes']
    assert third['1'] != first_digest and third['2'] == second['2']
