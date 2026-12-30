"""v2 行级识别证据接入质量报告：逐行定位、去重、复核状态与摘要内存边界。"""
from __future__ import annotations

import json
import shutil

import pytest

pytest.importorskip('fastapi')
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ebkit.web import quality as quality_module
from ebkit.web.jobs import Jobs
from ebkit.web.proof_store import ProofStore
from ebkit.web.quality import mount_quality

ROOT = '/api/jobs/{ident}/proof'
IDENT = 'f' * 32
BASE = f'/api/jobs/{IDENT}/proof'
RAW_TEXT = '完整原始行文字不应出现在质量报告中'
CANDIDATE_TEXT = '候选文字也不应出现在质量报告中'


def blk(ident, text='正文内容。', box=(40, 100, 300, 140), **extra):
    block = {'id': ident, 'kind': 'paragraph', 'text': text, 'box': list(box), 'level': 1,
             'excluded': False, 'break_before': False, 'source': 'pdf', 'confidence': None}
    block.update(extra)
    return block


def line(ident, block_id='p1-b1', box=(40, 100, 300, 120), flags=(), **extra):
    item = {'id': ident, 'box': list(box), 'block_id': block_id, 'text': RAW_TEXT,
            'original_text': RAW_TEXT, 'candidate': CANDIDATE_TEXT, 'candidate_engine': 'glm-ocr',
            'engine': 'rapidocr', 'confidence': 0.95, 'flags': list(flags)}
    item.update(extra)
    return item


def make_home(tmp_path):
    home = tmp_path / 'home'
    (home / 'jobs').mkdir(parents=True, exist_ok=True)
    return home


def write_book(home, *, pages, report, semantic, draft=None, name='行级测试.pdf'):
    folder = home / 'jobs' / IDENT
    if folder.exists():
        shutil.rmtree(folder)
    (folder / 'output' / 'semantic').mkdir(parents=True)
    (folder / 'proof').mkdir(parents=True)
    summary = {'pages': pages, 'ocr_pages': 0, 'bookmarks': 1, 'warnings': [], 'vision_calls': 0,
               'decision_calls': 0, 'outline_source': '已有书签', 'text_pages': pages}
    job = {'id': IDENT, 'name': name, 'status': 'done', 'stage': '转换完成', 'progress': 100,
           'report': summary, 'created_at': '2026-01-01T00:00:00+00:00'}
    (folder / 'job.json').write_text(json.dumps(job, ensure_ascii=False), 'utf-8')
    (folder / 'output' / 'report.json').write_text(json.dumps(report, ensure_ascii=False), 'utf-8')
    for page, payload in semantic.items():
        if isinstance(payload, list):
            payload = {'schema': 1, 'page': page, 'blocks': payload, 'inline': {}, 'warnings': []}
        (folder / 'output' / 'semantic' / f'{page}.json').write_text(
            json.dumps(payload, ensure_ascii=False), 'utf-8')
    if draft is not None:
        (folder / 'proof' / 'draft.json').write_text(
            json.dumps(draft, ensure_ascii=False), 'utf-8')
    return folder


def make_client(home):
    jobs = Jobs(home / 'jobs')
    app = FastAPI()

    def store(ident):
        try:
            job = jobs.get(ident)
        except KeyError:
            raise HTTPException(404, '任务不存在') from None
        if job['status'] != 'done':
            raise HTTPException(409, '请等待转换完成后校订')
        return ProofStore(jobs.root / ident, job)

    mount_quality(app, ROOT, jobs, store, lambda request: None)
    return TestClient(app)


