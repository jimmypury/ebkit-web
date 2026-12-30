"""全书批量校订：预览只读、逐项应用、整批版本、历史恢复与安全边界。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip('fastapi')
from fastapi.testclient import TestClient

from ebkit.web import batch
from ebkit.web.job_state import save_job
from ebkit.web.server import create_app

IDENT = 'a' * 32


def block(ident, kind, text, *, level=1, excluded=False, **extra):
    return {'id': ident, 'kind': kind, 'text': text, 'box': [40, 40, 500, 100],
            'level': level, 'excluded': excluded, 'break_before': True,
            'source': extra.pop('source', 'pdf'), 'confidence': None} | extra


def margin(ident, role, text):
    return block(ident, 'paragraph', text, excluded=True, source=role,
                 margin={'role': role, 'side': 'top' if role != 'footer' else 'bottom',
                         'reason': '固定位置重复', 'hits': 2})


def default_pages():
    inline = {'⟦公式1⟧': {'tag': 'math', 'box': [20, 20, 80, 40]},
              '⟦上标1·2⟧': {'tag': 'sup', 'value': '2'}}
    first = [
        block('p1-b1', 'heading', '第一章 河道的形状', level=1),
        block('p1-b2', 'paragraph', '错字 出现在 这里。中 文 之间 有 空 格。'),
        block('p1-b3', 'paragraph', '错字 第二次 出现，还有 错字。'),
        block('p1-b4', 'paragraph', '人工 校订 错字', text_edited=True),
        block('p1-b5', 'paragraph', '排除 错字', excluded=True),
        block('p1-b6', 'formula', '错字'),
        block('p1-b7', 'table', '错字'),
        block('p1-b8', 'paragraph', '含 ⟦公式1⟧ 与 ⟦上标1·2⟧ 标记，错字'),
        block('p1-b9', 'heading', '第二节', level=2),
        block('p1-b10', 'paragraph', '第 1 章，共 3 页。'),
    ]
    second = [
        margin('p2-m1', 'header', '页眉 错字'),
        margin('p2-m2', 'footer', '页脚'),
        margin('p2-m3', 'page_number', '2'),
        block('p2-b1', 'paragraph', '第二页 错字 与 中 文'),
        block('p2-b2', 'heading', '末级标题', level=6),
    ]
    third = [block('p3-b1', 'paragraph', '第三页 错字')]
    return [(first, inline), (second, {}), (third, {})]


def make_library(tmp_path, pages=None, *, reviewed=None, changes=None, name='home'):
    pages = default_pages() if pages is None else pages
    home = tmp_path / name
    folder = home / 'jobs' / IDENT
    output = folder / 'output'
    (output / 'semantic').mkdir(parents=True)
    (folder / 'proof').mkdir()
    outline = [[1, '第一章 河道的形状', 1], [1, '第二页', 2]]
    report = {
        'pages': len(pages), 'ocr_pages': 0, 'bookmarks': len(outline), 'warnings': [],
        'vision_calls': 0, 'decision_calls': 0, 'outline_source': 'pdf',
        'text_pages': len(pages), 'title': '测试书', 'author': '', 'outline': outline,
        'formula_summary': {'review_pages': []},
    }
    for number, (blocks, inline) in enumerate(pages, 1):
        page = {'schema': 1, 'page': number, 'blocks': blocks, 'inline': inline, 'warnings': []}
        (output / 'semantic' / f'{number}.json').write_text(
            json.dumps(page, ensure_ascii=False), encoding='utf-8')
    (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False), encoding='utf-8')
    summary = {'pages': len(pages), 'ocr_pages': 0, 'bookmarks': len(outline), 'warnings': [],
               'vision_calls': 0, 'decision_calls': 0, 'outline_source': 'pdf',
               'text_pages': len(pages)}
    save_job(folder, {'id': IDENT, 'name': '测试书.pdf', 'status': 'done', 'stage': '转换完成',
                      'created_at': '2026-01-01T00:00:00+00:00', 'progress': 100,
                      'report': summary, 'error': None})
    draft = {'title': '测试书', 'author': '', 'revision': 0,
             'toc': [[1, '第一章 河道的形状', 1], [1, '第二页', 2]],
             'changes': changes or {},
             'reviewed_pages': list(range(1, len(pages) + 1)) if reviewed is None else reviewed}
    (folder / 'proof' / 'draft.json').write_text(
        json.dumps(draft, ensure_ascii=False), encoding='utf-8')
    return folder


@pytest.fixture
def desk(tmp_path):
    clients = []

    def build(pages=None, **kwargs):
        folder = make_library(tmp_path, pages, **kwargs)
        client = TestClient(create_app(folder.parents[1], tmp_path / 'empty.env'),
                            base_url='http://localhost', headers={'X-Ebkit': '1'})
        client.__enter__()
        clients.append(client)
        return client, f'/api/jobs/{IDENT}/proof', folder

    yield build
    for client in clients:
        client.__exit__(None, None, None)


def preview(client, base, body=None, **fields):
    body = dict(body or {}) | fields
    if 'revision' not in body:
        body['revision'] = client.get(base).json()['revision']
    return client.post(base + '/batch/preview', json=body)


def apply(client, base, body, **extra):
    if 'revision' not in body:
        body = body | {'revision': client.get(base).json()['revision']}
    return client.post(base + '/batch/apply', json=body | extra)


def replace_body(**overrides):
    return {'type': 'replace', 'from': 1, 'to': 3, 'find': '错字', 'replace': '正字',
            'regex': False, 'ignore_case': False, 'include_excluded': False,
            'include_edited': False} | overrides


def test_preview_is_read_only_and_validates_bounds(desk, tmp_path):
    c, base, folder = desk()
    draft_path = folder / 'proof' / 'draft.json'
    before = draft_path.read_bytes()
    history = folder / 'proof' / 'history'
    result = preview(c, base, **replace_body())
    assert result.status_code == 200, result.text
    data = result.json()
    assert data['revision'] == 0 and data['total_hits'] == 6
    assert data['pages'] == [{'page': 1, 'hits': 4}, {'page': 2, 'hits': 1},
                            {'page': 3, 'hits': 1}]
    assert data['skipped'] == {'excluded': 1, 'edited': 1, 'visual': 2, 'margin': 3}
    assert data['unavailable'] == []
    assert len(data['token']) == 64 and all(len(item['key']) == 20 for item in data['items'])
    assert all('错字' in item['before'] and '正字' in item['after'] for item in data['items'])
    # 预览不能写入草稿或历史。
    assert draft_path.read_bytes() == before
    assert not history.exists()
    assert c.get(base + '/pages/1').json()['blocks'][1]['text'].startswith('错字')

    for bad in ({'from': 0}, {'to': 4}, {'from': 3, 'to': 2}, {'from': '1'},
                {'revision': None}, {'type': 'unknown'}):
        assert preview(c, base, **replace_body(**bad)).status_code == 400
    assert preview(c, base, **replace_body(revision=5)).status_code == 409
    assert apply(c, base, replace_body(), token='0' * 64, selected=[]).status_code == 400
    assert apply(c, base, replace_body(), token='0' * 64, selected=['0' * 20]).status_code == 412

    empty = preview(c, base, **replace_body(find='不存在的词', replace='无')).json()
    assert empty['total_hits'] == 0 and empty['items'] == [] and empty['pages'] == []
    assert len(empty['token']) == 64

    assert preview(c, base, **replace_body(find='[', regex=True)).status_code == 400
    assert preview(c, base, **replace_body(find='a' * 201, regex=True)).status_code == 400
    assert preview(c, base, **replace_body(replace='x' * 1001)).status_code == 400
    assert preview(c, base, **replace_body(find='', replace='x')).status_code == 400
    missing_group = preview(c, base, **replace_body(find='错', replace=r'\9', regex=True, to=1))
    assert missing_group.status_code == 400 and '分组' in missing_group.json()['detail']

    # 常见分组与反向引用替换兼容。
    grouped = preview(c, base, **replace_body(find='(河)(道)', replace=r'\2\1', regex=True,
                                               to=1)).json()
    assert grouped['total_hits'] == 1
    assert '河道的形状' in grouped['items'][0]['before']
    assert '道河的形状' in grouped['items'][0]['after']
    named = preview(c, base, **replace_body(find=r'(?P<word>错)字', replace=r'\g<word>词',
                                            regex=True, to=1)).json()
    assert named['total_hits'] == 4 and all('错词' in item['after'] for item in named['items'])


def test_regex_zero_length_insertion_and_apply(desk):
    c, base, _folder = desk()
    body = replace_body(find='^', replace='※', regex=True, to=1)
    found = preview(c, base, **body).json()
    assert found['total_hits'] > 0
    first = found['items'][0]
    assert first['before'].startswith('第') and first['after'].startswith('※')
    result = apply(c, base, body, token=found['token'], selected=[first['key']])
    assert result.status_code == 200, result.text
    page = c.get(base + '/pages/1').json()
    block = next(b for b in page['blocks'] if b['id'] == first['block_id'])
    assert block['text'].startswith('※') and block['text_edited'] is True
    assert c.get(base).json()['edited_pages'] == [1]


def test_apply_subset_commits_one_version_and_history_restores_batch(desk):
    c, base, folder = desk()
    originals = {p.name: p.read_bytes() for p in (folder / 'output' / 'semantic').glob('*.json')}
    body = replace_body()
    found = preview(c, base, **body).json()
    page1 = [item['key'] for item in found['items'] if item['page'] == 1][:1]
    page3 = [item['key'] for item in found['items'] if item['page'] == 3]
    selected = page1 + page3
    result = apply(c, base, body, token=found['token'], selected=selected)
    assert result.status_code == 200, result.text
    applied = result.json()
    assert applied['revision'] == 1
    assert applied['edited_pages'] == [1, 3]
    assert applied['reviewed_pages'] == [2]
    assert applied['batch'] == {'pages': [1, 3], 'items': 2, 'type': 'replace',
                               'from': 1, 'to': 3, 'reason': '批量校订'}
    first = c.get(base + '/pages/1').json()
    assert first['blocks'][1]['text'].startswith('正字') and first['blocks'][1]['text_edited']
    assert '错字' in first['blocks'][2]['text']  # 同一页未勾选的命中项保持不变
    third = c.get(base + '/pages/3').json()
    assert '正字' in third['blocks'][0]['text']
    assert '错字' in c.get(base + '/pages/2').json()['blocks'][3]['text']
    assert c.get(base).json()['revision'] == 1
    assert {p.name: p.read_bytes() for p in (folder / 'output' / 'semantic').glob('*.json')} == originals

    history = c.get(base + '/history').json()
    assert history['current'] == 1
    assert [(v['revision'], v['reason']) for v in history['versions']] == [
        (1, '批量校订'), (0, '历史基线')]
    assert history['versions'][0]['edited_pages'] == [1, 3]
    restored = c.post(base + '/history/restore', json={'revision': 1, 'target': 0})
    assert restored.status_code == 200, restored.text
    assert restored.json()['revision'] == 2
    after = c.get(base).json()
    assert after['edited_pages'] == [] and after['reviewed_pages'] == [1, 2, 3]
    assert c.get(base + '/pages/1').json()['blocks'][1]['text'].startswith('错字')
    assert c.get(base + '/pages/3').json()['blocks'][0]['text'].startswith('第三页 错字')
    # 旧预览不能在提交后被再次应用。
    again = apply(c, base, body | {'revision': 0}, token=found['token'], selected=selected)
    assert again.status_code == 409
    assert c.get(base).json()['revision'] == 2


def test_stale_preview_conflict_and_atomic_validation(desk):
    c, base, folder = desk(reviewed=[1, 2, 3])
    history = folder / 'proof' / 'history'
    body = replace_body()
    first = preview(c, base, **body).json()
    stale = apply(c, base, body, token='f' * 64, selected=[first['items'][0]['key']])
    assert stale.status_code == 412
    assert apply(c, base, body, token=first['token'], selected=['f' * 20]).status_code == 412
    changed = apply(c, base, body | {'replace': '改字'}, token=first['token'],
                    selected=[first['items'][0]['key']])
    assert changed.status_code == 412
    changed_range = apply(c, base, body | {'to': 2}, token=first['token'],
                          selected=[first['items'][0]['key']])
    assert changed_range.status_code == 412
    assert c.get(base).json()['revision'] == 0
    assert not history.exists()

    # 另一处保存推进版本后，旧预览应用返回 409 且不覆盖新稿。
    page = c.get(base + '/pages/1').json()
    meta = c.get(base).json()
    page['blocks'][1]['text'] = '人工 修改 已保存'
    page['blocks'][1]['text_edited'] = True
    saved = c.put(base, json={**meta, **page, 'reviewed': False})
    assert saved.status_code == 200 and saved.json()['revision'] == 1
    conflict = apply(c, base, body | {'revision': 0}, token=first['token'],
                     selected=[first['items'][0]['key']])
    assert conflict.status_code == 409
    assert '重新生成预览' in conflict.json()['detail']
    assert c.get(base).json()['revision'] == 1
    assert c.get(base + '/pages/1').json()['blocks'][1]['text'] == '人工 修改 已保存'

    # 重新预览；校验失败（删空段落）时整批不写入，修正勾选后可继续用同一预览应用。
    second = preview(c, base, **body).json()
    assert second['revision'] == 1
    empty_body = replace_body(find='第二页 错字 与 中 文', replace='', **{'from': 2, 'to': 2})
    empty = preview(c, base, **empty_body).json()
    assert empty['total_hits'] == 1
    bad = apply(c, base, empty_body, token=empty['token'],
                selected=[empty['items'][0]['key']])
    assert bad.status_code == 400
    assert '第 2 页' in bad.json()['detail'] and '不能为空' in bad.json()['detail']
    assert c.get(base).json()['revision'] == 1
    assert c.get(base + '/pages/2').json()['blocks'][3]['text'] == '第二页 错字 与 中 文'
    versions = c.get(base + '/history').json()['versions']
    assert [v['revision'] for v in versions] == [1, 0]
    good = apply(c, base, body, token=second['token'],
                 selected=[item['key'] for item in second['items'] if item['page'] == 3])
    assert good.status_code == 200 and good.json()['revision'] == 2
    assert c.get(base + '/pages/3').json()['blocks'][0]['text'].startswith('第三页 正字')
    assert c.get(base).json()['reviewed_pages'] == [2]


def test_protection_inline_tokens_cjk_heading_and_margin(desk):
    c, base, _folder = desk()
    # 行内公式与上下标标记不能匹配或删除。
    guarded = preview(c, base, **replace_body(find='⟦[^⟧]*⟧', replace='X', regex=True, to=1)).json()
    assert guarded['total_hits'] == 0
    # 普通替换只改文字段，保留标记与说明。
    hit = preview(c, base, **replace_body(find='错', replace='对', to=1)).json()
    token_item = next(item for item in hit['items'] if item['block_id'] == 'p1-b8')
    assert '⟦公式1⟧' in token_item['after'] and '⟦上标1·2⟧' in token_item['after']
    result = apply(c, base, replace_body(find='错', replace='对', to=1), token=hit['token'],
                   selected=[token_item['key']])
    assert result.status_code == 200, result.text
    page = c.get(base + '/pages/1').json()
    tagged = next(b for b in page['blocks'] if b['id'] == 'p1-b8')
    assert tagged['text'] == '含 ⟦公式1⟧ 与 ⟦上标1·2⟧ 标记，对字'
    assert tagged['text_edited'] is True
    assert [f['token'] for f in tagged['inline_formulas']] == ['⟦公式1⟧']
    # 图表、公式、表格结构、显式人工校订与默认排除内容都保持不变。
    for ident in ('p1-b4', 'p1-b5', 'p1-b6', 'p1-b7'):
        unchanged = next(b for b in page['blocks'] if b['id'] == ident)
        assert '错字' in unchanged['text']

    # 默认跳过人工校订与已排除块；显式选项允许包含它们。
    edited = preview(c, base, **replace_body(find='人工 校订 错字', replace='保留', to=1)).json()
    assert edited['total_hits'] == 0 and edited['skipped']['edited'] == 2
    explicit = preview(c, base, **replace_body(find='人工 校订 错字', replace='保留',
                                               include_edited=True, to=1)).json()
    assert explicit['total_hits'] == 1
    excluded = preview(c, base, **replace_body(find='排除 错字', replace='保留', to=1)).json()
    assert excluded['total_hits'] == 0 and excluded['skipped']['excluded'] == 1
    allowed = preview(c, base, **replace_body(find='排除 错字', replace='保留',
                                              include_excluded=True, to=1)).json()
    assert allowed['total_hits'] == 1

    # 中文空格整理：只删除汉字/中文标点之间的空格，保留数字两侧与行内标记两侧。
    cjk = preview(c, base, {'type': 'cjk_spaces', 'from': 1, 'to': 2}).json()
    assert cjk['total_hits'] > 0
    result = apply(c, base, {'type': 'cjk_spaces', 'from': 1, 'to': 2},
                   token=cjk['token'], selected=[item['key'] for item in cjk['items']])
    assert result.status_code == 200, result.text
    page = c.get(base + '/pages/1').json()
    text = next(b for b in page['blocks'] if b['id'] == 'p1-b2')['text']
    assert ' ' not in text and '中文之间有空' in text and text.endswith('格。')
    assert '第 1 章，共 3 页。' in next(b for b in page['blocks'] if b['id'] == 'p1-b10')['text']
    token_text = next(b for b in page['blocks'] if b['id'] == 'p1-b8')['text']
    assert '含 ⟦公式1⟧ 与 ⟦上标1·2⟧' in token_text
    second = c.get(base + '/pages/2').json()
    assert next(b for b in second['blocks'] if b['id'] == 'p2-b1')['text'] == '第二页错字与中文'

    # 标题层级：只调整标题，边界层级跳过，不改变文字。
    down = preview(c, base, {'type': 'heading_level', 'from': 1, 'to': 2,
                             'action': 'down'}).json()
    assert [item['block_id'] for item in down['items']] == ['p1-b1', 'p1-b9']  # 标题层级不受文字校订标记阻挡
    result = apply(c, base, {'type': 'heading_level', 'from': 1, 'to': 2, 'action': 'down'},
                   token=down['token'], selected=[item['key'] for item in down['items']])
    assert result.status_code == 200, result.text
    page = c.get(base + '/pages/1').json()
    assert next(b for b in page['blocks'] if b['id'] == 'p1-b1')['level'] == 2
    assert next(b for b in page['blocks'] if b['id'] == 'p1-b9')['level'] == 3
    assert next(b for b in c.get(base + '/pages/2').json()['blocks']
                if b['id'] == 'p2-b2')['level'] == 6
    set_level = preview(c, base, {'type': 'heading_level', 'from': 2, 'to': 2, 'action': 'set',
                                  'level': 4}).json()
    result = apply(c, base, {'type': 'heading_level', 'from': 2, 'to': 2, 'action': 'set',
                             'level': 4}, token=set_level['token'],
                   selected=[item['key'] for item in set_level['items']])
    assert result.status_code == 200
    assert next(b for b in c.get(base + '/pages/2').json()['blocks']
                if b['id'] == 'p2-b2')['level'] == 4

    # 页眉页脚与页码批量保留/排除；不触碰已排除正文。
    keep = preview(c, base, {'type': 'margin', 'from': 1, 'to': 2, 'action': 'keep'}).json()
    assert keep['total_hits'] == 3 and keep['skipped'] == {
        'excluded': 0, 'edited': 0, 'visual': 0, 'margin': 0}
    assert {'p2-m1', 'p2-m2', 'p2-m3'} == {item['block_id'] for item in keep['items']}
    result = apply(c, base, {'type': 'margin', 'from': 1, 'to': 2, 'action': 'keep'},
                   token=keep['token'], selected=[item['key'] for item in keep['items']])
    assert result.status_code == 200, result.text
    second = c.get(base + '/pages/2').json()
    for ident in ('p2-m1', 'p2-m2', 'p2-m3'):
        assert next(b for b in second['blocks'] if b['id'] == ident)['excluded'] is False
    assert next(b for b in c.get(base + '/pages/1').json()['blocks']
                if b['id'] == 'p1-b5')['excluded'] is True
    header_only = preview(c, base, {'type': 'margin', 'from': 2, 'to': 2, 'action': 'exclude',
                                    'roles': ['header']}).json()
    assert [item['block_id'] for item in header_only['items']] == ['p2-m1']
    assert preview(c, base, {'type': 'margin', 'from': 2, 'to': 2, 'action': 'exclude',
                             'roles': ['bogus']}).status_code == 400
    result = apply(c, base, {'type': 'margin', 'from': 2, 'to': 2, 'action': 'exclude',
                             'roles': ['header']}, token=header_only['token'],
                   selected=[item['key'] for item in header_only['items']])
    assert result.status_code == 200
    second = c.get(base + '/pages/2').json()
    assert next(b for b in second['blocks'] if b['id'] == 'p2-m1')['excluded'] is True
    assert next(b for b in second['blocks'] if b['id'] == 'p2-m2')['excluded'] is False


def test_preview_limits_and_unavailable_pages(desk, tmp_path):
    many = [block('m1', 'paragraph', 'x' * 501)]
    c, base, _folder = desk([(many, {})], name='many')
    over = preview(c, base, **replace_body(find='x', replace='y', to=1))
    assert over.status_code == 400
    assert '500' in over.json()['detail'] and '分段' in over.json()['detail']
    huge = [block('h1', 'paragraph', 'a' * 20001)]
    c2, base2, _folder = desk([(huge, {})], name='huge')
    too_big = preview(c2, base2, **replace_body(find='a+', replace='b', regex=True, to=1))
    assert too_big.status_code == 400 and '20000' in too_big.json()['detail']
    # 普通查找不受正则的单块上限限制。
    literal = preview(c2, base2, **replace_body(find='a' * 100, replace='b', to=1))
    assert literal.status_code == 200 and literal.json()['total_hits'] == 200

    c3, base3, folder3 = desk(name='missing')
    (folder3 / 'output' / 'semantic' / '2.json').unlink()
    partial = preview(c3, base3, **replace_body()).json()
    assert partial['unavailable'] == [2]
    assert {item['page'] for item in partial['items']} == {1, 3}
    result = apply(c3, base3, replace_body(), token=partial['token'],
                   selected=[item['key'] for item in partial['items']])
    assert result.status_code == 200, result.text
    assert result.json()['batch']['pages'] == [1, 3]
    assert result.json()['edited_pages'] == [1, 3]


def test_regex_runs_in_bounded_subprocess(desk, monkeypatch):
    slow = [block('t1', 'paragraph', 'a' * 16000 + '!')]
    c, base, _folder = desk([(slow, {})], name='slow')
    monkeypatch.setattr(batch, 'REGEX_TIMEOUT', 1.5)
    result = preview(c, base, **replace_body(find='(a+)+$', replace='x', regex=True, to=1))
    assert result.status_code == 400
    assert '超时' in result.json()['detail']
    # 子进程被回收后，普通正则仍可正常预览。
    monkeypatch.setattr(batch, 'REGEX_TIMEOUT', 10)
    ok = preview(c, base, **replace_body(find='!', replace='?', regex=True, to=1))
    assert ok.status_code == 200 and ok.json()['total_hits'] == 1
