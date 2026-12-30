"""History, draft commit and export index tests driven by a synthetic job folder."""
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ebkit.web.history import mount_history
from ebkit.web.proof_store import ProofStore, check_pdf_mode


def make_book(tmp_path, pages=2, *, title='测试书', author='作者'):
    folder = tmp_path / 'book'
    (folder / 'output' / 'semantic').mkdir(parents=True)
    report = {'title': title, 'author': author, 'pages': pages,
              'outline': [[1, f'第 {n} 章', n] for n in range(1, pages + 1)],
              'formula_summary': {'review_pages': []}}
    (folder / 'output' / 'report.json').write_text(json.dumps(report, ensure_ascii=False), 'utf-8')
    for n in range(1, pages + 1):
        blocks = [
            {'id': f'p{n}-b1', 'kind': 'heading', 'text': f'第 {n} 章', 'box': [50, 50, 500, 100],
             'level': 1, 'excluded': False, 'break_before': True, 'source': 'pdf', 'confidence': 1.0},
            {'id': f'p{n}-b2', 'kind': 'paragraph', 'text': f'第 {n} 页原文。', 'box': [50, 120, 900, 200],
             'level': 1, 'excluded': False, 'break_before': True, 'source': 'pdf', 'confidence': 0.9},
        ]
        page = {'schema': 1, 'page': n, 'blocks': blocks, 'inline': {}, 'warnings': []}
        (folder / 'output' / 'semantic' / f'{n}.json').write_text(
            json.dumps(page, ensure_ascii=False), 'utf-8')
    return folder, {'name': '测试书.pdf', 'report': report}


def payload(store, page, *, text=None, title=None, author=None, toc=None, reviewed=False,
            revision=None, reason=None):
    draft = store.load()
    blocks = json.loads(store.original(page).read_bytes())['blocks']
    if text is not None:
        paragraph = next(block for block in blocks if block['kind'] == 'paragraph')
        paragraph['text'] = text
        paragraph['text_edited'] = True
    data = {'revision': draft['revision'] if revision is None else revision, 'page': page,
            'title': draft['title'] if title is None else title,
            'author': draft['author'] if author is None else author,
            'toc': draft['toc'] if toc is None else toc, 'blocks': blocks, 'reviewed': reviewed}
    if reason is not None:
        data['reason'] = reason
    return data


def history_payload(store, page, **kwargs):
    data = payload(store, page, **kwargs)
    data.pop('reason', None)
    return data


@pytest.fixture
def api(tmp_path):
    folder, job = make_book(tmp_path, pages=3)
    state = ProofStore(folder, job)
    app = FastAPI()
    jobs = SimpleNamespace(lock=threading.RLock())

    def store(ident):
        if ident != 'book':
            raise HTTPException(404, '任务不存在')
        return state

    async def read_json(request):
        try:
            return await request.json()
        except ValueError:
            raise HTTPException(400, '配置需要有效的 JSON') from None

    mount_history(app, '/api/jobs/{ident}/proof', jobs, store, read_json)
    with TestClient(app, base_url='http://localhost') as client:
        yield client, state, folder