def modern_report(pages, **overrides):
    report = {
        'pages': pages, 'title': '行级质量测试', 'author': '', 'outline': [[1, '第一章', 1]],
        'outline_source': '已有书签', 'bookmarks': 1, 'warnings': [],
        'text_pages': pages, 'ocr_pages': pages, 'ocr_page_numbers': list(range(1, pages + 1)),
        'vision_calls': 0, 'decision_calls': 0, 'vision_attempted_pages': [],
        'vision_page_numbers': [], 'pages_without_text': [],
        'layout_engine': 'rules', 'layout_model_pages': 0,
        'layout_pages': [{'page': n, 'text_regions': 1, 'input_lines': 1, 'margins': 0,
                          'paragraphs': 1} for n in range(1, pages + 1)],
        'epub_layout': {}, 'epub_regions': [], 'margin_items': [], 'semantic_blocks': {},
        'models': {},
        'ocr_summary': {
            'engine': 'hybrid', 'fallback': True, 'attempted': pages, 'used': {'rapidocr': pages},
            'fallback_pages': [], 'cached_pages': [], 'low_confidence_pages': [],
            'suspicious_pages': [], 'upgraded_pages': [], 'uncertain_pages': [], 'hybrid': None,
        },
        'ocr_details': [{'page': n, 'requested': 'hybrid', 'engine': 'rapidocr', 'attempted': True,
                         'fallback': False, 'lines': 1, 'low_confidence': 0, 'min_confidence': 0.95,
                         'suspicious': 0} for n in range(1, pages + 1)],
        'coverage_pages': [{'page': n, 'code': 'complete', 'reason': '可见正文已由原文字层覆盖',
                            'supplement': False, 'scan': False, 'added': 0, 'unresolved': False,
                            'garbled': False} for n in range(1, pages + 1)],
        'formula_summary': {'total': 0, 'mathml': 0, 'review_pages': [], 'statuses': {}},
        'formulas': [],
    }
    report.update(overrides)
    return report


def find(data, **fields):
    return [item for item in data['items']
            if all(item.get(key) == value for key, value in fields.items())]


def draft(title='行级质量测试', revision=1, **extra):
    payload = {'title': title, 'author': '', 'revision': revision,
               'toc': [[1, '第一章', 1]], 'changes': {}, 'reviewed_pages': [],
               'line_reviews': {}}
    payload.update(extra)
    return payload