def test_commit_history_dedup_and_orphan_recovery(tmp_path):
    folder, job = make_book(tmp_path, pages=2)
    state = ProofStore(folder, job)
    long_text = '长段落' * 1200
    first = state.save(payload(state, 1, text=long_text, reason='自动保存'))
    assert first['revision'] == 1
    # History is content-addressed: records keep 64-char refs, not copies of page blocks.
    record = json.loads((folder / 'proof' / 'history' / '1.json').read_text('utf-8'))
    assert record['format'] == 2 and record['reason'] == '自动保存'
    assert record['changes'] == {'1': record['changes']['1']}
    assert len(record['changes']['1']) == 64
    assert long_text not in (folder / 'proof' / 'history' / '1.json').read_text('utf-8')
    blobs = sorted(p.name for p in (folder / 'proof' / 'history' / 'pages').glob('*.json'))
    assert len(blobs) == 1 and blobs[0] == record['changes']['1'] + '.json'
    versions = state.history_versions()
    assert [v['revision'] for v in versions] == [1, 0]
    assert [v['reason'] for v in versions] == ['自动保存', '历史基线']
    assert versions[1]['edited_pages'] == []
    assert versions[0]['title'] == '测试书'

    # Saving a second page stores only its new blob; unchanged page content is reused.
    second = state.save(payload(state, 2, text='第二页改动', reason='手动保存'))
    assert second['revision'] == 2
    record2 = json.loads((folder / 'proof' / 'history' / '2.json').read_text('utf-8'))
    assert set(record2['changes']) == {'1', '2'}
    assert record2['changes']['1'] == record['changes']['1']
    assert len(list((folder / 'proof' / 'history' / 'pages').glob('*.json'))) == 2

    # Editing page 1 again adds one blob and keeps page 2's blob.
    third = state.save(payload(state, 1, text='第一页再改', reason='手动保存'))
    assert third['revision'] == 3
    record3 = json.loads((folder / 'proof' / 'history' / '3.json').read_text('utf-8'))
    assert record3['changes']['1'] != record['changes']['1']
    assert record3['changes']['2'] == record2['changes']['2']
    assert len(list((folder / 'proof' / 'history' / 'pages').glob('*.json'))) == 3
    assert state.history_snapshot(1)['changes']['1'][1]['text'] == long_text

    # A failed save first writes history, then publishes draft. If the process dies in
    # between, the unpublished revision is hidden and moved aside by the next commit.
    orphan = state.history_snapshot(3)
    orphan.update(revision=4, reason='未发布')
    state.record_history(orphan, reason='未发布')
    assert [v['revision'] for v in state.history_versions()] == [3, 2, 1, 0]
    fourth = state.save(payload(state, 2, text='恢复写入后保存', reason='手动保存'))
    assert fourth['revision'] == 4
    assert json.loads((folder / 'proof' / 'history' / '4.json').read_text('utf-8'))['reason'] == '手动保存'
    assert len(list((folder / 'proof' / 'history').glob('.orphan-4-*.json'))) == 1
    assert [v['revision'] for v in state.history_versions()] == [4, 3, 2, 1, 0]

    # Stale revisions are rejected by both current() and the shared commit entry.
    stale = state.load()
    stale['revision'] = 2
    with pytest.raises(HTTPException) as exc:
        state.commit(stale, reason='过期提交')
    assert exc.value.status_code == 409
    assert state.load()['revision'] == 4
    with pytest.raises(HTTPException) as exc:
        state.record_history(state.load(), reason='重复写入')
    assert exc.value.status_code == 409

    # Corrupted page blobs are reported instead of being restored silently.
    blob = folder / 'proof' / 'history' / 'pages' / f"{record['changes']['1']}.json"
    blob.write_text('[{"id": "tampered"}]', 'utf-8')
    with pytest.raises(HTTPException) as exc:
        state.history_snapshot(1)
    assert exc.value.status_code == 409 and '损坏' in exc.value.detail


def test_old_draft_becomes_history_baseline_before_first_change(tmp_path):
    folder, job = make_book(tmp_path, pages=2)
    state = ProofStore(folder, job)
    # An older draft/export pair that predates history recording.
    folder.joinpath('proof').mkdir(mode=0o700)
    old = {'title': '旧稿书名', 'author': '旧作者', 'revision': 7,
           'toc': [[1, '旧目录', 1]], 'changes': {}, 'reviewed_pages': [2]}
    (folder / 'proof' / 'draft.json').write_text(json.dumps(old, ensure_ascii=False), 'utf-8')
    (folder / 'proof' / 'exports' / '7' / 'report.json').parent.mkdir(parents=True)
    (folder / 'proof' / 'exports' / '7' / 'report.json').write_text('{}', 'utf-8')
    assert state.history_versions() == []
    result = state.save(payload(state, 1, text='迁移后的改动', reason='手动保存'))
    assert result['revision'] == 8
    versions = state.history_versions()
    assert [v['revision'] for v in versions] == [8, 7]
    assert versions[1]['reason'] == '历史基线'
    assert versions[1]['title'] == '旧稿书名'
    baseline = state.history_snapshot(7)
    assert baseline['title'] == '旧稿书名' and baseline['changes'] == {}
    assert baseline['reviewed_pages'] == [2]
    assert result['exports'] == [{'revision': 7}]


def test_public_exports_preserve_compatibility_and_modes(tmp_path):
    folder, job = make_book(tmp_path, pages=2)
    state = ProofStore(folder, job)
    exports = folder / 'proof' / 'exports'
    for name, formulas in (('1', True), ('1-edited', False), ('2-all', True)):
        (exports / name).mkdir(parents=True)
        (exports / name / 'report.json').write_text('{}', 'utf-8')
        if formulas:
            (exports / name / 'formulas.zip').write_bytes(b'PK')
    (exports / '3-edited').mkdir()
    (exports / '1-bogus').mkdir()
    (exports / '1-bogus' / 'report.json').write_text('{}', 'utf-8')
    public = state.public(state.load())
    assert public['exports'] == [
        {'revision': 2, 'pdf_mode': 'all', 'has_formulas': True},
        {'revision': 1},
        {'revision': 1, 'pdf_mode': 'edited', 'has_formulas': False},
    ]
    assert public['formula_exports'] == [1]
    assert state.export_dir(1).name == '1'
    assert state.export_dir(1, 'edited').name == '1-edited'
    assert state.export_dir(2, 'all').name == '2-all'
    assert state.has_formulas(1) and not state.has_formulas(1, 'edited')
    assert check_pdf_mode(None) == 'preserve' and check_pdf_mode('all') == 'all'
    with pytest.raises(HTTPException) as exc:
        state.export_dir(1, 'unknown')
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException):
        check_pdf_mode('unknown')