def test_v2_lines_are_individual_deduped_items_without_leaking_text(tmp_path):
    home = make_home(tmp_path)
    blocks = [
        blk('p1-b1', text='第一块正文内容。', box=(40, 100, 300, 140)),
        blk('p1-b2', text='第二块正文\ufffd内容。', box=(40, 160, 300, 200)),
    ]
    low_characters = [
        {'index': 0, 'text': '坏', 'confidence': 0.42, 'box': [40, 240, 60, 260]},
        {'index': 1, 'text': '好', 'confidence': 0.97, 'box': [60, 240, 80, 260]},
    ]
    lines = [
        line('p1-l1', 'p1-b1', (40, 220, 300, 240), ['low_confidence'], confidence=0.55),
        line('p1-l2', 'p1-b1', (40, 240, 300, 260), ['low_character'], characters=low_characters),
        line('p1-l3', 'p1-b2', (40, 280, 300, 300), ['digit_conflict']),
        line('p1-l4', 'p1-b2', (40, 300, 300, 320), ['unit_conflict']),
        line('p1-l5', 'p1-b1', (40, 320, 300, 340), ['high_confidence_diff']),
        line('p1-l6', 'p1-b1', (40, 340, 300, 360), ['suspicious_candidate']),
        line('p1-l7', 'p1-b2', (40, 360, 300, 380), ['unmatched']),
        line('p1-l8', 'p1-b1', (40, 380, 300, 400), ['auto_corrected']),
        line('p1-l9', None, (40, 400, 300, 420), ['weak_detection']),
        line('p1-l10', 'p1-b2', (40, 420, 300, 440), ['suspicious']),
        line('p1-l11', 'p1-b1', (40, 440, 300, 460),
             ['low_character', 'low_confidence', 'digit_conflict'], confidence=0.55,
             characters=[{'index': 2, 'text': '差', 'confidence': 0.5, 'box': None}]),
    ]
    page = {'schema': 2, 'page': 1, 'blocks': blocks, 'lines': lines, 'inline': {},
            'geometry': {'width': 400, 'height': 600, 'rotation': 0, 'units': 'display-1000'},
            'warnings': []}
    event = {
        'page': 1, 'requested': 'hybrid', 'engine': 'rapidocr', 'attempted': True,
        'fallback': True, 'hybrid_outcome': 'fallback', 'reason': '专用模型无响应',
        'lines': 11, 'low_confidence': 2, 'min_confidence': 0.55, 'suspicious': 1,
        'uncertain': 2, 'specialist': 'deepseek-ocr-2',
        'uncertain_items': [
            {'kind': 'digit_conflict', 'index': 2, 'box': [40, 280, 300, 300], 'confidence': 0.9},
            {'kind': 'unreliable_alignment', 'index': None, 'box': None, 'confidence': None},
        ],
    }
    report = modern_report(1, ocr_details=[event],
                           ocr_summary={'engine': 'hybrid', 'fallback': True, 'attempted': 1,
                                        'used': {'rapidocr': 1}, 'fallback_pages': [1],
                                        'cached_pages': [], 'low_confidence_pages': [1],
                                        'suspicious_pages': [1], 'upgraded_pages': [],
                                        'uncertain_pages': [1], 'hybrid': None})
    write_book(home, pages=1, report=report, semantic={1: page}, draft=draft())

    client = make_client(home)
    response = client.get(BASE + '/quality')
    assert response.status_code == 200, response.text
    data = response.json()
    items = data['items']

    # 每个有标记的识别行单独成项，带可定位信息与待复核状态。
    line_items = {item['line_id']: item for item in items if item.get('line_id')}
    assert set(line_items) == {f'p1-l{i}' for i in range(1, 12)}
    for line_id, item in line_items.items():
        assert item['page'] == 1 and item['review_status'] == 'pending'
        assert item['evidence']['box'] is not None
        assert isinstance(item['evidence']['flags'], list)
    assert line_items['p1-l9']['block_id'] is None
    assert line_items['p1-l9']['evidence']['box'] == [40.0, 400.0, 300.0, 420.0]
    assert line_items['p1-l2']['evidence']['low_character_indices'] == [0]
    assert line_items['p1-l2']['evidence']['low_characters'] == [
        {'index': 0, 'confidence': 0.42, 'box': [40.0, 240.0, 60.0, 260.0]}]
    # 同一行多个标记时标题优先展示冲突，evidence 保留全部标记。
    combined = line_items['p1-l11']
    assert combined['title'] == '混合识别数字冲突'
    assert set(combined['evidence']['flags']) == {'low_character', 'low_confidence', 'digit_conflict'}
    assert combined['evidence']['low_character_indices'] == [2]

    # 已按行列出的低分/异常/不确定项不再混入页级摘要；无框不确定项与回退风险仍保留。
    assert find(data, page=1, title='OCR 置信度偏低') == []
    garbled = find(data, page=1, category='garbled')
    assert len(garbled) == 1 and garbled[0]['line_id'] == 'p1-l10'
    digit = find(data, page=1, title='混合识别数字冲突')
    assert all(item.get('line_id') for item in digit)
    alignment = find(data, page=1, title='混合识别对齐不可靠', block_id=None)
    assert len(alignment) == 1 and alignment[0].get('line_id') is None
    assert alignment[0]['evidence']['count'] == 1
    assert alignment[0]['evidence']['items'][0]['box'] is None
    fallback = find(data, page=1, category='fallback')
    assert len(fallback) == 1 and '专用模型无响应' in fallback[0]['reason']

    # 不泄露完整原文、候选文字或稠密字符框。
    body = json.dumps(data, ensure_ascii=False)
    markdown = client.get(BASE + '/quality/report?format=md').text
    assert RAW_TEXT not in body and RAW_TEXT not in markdown
    assert CANDIDATE_TEXT not in body and CANDIDATE_TEXT not in markdown
    assert '坏' not in body and '坏' not in markdown
    for item in items:
        evidence = item.get('evidence', {})
        assert 'text' not in evidence and 'characters' not in evidence
        assert 'candidate' not in evidence and 'original_text' not in evidence