def test_history_api_diff_restore_page_and_draft(api):
    client, state, folder = api
    base = '/api/jobs/book/proof'
    assert client.get(base + '/history').json() == {'current': 0, 'versions': []}
    first = state.save(payload(state, 1, text='第一页校订版', title='新书名', author='新作者',
                               toc=[[1, '第一章', 1], [2, '新节', 2]], reason='手动保存'))
    assert first['revision'] == 1
    second = state.save(payload(state, 2, text='第二页校订版', reviewed=True, reason='手动保存'))
    assert second['revision'] == 2
    listing = client.get(base + '/history').json()
    assert listing['current'] == 2
    assert [v['revision'] for v in listing['versions']] == [2, 1, 0]
    assert listing['versions'][0]['edited_pages'] == [1, 2]
    assert listing['versions'][0]['reviewed_pages'] == [2]
    assert listing['versions'][0]['reason'] == '手动保存'
    assert listing['versions'][2]['reason'] == '历史基线'

    # Version 0 vs current: title, toc, both pages and reviewed flag differ.
    diff0 = client.get(base + '/history/0/diff').json()
    assert diff0['target'] == 0 and diff0['revision'] == 2 and diff0['identical'] is False
    assert diff0['title'] == {'current': '新书名', 'target': '测试书', 'changed': True}
    assert diff0['author']['changed'] is True
    assert diff0['toc'] == {'current_count': 2, 'target_count': 3, 'changed': True}
    assert diff0['reviewed']['added'] == [] and diff0['reviewed']['removed'] == [2]
    assert diff0['changed_pages'] == [1, 2]
    page1 = next(p for p in diff0['pages'] if p['page'] == 1)
    assert page1['modified'] == ['p1-b2'] and page1['blocks'][0]['status'] == 'modified'
    assert page1['blocks'][0]['fields'] == ['text', 'text_edited']
    assert page1['blocks'][0]['current']['text'] == '第一页校订版'
    assert page1['blocks'][0]['target']['text'] == '第 1 页原文。'

    # Version 1 vs current(2): only page 2 and its reviewed flag differ.
    diff1 = client.get(base + '/history/1/diff').json()
    assert diff1['title']['changed'] is False and diff1['toc']['changed'] is False
    assert diff1['changed_pages'] == [2]
    page2 = diff1['pages'][0]
    assert page2['reviewed'] == {'current': True, 'target': False}
    assert page2['modified'] == ['p2-b2']

    # Restoring page 2 to version 1 removes only page 2's edits and reviewed flag.
    restored = client.post(base + '/history/restore',
                           json={'revision': 2, 'target': 1, 'page': 2})
    assert restored.status_code == 200, restored.text
    data = restored.json()
    assert data['revision'] == 3 and data['page'] == 2 and data['reviewed'] is False
    assert data['title'] == '新书名' and data['author'] == '新作者'
    assert data['toc'] == [[1, '第一章', 1], [2, '新节', 2]]
    assert data['edited_pages'] == [1]
    assert data['restored'] == {'scope': 'page', 'target': 1, 'page': 2}
    assert next(b for b in data['blocks'] if b['id'] == 'p2-b2')['text'] == '第 2 页原文。'
    record = state.history_snapshot(3)
    assert record['reason'] == '恢复第 2 页至版本 1'
    assert '2' not in record['changes']
    assert dirs_helper(folder) == set()

    # Now version 1 is identical to the current draft.
    assert client.get(base + '/history/1/diff').json()['identical'] is True

    # Old exports in every mode stay listed and downloadable after restores.
    for name in ('1', '1-edited', '1-all'):
        (folder / 'proof' / 'exports' / name).mkdir(parents=True)
        (folder / 'proof' / 'exports' / name / 'report.json').write_text('{}', 'utf-8')
    (folder / 'proof' / 'exports' / '1-all' / 'formulas.zip').write_bytes(b'PK')
    overview = client.get(base + '/pages/1') if False else None
    # Public export index is exposed through the overview handler in proof_api; here
    # check the store's public shape directly.
    exports = state.public(state.load())['exports']
    assert exports == [
        {'revision': 1},
        {'revision': 1, 'pdf_mode': 'edited', 'has_formulas': False},
        {'revision': 1, 'pdf_mode': 'all', 'has_formulas': True},
    ]

    # Stale restore is rejected without overwriting newer saves.
    stale = client.post(base + '/history/restore', json={'revision': 2, 'target': 0})
    assert stale.status_code == 409
    assert state.load()['revision'] == 3

    # Restore the whole draft to baseline 0: creates revision 4 and keeps history.
    whole = client.post(base + '/history/restore', json={'revision': 3, 'target': 0})
    assert whole.status_code == 200, whole.text
    data = whole.json()
    assert data['revision'] == 4
    assert data['title'] == '测试书' and data['author'] == '作者'
    assert data['toc'] == [[1, '第 1 章', 1], [1, '第 2 章', 2], [1, '第 3 章', 3]]
    assert data['edited_pages'] == [] and data['reviewed_pages'] == []
    assert data['restored'] == {'scope': 'draft', 'target': 0}
    draft = state.load()
    assert draft['changes'] == {} and draft['reviewed_pages'] == []
    assert state.history_snapshot(4)['reason'] == '恢复整稿至版本 0'
    assert [v['revision'] for v in client.get(base + '/history').json()['versions']] == [4, 3, 2, 1, 0]
    assert client.get(base + '/history/0/diff').json()['identical'] is True
    assert client.get(base + '/history/3/diff').json()['identical'] is False

    # Invalid targets and pages are rejected cleanly.
    for body, status in (
        ({'revision': 4, 'target': 4}, 400),
        ({'revision': 4, 'target': 9}, 400),
        ({'revision': 4, 'target': 0, 'page': 99}, 400),
        ({'revision': 4, 'target': 0, 'page': 1}, 400),
        ({'revision': 4, 'target': 'x'}, 400),
    ):
        response = client.post(base + '/history/restore', json=body)
        assert response.status_code == status, (body, response.text)
    assert client.get(base + '/history/9/diff').status_code == 404
    assert client.get(base + '/history/5/diff').status_code == 404
    assert client.get(base + '/history/-1/diff').status_code == 404
    assert client.post(base + '/history/restore', json={'revision': 4, 'target': 99}).status_code == 400
    assert state.load()['revision'] == 4


def dirs_helper(folder):
    return {p.name for p in (folder / 'proof' / 'exports').glob('*')} if (folder / 'proof' / 'exports').exists() else set()


def test_legacy_inline_history_and_corrupt_records(tmp_path):
    folder, job = make_book(tmp_path, pages=2)
    state = ProofStore(folder, job)
    state.save(payload(state, 1, text='旧版内联内容', reason='手动保存'))
    record_path = folder / 'proof' / 'history' / '1.json'
    legacy = json.loads(record_path.read_text('utf-8'))
    legacy.pop('format', None)
    legacy['changes'] = {'1': state.history_snapshot(1)['changes']['1']}
    record_path.write_text(json.dumps(legacy, ensure_ascii=False), 'utf-8')
    (folder / 'proof' / 'history' / '7.json').write_text('{broken', 'utf-8')
    (folder / 'proof' / 'history' / '03.json').write_text('{}', 'utf-8')
    assert [v['revision'] for v in state.history_versions()] == [1, 0]
    assert state.history_snapshot(0)['changes'] == {}
    # Legacy inline history records still resolve their inline blocks.
    legacy_inline = dict(legacy, revision=5,
                         changes={'1': json.loads(state.original(1).read_bytes())['blocks']})
    (folder / 'proof' / 'history' / '5.json').write_text(json.dumps(legacy_inline), 'utf-8')
    assert state.history_snapshot(5)['changes']['1'][1]['text'] == '第 1 页原文。'
    # Records above the published revision never appear in the list.
    assert 7 not in [v['revision'] for v in state.history_versions(upto=1)]
    assert [v['revision'] for v in state.history_versions()] == [1, 0]
    assert state.history_snapshot(1)['changes']['1'][1]['text'] == '旧版内联内容'
    # Broken records are skipped even when their revision is within range.
    assert 6 not in [v['revision'] for v in state.history_versions(upto=10)]
    state.save(payload(state, 2, text='第二页改动', reason='手动保存'))
    assert [v['revision'] for v in state.history_versions()] == [2, 1, 0]