def test_line_reviews_are_distinct_from_page_review_and_rendered_in_markdown(tmp_path):
    home = make_home(tmp_path)
    blocks = [blk('p1-b1', text='第一页正文。', box=(40, 100, 300, 140))]
    lines = [line(f'p1-l{i}', 'p1-b1', (40, 120 + i * 20, 300, 140 + i * 20),
                  ['low_confidence'], confidence=0.6) for i in range(1, 5)]
    page = {'schema': 2, 'page': 1, 'blocks': blocks, 'lines': lines, 'inline': {},
            'geometry': {'width': 400, 'height': 600, 'rotation': 0, 'units': 'display-1000'},
            'warnings': []}
    event = {'page': 1, 'requested': 'rapidocr', 'engine': 'rapidocr', 'attempted': True,
             'fallback': False, 'lines': 4, 'low_confidence': 4, 'min_confidence': 0.6,
             'suspicious': 0}
    report = modern_report(1, ocr_details=[event])
    book_draft = draft(revision=3, reviewed_pages=[1], line_reviews={
        '1': {'p1-l1': 'confirmed', 'p1-l2': 'corrected', 'p1-l3': 'ignored'},
    })
    write_book(home, pages=1, report=report, semantic={1: page}, draft=book_draft)

    client = make_client(home)
    data = client.get(BASE + '/quality').json()
    statuses = {item['line_id']: item['review_status']
                for item in data['items'] if item.get('line_id')}
    assert statuses == {'p1-l1': 'confirmed', 'p1-l2': 'corrected',
                        'p1-l3': 'ignored', 'p1-l4': 'pending'}
    assert data['reviewed_pages'] == [1]
    assert data['summary']['reviewed_pages'] == 1
    # 整页已核对不会把待复核行当成已处理。
    pending = find(data, line_id='p1-l4')[0]
    assert pending['review_status'] == 'pending'

    markdown = client.get(BASE + '/quality/report?format=md').text
    assert '### 第 1 页（已核对）' in markdown
    assert '识别行 `p1-l1`（已确认）' in markdown
    assert '识别行 `p1-l2`（已修正）' in markdown
    assert '识别行 `p1-l3`（已忽略）' in markdown
    assert '识别行 `p1-l4`（待复核）' in markdown
    assert '识别行异常：4 行（待复核 1 行，已处理 3 行）' in markdown
    assert RAW_TEXT not in markdown and CANDIDATE_TEXT not in markdown


def test_old_uncertain_total_and_items_are_not_truncated_or_guessed(tmp_path):
    home = make_home(tmp_path)
    semantic = {
        1: [blk('p1-b1', text='第一页正文。')],
        2: [blk('p2-b1', text='第二页正文。', box=(40, 100, 300, 140))],
    }
    events = [
        {'page': 1, 'requested': 'hybrid', 'engine': 'rapidocr', 'attempted': True,
         'fallback': False, 'lines': 20, 'low_confidence': 0, 'min_confidence': 0.9,
         'suspicious': 0, 'hybrid_outcome': 'reviewed', 'specialist': 'deepseek-ocr-2',
         'uncertain': 25,
         'uncertain_items': [
             {'kind': 'digit_conflict', 'index': i, 'box': [10, 10 + i, 100, 20 + i],
              'confidence': 0.6} for i in range(20)
         ]},
        {'page': 2, 'requested': 'hybrid', 'engine': 'rapidocr', 'attempted': True,
         'fallback': False, 'lines': 2, 'low_confidence': 0, 'min_confidence': 0.9,
         'suspicious': 0, 'hybrid_outcome': 'reviewed', 'specialist': 'deepseek-ocr-2',
         'uncertain': 2,
         'uncertain_items': [
             {'kind': 'unit_conflict', 'index': 0, 'box': [10, 10, 100, 20], 'confidence': 0.7},
             {'kind': 'unmatched', 'index': None, 'box': None, 'confidence': None},
         ]},
    ]
    report = modern_report(2, ocr_details=events)
    write_book(home, pages=2, report=report, semantic=semantic, draft=draft())

    data = make_client(home).get(BASE + '/quality').json()
    digit = find(data, page=1, title='混合识别数字冲突')
    assert len(digit) == 1 and digit[0]['block_id'] is None
    assert digit[0]['evidence']['count'] == 20
    assert len(digit[0]['evidence']['items']) == 20
    assert digit[0]['evidence']['total'] == 25 and digit[0]['evidence']['listed'] == 20
    unlisted = find(data, page=1, title='混合识别结果不确定')
    assert len(unlisted) == 1
    assert unlisted[0]['evidence']['count'] == 5
    assert unlisted[0]['evidence']['total'] == 25
    assert unlisted[0]['evidence']['listed'] == 20
    assert unlisted[0]['evidence']['unlisted'] == 5
    assert '25' in unlisted[0]['reason'] and '20' in unlisted[0]['reason']
    assert '5' in unlisted[0]['reason']
    counts = sum(item['evidence']['count'] for item in data['items']
                 if item['page'] == 1 and item['category'] == 'confidence')
    assert counts == 25
    # 事件中的单位冲突与未匹配 kind 也对应展示。
    assert len(find(data, page=2, title='混合识别单位冲突')) == 1
    assert len(find(data, page=2, title='混合识别对齐不可靠')) == 1


def test_weak_detection_does_not_offset_general_low_confidence_summary(tmp_path):
    home = make_home(tmp_path)
    page = {
        'schema': 2, 'page': 1,
        'blocks': [blk('p1-b1', text='正文内容。', box=(40, 100, 300, 140))],
        'lines': [
            line('p1-l1', 'p1-b1', (40, 160, 300, 180), ['weak_detection', 'low_confidence'],
                 confidence=0.37),
            line('p1-l2', 'p1-b1', (40, 200, 300, 220), [], confidence=0.96),
        ],
        'inline': {}, 'geometry': {'width': 400, 'height': 600, 'rotation': 0,
                                  'units': 'display-1000'}, 'warnings': [],
    }
    event = {'page': 1, 'requested': 'hybrid', 'engine': 'rapidocr', 'attempted': True,
             'fallback': False, 'lines': 1, 'low_confidence': 1, 'min_confidence': 0.6,
             'suspicious': 0}
    report = modern_report(1, ocr_details=[event])
    write_book(home, pages=1, report=report, semantic={1: page}, draft=draft())

    data = make_client(home).get(BASE + '/quality').json()
    weak = find(data, line_id='p1-l1')[0]
    assert weak['review_status'] == 'pending'
    assert set(weak['evidence']['flags']) == {'weak_detection', 'low_confidence'}
    # 弱检行不抵扣 OCR 事件中的一般低分行汇总。
    summary = find(data, page=1, title='OCR 置信度偏低')
    assert len(summary) == 1
    assert summary[0]['evidence']['low_confidence'] == 1


def test_semantic_loader_keeps_only_compact_line_summaries(tmp_path, monkeypatch):
    home = make_home(tmp_path)
    characters = [
        {'index': 0, 'text': '原', 'confidence': 0.99, 'box': [40, 100, 60, 120]},
        {'index': 1, 'text': '文', 'confidence': 0.4, 'box': [60, 100, 80, 120]},
    ]
    page = {
        'schema': 2, 'page': 1,
        'blocks': [blk('p1-b1', text='正文内容。', box=(40, 100, 300, 140))],
        'lines': [line('p1-l1', 'p1-b1', (40, 100, 300, 120), ['low_character'],
                       characters=characters)],
        'inline': {}, 'geometry': {'width': 400, 'height': 600, 'rotation': 0,
                                  'units': 'display-1000'}, 'warnings': [],
    }
    report = modern_report(1, ocr_details=[
        {'page': 1, 'requested': 'rapidocr', 'engine': 'rapidocr', 'attempted': True,
         'fallback': False, 'lines': 1, 'low_confidence': 0, 'min_confidence': 0.9,
         'suspicious': 0},
    ])
    write_book(home, pages=1, report=report, semantic={1: page}, draft=draft())

    captured = {}
    original = quality_module.build_report

    def capture(total, report_data, draft_data, semantic, missing_semantic):
        captured['semantic'] = semantic
        return original(total, report_data, draft_data, semantic, missing_semantic)

    monkeypatch.setattr(quality_module, 'build_report', capture)
    response = make_client(home).get(BASE + '/quality')
    assert response.status_code == 200, response.text
    stored = captured['semantic'][1]['lines'][0]
    assert set(stored) == {'id', 'box', 'block_id', 'flags', 'confidence', 'engine',
                           'low_characters', 'has_candidate', 'order'}
    assert 'characters' not in stored
    assert stored['low_characters'] == [{'index': 1, 'confidence': 0.4,
                                         'box': [60.0, 100.0, 80.0, 120.0]}]
    assert '在原' not in json.dumps(captured['semantic'], ensure_ascii=False)
    assert RAW_TEXT not in json.dumps(captured['semantic'], ensure_ascii=False)
    assert CANDIDATE_TEXT not in json.dumps(captured['semantic'], ensure_ascii=False)
    # 原始页面快照仍完整保存字符证据，只是质量检查内存中仅留摘要。
    raw = (home / 'jobs' / IDENT / 'output' / 'semantic' / '1.json').read_text('utf-8')
    assert '"characters"' in raw and RAW_TEXT in raw


def test_table_structure_hint_checks_current_draft_and_guides_editor(tmp_path):
    home = make_home(tmp_path)
    table = blk('p1-b1', kind='table', text='', box=(40, 100, 300, 300))
    page = {'schema': 2, 'page': 1, 'blocks': [table], 'lines': [], 'inline': {},
            'geometry': {'width': 400, 'height': 600, 'rotation': 0, 'units': 'display-1000'},
            'warnings': []}
    report = modern_report(1)
    write_book(home, pages=1, report=report, semantic={1: page}, draft=draft())
    client = make_client(home)
    data = client.get(BASE + '/quality').json()
    unstructured = find(data, page=1, category='table')
    assert len(unstructured) == 1
    assert '编辑表格' in unstructured[0]['reason']
    assert unstructured[0]['evidence']['draft_structured'] is False

    structured = dict(
        table,
        rows=[[{'text': '甲', 'rowspan': 1, 'colspan': 1}],
              [{'text': '乙', 'rowspan': 1, 'colspan': 1}]],
        grid={'x': [0, 500, 1000], 'y': [0, 500, 1000], 'header_rows': 0},
    )
    write_book(home, pages=1, report=report, semantic={1: page},
               draft=draft(revision=2, changes={'1': [structured]}))
    updated = make_client(home).get(BASE + '/quality').json()
    fixed = find(updated, page=1, category='table')
    assert len(fixed) == 1
    assert fixed[0]['evidence']['draft_structured'] is True
    assert '已生成表格结构' in fixed[0]['reason']
    assert '无法逐格' not in fixed[0]['reason']


def test_revision_reuses_compact_evidence_and_preserves_original_line_numbers(tmp_path, monkeypatch):
    home = make_home(tmp_path)
    page = {'blocks': [blk('p1-b1')], 'lines': [line('p1-l1'), line('p1-l2', flags=['low_character'])]}
    folder = write_book(home, pages=1, report=modern_report(1), semantic={1: page}, draft=draft())
    client = make_client(home)
    before = client.get(BASE + '/quality').json()
    assert find(before, line_id='p1-l2')[0]['line_index'] == 2
    path = folder / 'proof' / 'draft.json'
    path.write_text(json.dumps(draft(revision=20, line_reviews={'1': {'p1-l2': 'confirmed'}})), 'utf-8')
    original = type(path).read_bytes

    def read_bytes(file):
        assert file.parent.name != 'semantic'
        return original(file)

    with monkeypatch.context() as patch:
        patch.setattr(type(path), 'read_bytes', read_bytes)
        after = client.get(BASE + '/quality').json()
    assert find(after, line_id='p1-l2')[0]['review_status'] == 'confirmed'
    page['lines'].append(line('p1-l3', flags=['digit_conflict']))
    (folder / 'output' / 'semantic' / '1.json').write_text(json.dumps(page), 'utf-8')
    assert find(client.get(BASE + '/quality').json(), line_id='p1-l3')


def test_low_character_threshold_comes_from_document_constant(tmp_path, monkeypatch):
    home = make_home(tmp_path)
    page = {
        'schema': 2, 'page': 1,
        'blocks': [blk('p1-b1', text='正文内容。')],
        'lines': [line('p1-l1', 'p1-b1', (40, 100, 300, 120), ['low_character'],
                       characters=[{'index': 0, 'text': '字', 'confidence': 0.7,
                                   'box': [40, 100, 60, 120]}])],
        'inline': {}, 'geometry': {'width': 400, 'height': 600, 'rotation': 0,
                                  'units': 'display-1000'}, 'warnings': [],
    }
    report = modern_report(1, ocr_details=[
        {'page': 1, 'requested': 'rapidocr', 'engine': 'rapidocr', 'attempted': True,
         'fallback': False, 'lines': 1, 'low_confidence': 0, 'min_confidence': 0.9,
         'suspicious': 0},
    ])
    write_book(home, pages=1, report=report, semantic={1: page}, draft=draft())
    # 收紧 document 的字符阈值后，0.7 的字符不应再计入低分字符。
    monkeypatch.setattr(quality_module.document, 'CHARACTER_THRESHOLD', 0.6)
    item = find(make_client(home).get(BASE + '/quality').json(), line_id='p1-l1')[0]
    assert item['evidence']['low_character_indices'] == []
    assert item['evidence']['character_threshold'] == 0.6
    # 放宽阈值后压缩逻辑使用 document 的当前配置。
    monkeypatch.setattr(quality_module.document, 'CHARACTER_THRESHOLD', 0.8)
    summary = quality_module._compact_line({
        'id': 'p1-l1', 'box': [40, 100, 300, 120], 'flags': ['low_character'],
        'characters': [{'index': 0, 'text': '字', 'confidence': 0.7,
                        'box': [40, 100, 60, 120]}],
    })
    assert summary['low_characters'] == [{'index': 0, 'confidence': 0.7,
                                          'box': [40.0, 100.0, 60.0, 120.0]}]
