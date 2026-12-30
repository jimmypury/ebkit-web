"""全书质量检查：合成转换报告、语义页与校订稿，核对计数、去重、旧任务兼容与下载。"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

pytest.importorskip('fastapi')
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ebkit.web.jobs import Jobs
from ebkit.web.proof_store import ProofStore
from ebkit.web.quality import CATEGORY_ORDER, mount_quality

ROOT = '/api/jobs/{ident}/proof'
IDENT = 'a' * 32
BASE = f'/api/jobs/{IDENT}/proof'


def blk(ident, kind='paragraph', text='', box=(40, 100, 500, 140), **extra):
    block = {'id': ident, 'kind': kind, 'text': text, 'box': list(box), 'level': 1,
             'excluded': False, 'break_before': False, 'source': extra.pop('source', 'pdf'),
             'confidence': extra.pop('confidence', None)}
    block.update(extra)
    return block


def make_home(tmp_path):
    home = tmp_path / 'home'
    (home / 'jobs').mkdir(parents=True, exist_ok=True)
    return home


def write_book(home, *, pages, report, semantic, draft=None, ident=IDENT, name='测试书.pdf', status='done'):
    folder = home / 'jobs' / ident
    if folder.exists():
        shutil.rmtree(folder)
    (folder / 'output' / 'semantic').mkdir(parents=True)
    (folder / 'proof').mkdir(parents=True)
    summary = {'pages': pages, 'ocr_pages': 0, 'bookmarks': 1, 'warnings': [], 'vision_calls': 0,
               'decision_calls': 0, 'outline_source': '已有书签', 'text_pages': pages}
    job = {'id': ident, 'name': name, 'status': status, 'stage': '转换完成' if status == 'done' else '处理中',
           'progress': 100, 'report': summary, 'created_at': '2026-01-01T00:00:00+00:00'}
    (folder / 'job.json').write_text(json.dumps(job, ensure_ascii=False), 'utf-8')
    (folder / 'output' / 'report.json').write_text(json.dumps(report, ensure_ascii=False), 'utf-8')
    for page, blocks in semantic.items():
        if blocks is None:
            continue
        payload = {'schema': 1, 'page': page, 'blocks': blocks, 'inline': {}, 'warnings': []}
        (folder / 'output' / 'semantic' / f'{page}.json').write_text(json.dumps(payload, ensure_ascii=False), 'utf-8')
    if draft is not None:
        write_draft(home, draft, ident=ident)
    return folder


def write_draft(home, draft, *, ident=IDENT):
    folder = home / 'jobs' / ident / 'proof'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'draft.json').write_text(json.dumps(draft, ensure_ascii=False), 'utf-8')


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
        folder = jobs.root / ident
        if folder.resolve() != folder or (folder / 'output').resolve() != folder / 'output':
            raise HTTPException(404, '无效的任务目录')
        return ProofStore(folder, job)

    mount_quality(app, ROOT, jobs, store, lambda request: None)
    return TestClient(app), jobs


def base_report(pages, **overrides):
    report = {
        'pages': pages, 'title': '测试书', 'author': '', 'outline': [[1, '第一章', 1]],
        'outline_source': '已有书签', 'bookmarks': 1, 'warnings': [],
        'text_pages': pages, 'ocr_pages': 0, 'ocr_page_numbers': [], 'vision_calls': 0,
        'decision_calls': 0, 'vision_attempted_pages': [], 'vision_page_numbers': [],
        'pages_without_text': [], 'layout_engine': 'rules', 'layout_model_pages': 0,
        'layout_pages': [], 'epub_layout': {}, 'epub_regions': [], 'margin_items': [],
        'semantic_blocks': {}, 'models': {},
    }
    report.update(overrides)
    return report


def modern_report(pages, **overrides):
    report = base_report(pages, **{
        'ocr_summary': {'engine': 'rapidocr', 'fallback': True, 'attempted': 0, 'used': {},
                        'fallback_pages': [], 'cached_pages': [], 'low_confidence_pages': [],
                        'suspicious_pages': [], 'upgraded_pages': [], 'uncertain_pages': [], 'hybrid': None},
        'ocr_details': [],
        'coverage_pages': [{'page': n, 'code': 'complete', 'reason': '可见正文已由原文字层覆盖',
                            'supplement': False, 'scan': False, 'added': 0, 'unresolved': False,
                            'garbled': False} for n in range(1, pages + 1)],
        'formula_summary': {'total': 0, 'mathml': 0, 'review_pages': [], 'statuses': {}},
        'formulas': [],
    })
    report.update(overrides)
    return report


def main_book(home):
    semantic = {
        1: [blk('p1-b1', text='清晨的河面很平静，适合观察水流。')],
        2: [
            blk('p2-b1', text='第一章 河流', box=(40, 20, 300, 40), source='header', excluded=True,
                margin={'role': 'header', 'side': 'top', 'reason': '奇偶页交替复现', 'hits': 1,
                        'printed': None, 'system': None, 'label': None}),
            blk('p2-b2', text='河\ufffd流', box=(40, 120, 500, 160), confidence=0.62),
            blk('p2-b3', text='重复出现的段落内容需要检查是否重复识别', box=(40, 180, 500, 220)),
            blk('p2-b4', text='重复出现的段落内容需要检查是否重复识别', box=(40, 240, 500, 280)),
            blk('p2-b5', kind='formula', text='', box=(40, 320, 500, 400), source='combined'),
        ],
        3: [
            blk('p3-b1', text='第三页正文', box=(40, 80, 500, 110)),
            blk('p3-b2', kind='formula', text='', box=(40, 120, 500, 200), source='combined'),
            blk('p3-b3', kind='table', text='', box=(40, 240, 500, 320), source='combined'),
            blk('p3-b4', kind='figure', text='', box=(40, 360, 500, 460), source='combined', confidence=0.52),
        ],
        4: [
            blk('p4-b1', text='顺序检查第一段', box=(40, 300, 600, 340)),
            blk('p4-b2', text='顺序检查第二段', box=(40, 200, 600, 240)),
            blk('p4-b3', text='区域重叠第一段内容', box=(40, 420, 600, 470)),
            blk('p4-b4', text='区域重叠第二段内容', box=(50, 425, 590, 465)),
            blk('p4-b5', text='', box=(40, 500, 600, 540)),
        ],
        6: [blk('p6-b1', text='第六页正文'), blk('p6-b2', text='第六页第二段', box=(40, 160, 500, 200))],
    }
    details = [
        {'page': 1, 'requested': 'hybrid', 'engine': 'rapidocr', 'attempted': True, 'fallback': False,
         'matched_lines': 0, 'lines': 4, 'low_confidence': 0, 'min_confidence': 0.95, 'suspicious': 0,
         'hybrid_outcome': 'skipped', 'reason': '高置信度，无需升级'},
        {'page': 2, 'requested': 'hybrid', 'engine': 'deepseek-ocr-2', 'attempted': True, 'fallback': False,
         'matched_lines': 3, 'anchor_lines': 4, 'lines': 4, 'low_confidence': 2, 'min_confidence': 0.55,
         'suspicious': 1, 'hybrid_outcome': 'upgraded', 'specialist': 'deepseek-ocr-2', 'upgraded': True,
         'upgrade_reasons': ['low_confidence', 'suspicious'], 'uncertain': 3,
         'uncertain_items': [
             {'kind': 'digit_conflict', 'index': 1, 'box': [10, 10, 100, 20], 'confidence': 0.6},
             {'kind': 'digit_conflict', 'index': 2, 'box': [10, 30, 100, 40], 'confidence': 0.65},
             {'kind': 'high_confidence_diff', 'index': 0, 'box': None, 'confidence': 0.9},
         ],
         'reason': '低置信度行升级专用模型，部分差异保守保留'},
        {'page': 3, 'requested': 'remote', 'engine': 'rapidocr', 'attempted': False, 'fallback': True,
         'matched_lines': 0, 'lines': 5, 'low_confidence': 0, 'min_confidence': None, 'suspicious': 0,
         'reason': '先前请求失败，本书后续页跳过该引擎'},
        {'page': 4, 'requested': 'rapidocr', 'engine': 'none', 'attempted': True, 'fallback': False,
         'lines': 0, 'low_confidence': 0, 'min_confidence': None, 'suspicious': 0, 'reason': '未返回可用文字'},
        {'page': 5, 'requested': 'hybrid', 'engine': 'rapidocr', 'attempted': True, 'fallback': False,
         'lines': 3, 'low_confidence': 0, 'min_confidence': 0.9, 'suspicious': 0,
         'hybrid_outcome': 'no_specialist', 'specialist': None, 'upgraded': False,
         'upgrade_reasons': [], 'uncertain': 0, 'reason': '本机未安装可用的专用模型，使用基础 OCR 结果'},
        {'page': 6, 'requested': 'hybrid', 'engine': 'rapidocr', 'attempted': True, 'fallback': False,
         'lines': 3, 'low_confidence': 1, 'min_confidence': 0.72, 'suspicious': 0,
         'hybrid_outcome': 'reviewed', 'specialist': 'deepseek-ocr-2', 'upgraded': False,
         'upgrade_reasons': ['low_confidence'], 'uncertain': 1,
         'uncertain_items': [{'kind': 'unreliable_alignment', 'index': None, 'box': None, 'confidence': None}],
         'reason': '专用模型结果与行框对齐不可靠，保守保留基础结果'},
    ]
    coverage = [
        {'page': 1, 'code': 'native', 'reason': '纯原生页，保留原文字层', 'supplement': False, 'scan': False,
         'added': 0, 'unresolved': False, 'garbled': False},
        {'page': 2, 'code': 'partial', 'reason': '正文文字层不完整，2 行可见正文未被文字层覆盖',
         'supplement': True, 'scan': True, 'added': 2, 'unresolved': False, 'garbled': False},
        {'page': 3, 'code': 'complete', 'reason': '可见正文已由原文字层覆盖', 'supplement': False, 'scan': True,
         'added': 0, 'unresolved': False, 'garbled': False},
        {'page': 4, 'code': 'partial', 'reason': '正文文字层不完整，1 行可见正文未被文字层覆盖',
         'supplement': True, 'scan': True, 'added': 0, 'unresolved': True, 'garbled': False},
        {'page': 5, 'code': 'image_only', 'reason': '页面图像中未检测到正文文字', 'supplement': False, 'scan': True,
         'added': 0, 'unresolved': False, 'garbled': False},
        {'page': 6, 'code': 'complete', 'reason': '可见正文已由原文字层覆盖', 'supplement': False, 'scan': True,
         'added': 0, 'unresolved': False, 'garbled': False},
    ]
    formulas = [
        {'id': 'p0002-formula-0001', 'page': 2, 'block': 4, 'inline': False, 'status': 'review',
         'mode': 'auto', 'score': 0.6, 'reason': '回验或模型置信度不足，默认保留原图，请人工核对',
         'epub': 'image', 'latex': 'x^2', 'mathml': None},
        {'id': 'p0003-formula-0001', 'page': 3, 'block': 2, 'inline': False, 'status': 'failed',
         'mode': 'auto', 'score': None, 'reason': '本地公式模型无法识别该区域，请检查选框或手动输入',
         'epub': 'image'},
        {'id': 'p0004-formula-0001', 'page': 4, 'block': 5, 'inline': False, 'status': 'verified',
         'mode': 'auto', 'score': 0.95, 'reason': '重绘与原图相近', 'epub': 'mathml'},
    ]
    report = modern_report(
        6,
        title='河流质量测试',
        outline=[[1, '第一章 河流', 1], [1, '第二章 检查', 2], [1, '第三章 结尾', 6]], bookmarks=3,
        warnings=[
            '第 2 页原有文字疑似乱码，PDF 中仍可能保留原乱码。',
            '有 1 页公式需要复核，未通过的表达式已保留原图。',
            '公式的视觉回验不能保证数学等价，使用前请对照原页。',
            '1 页疑似正文覆盖不全且未能补字，请在质量检查中核对。',
        ],
        ocr_summary={
            'engine': 'hybrid', 'fallback': True, 'attempted': 1,
            'used': {'rapidocr': 5, 'deepseek-ocr-2': 1}, 'fallback_pages': [3], 'cached_pages': [],
            'low_confidence_pages': [2, 6], 'suspicious_pages': [2], 'upgraded_pages': [2],
            'uncertain_pages': [2, 6],
            'hybrid': {'policy': 1, 'specialist': 'deepseek-ocr-2', 'upgraded_pages': [2],
                       'reviewed_pages': [6], 'skipped_pages': [1], 'no_specialist_pages': [5],
                       'disabled_pages': [], 'fallback_pages': [3], 'low_confidence_pages': [2, 6],
                       'suspicious_pages': [2], 'uncertain_pages': [2, 6]},
        },
        ocr_details=details,
        coverage_pages=coverage,
        formulas=formulas,
        formula_summary={'total': 3, 'mathml': 1, 'review_pages': [2, 3],
                         'statuses': {'review': 1, 'failed': 1, 'verified': 1}},
        layout_pages=[{'page': n, 'text_regions': 1, 'input_lines': 2, 'margins': 0, 'paragraphs': 1}
                      for n in range(1, 7)],
        layout_engine='pp-doclayout-v3', layout_model_pages=6,
        margin_items=[{'page': 2, 'role': 'header', 'side': 'top', 'reason': '奇偶页交替复现', 'hits': 1,
                       'printed': None, 'system': None, 'label': None,
                       'box': [40.0, 20.0, 300.0, 40.0], 'kind': 'paragraph', 'confidence': None}],
        epub_regions=[{'page': 5, 'kind': 'figure', 'box': [40.0, 200.0, 500.0, 400.0],
                       'format': 'image', 'source': 'combined', 'confidence': 0.58}],
        ocr_pages=3, ocr_page_numbers=[2, 4, 5], text_pages=5, vision_calls=1,
        semantic_blocks={'paragraph': 10, 'formula': 2, 'table': 1, 'figure': 1},
    )
    draft = {
        'title': '河流质量测试', 'author': '', 'revision': 7,
        'toc': [[1, '第一章 河流', 1], [1, '第二章 检查', 2], [1, '第三章 结尾', 6]],
        'changes': {}, 'reviewed_pages': [2, 3],
    }
    write_book(home, pages=6, report=report, semantic=semantic, draft=draft, name='河流质量测试.pdf')
    return semantic, report, draft


def find(data, **fields):
    return [item for item in data['items'] if all(item.get(key) == value for key, value in fields.items())]


def test_report_aggregates_dedupes_and_maps_blocks(tmp_path):
    home = make_home(tmp_path)
    main_book(home)
    client, _jobs = make_client(home)
    response = client.get(BASE + '/quality')
    assert response.status_code == 200, response.text
    data = response.json()

    assert data['revision'] == 7 and data['total_pages'] == 6
    assert data['title'] == '河流质量测试'
    assert data['reviewed_pages'] == [2, 3]
    assert data['unknown_pages'] == [5]
    assert [u['scope'] for u in data['unknowns']] == ['semantic']
    assert data['unknowns'][0]['pages'] == [5]
    assert data['summary'] == {
        'items': 19, 'anomaly_pages': 5, 'reviewed_pages': 2, 'unreviewed_pages': 4,
        'reviewed_anomaly_pages': 2, 'unreviewed_anomaly_pages': 3,
        'clean_pages': 1, 'clean_reviewed_pages': 0, 'clean_unreviewed_pages': 1,
        'unknown_pages': 1, 'verified_pages': 5,
    }
    assert data['severity_counts'] == {'high': 2, 'medium': 13, 'low': 4}
    assert [c['key'] for c in data['categories']] == list(CATEGORY_ORDER)
    counts = {c['key']: (c['items'], c['pages']) for c in data['categories']}
    assert counts == {
        'missing': (2, 1), 'garbled': (1, 1), 'confidence': (6, 2), 'fallback': (1, 1),
        'duplicate': (2, 2), 'order': (1, 1), 'formula': (2, 2), 'table': (1, 1),
        'figure': (2, 2), 'margin': (1, 1), 'outline': (0, 0), 'layout': (0, 0),
    }
    items = data['items']
    assert [item['page'] for item in items] == sorted(item['page'] for item in items)
    assert len({item['id'] for item in items}) == len(items)
    for item in items:
        assert item['reason'] and item['title'] and item['category_label'] and item['severity_label']
        assert item['block_id'] is None or isinstance(item['block_id'], str)
        if item['block_id']:
            assert item['block_id'].startswith(f"p{item['page']}-b")

    # 块级乱码项：原始识别与草稿均含 U+FFFD。
    garble = find(data, page=2, category='garbled')[0]
    assert garble['block_id'] == 'p2-b2' and garble['severity'] == 'high'
    assert garble['block_index'] == 2
    assert '原始识别结果与当前草稿均包含' in garble['reason']
    assert garble['evidence']['chars'] == ['U+FFFD']
    # 警告与 OCR suspicious 与块级乱码同页，不重复生成页级乱码项。
    assert len(find(data, page=2, category='garbled')) == 1

    # 公式记录 block 序号按“非页边块”映射到语义块 id（页眉占用了 p2-b1）。
    review = find(data, page=2, category='formula')[0]
    assert review['block_id'] == 'p2-b5' and review['title'] == '公式需人工核对'
    assert review['block_index'] == 5
    assert '回验或模型置信度不足' in review['reason']
    assert review['evidence']['status'] == 'review'
    failed = find(data, page=3, category='formula')[0]
    assert failed['block_id'] == 'p3-b2' and failed['title'] == '公式识别或回验失败'
    assert '本地公式模型无法识别该区域' in failed['reason']

    # 识别回退：先前失败后的跳过说明不重复追加“原因”，且不产生第二条。
    fallback = find(data, page=3, category='fallback')
    assert len(fallback) == 1
    assert '远程多模态 LLM' in fallback[0]['reason'] and 'RapidOCR' in fallback[0]['reason']
    assert fallback[0]['reason'].count('本书先前') == 1 and '跳过该引擎' in fallback[0]['reason']
    assert '原因：' not in fallback[0]['reason']
    # 第 4 页的覆盖未补全与 OCR engine=none 合并为同一页级缺失项。
    missing_page = find(data, page=4, category='missing', block_id=None)
    assert len(missing_page) == 1 and missing_page[0]['severity'] == 'high'
    assert '扫描正文覆盖检查' in missing_page[0]['reason']
    assert '补字后可能仍有内容未能识别' in missing_page[0]['reason']
    assert '未补入文字' not in missing_page[0]['reason']
    assert 'OCR 未识别到文字' in missing_page[0]['reason']
    assert '未返回可用文字' in missing_page[0]['reason']
    assert 'coverage' in missing_page[0]['source'] and 'ocr' in missing_page[0]['source']
    empty = find(data, page=4, category='missing', block_id='p4-b5')
    assert len(empty) == 1 and empty[0]['severity'] == 'medium'

    # 低置信度：块置信度与 OCR 事件、混合识别不确定项分开。
    block_conf = find(data, page=2, category='confidence', block_id='p2-b2')[0]
    assert '0.62' in block_conf['reason'] and block_conf['evidence']['confidence'] == 0.62
    ocr_conf = find(data, page=2, category='confidence', block_id=None, title='OCR 置信度偏低')[0]
    assert '2 行' in ocr_conf['reason'] and '0.55' in ocr_conf['reason']
    digit = find(data, page=2, category='confidence', title='混合识别数字冲突')[0]
    assert '2 处' in digit['reason'] and digit['evidence']['count'] == 2
    assert len(digit['evidence']['items']) == 2
    assert digit['evidence']['items'][0]['box'] == [10.0, 10.0, 100.0, 20.0]
    high_diff = find(data, page=2, category='confidence', title='混合识别保留基础文字')[0]
    assert '1 处' in high_diff['reason']
    alignment = find(data, page=6, category='confidence', title='混合识别对齐不可靠')[0]
    assert alignment['severity'] == 'low' and '1 处' in alignment['reason']
    # 第 6 页低置信度 OCR 与不确定项各一条。
    assert len(find(data, page=6, category='confidence')) == 2

    # 页边：仅出现 1 次的页眉判定给出中等风险提示。
    margin = find(data, page=2, category='margin')[0]
    assert margin['block_id'] == 'p2-b1' and '仅出现 1 次' in margin['reason']
    assert margin['evidence']['role'] == 'header'

    # 重复、重叠、顺序与空块都定位到当前草稿块。
    repeat = find(data, page=2, category='duplicate')[0]
    assert repeat['block_id'] == 'p2-b4' and '第 4 块与第 3 块' in repeat['reason']
    overlap = find(data, page=4, category='duplicate')[0]
    assert overlap['block_id'] == 'p4-b4' and '重叠超过 60%' in overlap['reason']
    order = find(data, page=4, category='order')[0]
    assert order['block_id'] == 'p4-b2' and order['block_index'] == 2
    assert '第 2 块位于第 1 块上方' in order['reason']

    # 表格无结构、图表低置信度；语义页缺失的第 5 页从 epub_regions 取证据。
    table = find(data, page=3, category='table')[0]
    assert table['block_id'] == 'p3-b3' and table['severity'] == 'low'
    figure = find(data, page=3, category='figure')[0]
    assert figure['block_id'] == 'p3-b4' and '0.52' in figure['reason']
    region = find(data, page=5, category='figure')[0]
    assert region['block_id'] is None and '0.58' in region['reason']

    # 全书提示：公式提醒与混合模式无专用模型说明；汇总性提示不重复为异常。
    assert len(data['notices']) == 2
    assert any('公式的视觉回验' in note for note in data['notices'])
    assert any('未找到可用的专用模型' in note and '第 5 页' in note for note in data['notices'])
    assert not find(data, title='转换提示') and not find(data, page=0)
    assert find(data, page=1) == []
    facts = data['facts']
    assert facts['ocr_engine'] == 'hybrid' and facts['coverage'] == {'pages': 6, 'supplemented': 2, 'unresolved': 1}
    assert facts['formula']['total'] == 3 and facts['formula']['review_pages'] == [2, 3]
    assert facts['regions'] == {'figure': 2, 'table': 1, 'formula': 2}
    assert facts['layout']['engine'] == 'pp-doclayout-v3' and facts['layout']['model_pages'] == 6


def test_zero_anomaly_book_reports_clean(tmp_path):
    home = make_home(tmp_path)
    report = modern_report(
        2, title='干净的书', outline=[[1, '第一章', 1], [1, '第二章', 2]], bookmarks=2,
        ocr_summary={'engine': 'rapidocr', 'fallback': True, 'attempted': 0, 'used': {},
                     'fallback_pages': [], 'cached_pages': [], 'low_confidence_pages': [],
                     'suspicious_pages': [], 'upgraded_pages': [], 'uncertain_pages': [], 'hybrid': None},
        ocr_details=[
            {'page': 1, 'requested': 'rapidocr', 'engine': 'rapidocr', 'attempted': True, 'fallback': False,
             'lines': 2, 'low_confidence': 0, 'min_confidence': 0.96, 'suspicious': 0},
            {'page': 2, 'requested': 'rapidocr', 'engine': 'rapidocr', 'attempted': True, 'fallback': False,
             'lines': 2, 'low_confidence': 0, 'min_confidence': 0.93, 'suspicious': 0},
        ],
        layout_pages=[{'page': 1, 'text_regions': 1, 'input_lines': 1, 'margins': 0, 'paragraphs': 1},
                      {'page': 2, 'text_regions': 1, 'input_lines': 1, 'margins': 0, 'paragraphs': 1}],
        text_pages=2, ocr_pages=0,
    )
    semantic = {
        1: [blk('p1-b1', text='第一页的正文内容。')],
        2: [blk('p2-b1', text='第二页的正文内容。')],
    }
    write_book(home, pages=2, report=report, semantic=semantic, name='干净的书.pdf')
    client, _jobs = make_client(home)
    data = client.get(BASE + '/quality').json()
    assert data['revision'] == 0 and data['total_pages'] == 2
    assert data['items'] == []
    assert data['unknowns'] == [] and data['notices'] == [] and data['unknown_pages'] == []
    assert data['summary'] == {
        'items': 0, 'anomaly_pages': 0, 'reviewed_pages': 0, 'unreviewed_pages': 2,
        'reviewed_anomaly_pages': 0, 'unreviewed_anomaly_pages': 0,
        'clean_pages': 2, 'clean_reviewed_pages': 0, 'clean_unreviewed_pages': 2,
        'unknown_pages': 0, 'verified_pages': 2,
    }
    assert data['severity_counts'] == {'high': 0, 'medium': 0, 'low': 0}
    assert all(category['items'] == 0 for category in data['categories'])
    markdown = client.get(BASE + '/quality/report?format=md').text
    assert '未发现异常。' in markdown and '第 1 页的正文内容' not in markdown
    assert '干净的书' in markdown


def test_old_task_compatibility_marks_missing_data(tmp_path):
    home = make_home(tmp_path)
    # 旧任务报告：缺少 ocr_summary/ocr_details/coverage_pages/formula_summary/layout_pages/margin_items。
    report = {
        'pages': 4, 'title': '旧任务', 'author': '', 'outline': [[1, '第一章', 1], [1, '第二章', 2]],
        'outline_source': '已有书签', 'bookmarks': 2,
        'warnings': ['第 3 页原有文字疑似乱码，PDF 中仍可能保留原乱码。',
                     '有 2 页公式需要复核，未通过的表达式已保留原图。'],
        'pages_without_text': [4], 'text_pages': 3, 'ocr_pages': 1, 'ocr_page_numbers': [3],
        'vision_calls': 0, 'decision_calls': 0, 'vision_attempted_pages': [], 'vision_page_numbers': [],
        'epub_layout': {}, 'models': {}, 'semantic_blocks': {},
        'epub_regions': [{'page': 3, 'kind': 'figure', 'box': [40.0, 100.0, 500.0, 300.0],
                          'format': 'image', 'source': 'combined', 'confidence': 0.55}],
    }
    semantic = {
        1: [blk('p1-b1', text='旧任务第一页正文。')],
        2: [blk('p2-b1', text='旧任务第二页正文。')],
    }
    write_book(home, pages=4, report=report, semantic=semantic, name='旧任务.pdf')
    client, _jobs = make_client(home)
    response = client.get(BASE + '/quality')
    assert response.status_code == 200, response.text
    data = response.json()
    scopes = {item['scope'] for item in data['unknowns']}
    assert scopes == {'semantic', 'ocr', 'coverage', 'formula', 'layout', 'margin'}
    assert data['unknown_pages'] == [3, 4]
    assert data['reviewed_pages'] == []
    # 可用证据仍生成异常：第 3 页警告乱码 + 报告区域低置信度；第 4 页未识别文字。
    assert [(i['page'], i['category'], i['severity']) for i in data['items']] == [
        (3, 'garbled', 'high'), (3, 'figure', 'medium'), (4, 'missing', 'high'),
    ]
    assert '只依据' in next(u['message'] for u in data['unknowns'] if u['scope'] == 'coverage')
    assert data['summary']['clean_pages'] == 2 and data['summary']['unknown_pages'] == 2
    assert data['facts']['coverage'] is None and data['facts']['formula'] is None
    assert data['facts']['layout'] is None and data['facts']['regions'] == {'figure': 1, 'table': 0, 'formula': 0}

    # 旧任务加入校订稿（已核对第 1 页）后，已核对与未发现异常分开统计。
    write_draft(home, {'title': '旧任务', 'author': '', 'revision': 1,
                       'toc': [[1, '第一章', 1], [1, '第二章', 2]], 'changes': {}, 'reviewed_pages': [1]})
    updated = client.get(BASE + '/quality').json()
    assert updated['summary']['reviewed_pages'] == 1
    assert updated['summary']['clean_reviewed_pages'] == 1
    assert updated['summary']['clean_unreviewed_pages'] == 1
    assert updated['summary']['reviewed_anomaly_pages'] == 0

    # 旧任务缺少逐页 OCR 事件时，从“第 N 页起改用本地 OCR”警告恢复回退项。
    report['warnings'] = ['第 2 页起改用本地 OCR（RapidOCR）。远程服务超时']
    (home / 'jobs' / IDENT / 'output' / 'report.json').write_text(json.dumps(report, ensure_ascii=False), 'utf-8')
    write_draft(home, {'title': '旧任务', 'author': '', 'revision': 2,
                       'toc': [[1, '第一章', 1]], 'changes': {}, 'reviewed_pages': []})
    recovered = client.get(BASE + '/quality').json()
    fallback = find(recovered, page=2, category='fallback')
    assert len(fallback) == 1 and '第 2 页起改用本地 OCR' in fallback[0]['reason']
    assert '第 3 页原有文字' not in json.dumps(recovered, ensure_ascii=False)


def test_report_download_cache_and_revision_refresh(tmp_path):
    home = make_home(tmp_path)
    semantic, report, draft = main_book(home)
    client, _jobs = make_client(home)
    first = client.get(BASE + '/quality')
    assert first.status_code == 200
    data = first.json()
    # 同版本重复请求命中缓存，结果完全一致（含生成时间）。
    second = client.get(BASE + '/quality')
    assert second.json() == data

    # 下载 JSON 报告：附件头包含书名与版本，内容与接口一致。
    downloaded = client.get(BASE + '/quality/report')
    assert downloaded.status_code == 200
    disposition = downloaded.headers['content-disposition']
    assert disposition.startswith('attachment;') and 'filename*=UTF-8' in disposition
    assert 'v7.json' in disposition and '%E8%B4%A8%E9%87%8F%E6%8A%A5%E5%91%8A' in disposition
    assert downloaded.json() == data

    # 下载 Markdown 报告：包含汇总、未知项、提示与逐页明细。
    markdown = client.get(BASE + '/quality/report?format=md')
    assert markdown.status_code == 200 and markdown.headers['content-type'].startswith('text/markdown')
    text = markdown.text
    assert '# 《河流质量测试》全书质量报告' in text
    assert '## 类型统计' in text and '## 异常明细' in text
    assert '### 第 2 页（已核对）' in text and '### 第 4 页（未核对）' in text
    assert '高风险 · 乱码与异常字符' in text and '第 2 块' in text
    assert '未找到可用的专用模型' in text
    assert '## 旧任务或缺失数据（未检查项）' in text
    assert '缺少或无法读取 1 页语义页数据' in text
    assert client.get(BASE + '/quality/report?format=pdf').status_code == 422
    assert client.get(BASE + '/quality/report?format=pdf').json()['detail'] == '报告格式仅支持 json 或 md'

    # 修改草稿：修复第 2 页重复文字与乱码文字；原始识别风险保留，草稿类问题随版本消失。
    # 同时删除公式块：原始公式回验风险仍保留，块序号回退解析原始标识。
    fixed = [dict(block) for block in semantic[2] if block['id'] != 'p2-b5']
    for block in fixed:
        if block['id'] == 'p2-b2':
            block['text'] = '河流'
        if block['id'] == 'p2-b4':
            block['text'] = '修改后的新段落文字用于避免重复。'
    updated_draft = {**draft, 'revision': 8, 'changes': {'2': fixed}, 'reviewed_pages': [2, 3, 4]}
    write_draft(home, updated_draft)
    refreshed = client.get(BASE + '/quality').json()
    assert refreshed['revision'] == 8 and refreshed['summary']['items'] == 18
    assert refreshed['summary']['reviewed_pages'] == 3
    assert refreshed['summary']['reviewed_anomaly_pages'] == 3
    assert refreshed['summary']['clean_pages'] == 1 and refreshed['summary']['unknown_pages'] == 1
    garble = find(refreshed, page=2, category='garbled')[0]
    assert garble['block_id'] == 'p2-b2'
    assert '当前草稿已改为其他文字' in garble['reason']
    assert garble['evidence']['original_bad'] is True and garble['evidence']['draft_bad'] is False
    # 原始识别依据（块置信度、公式回验）仍保留；重复文字项已消失。
    assert find(refreshed, page=2, category='confidence', block_id='p2-b2')
    formula = find(refreshed, page=2, category='formula', block_id='p2-b5')
    assert len(formula) == 1 and formula[0]['block_index'] == 5
    assert not find(refreshed, page=2, category='duplicate')
    assert len(find(refreshed, category='duplicate')) == 1  # 仅剩第 4 页重叠
    # 下载随当前版本更新。
    assert 'v8.json' in client.get(BASE + '/quality/report').headers['content-disposition']


def test_bad_inputs_missing_report_and_unknowns(tmp_path):
    home = make_home(tmp_path)
    # 任务未完成：沿用校订存储的 409，不产生质量报告。
    report = modern_report(1)
    write_book(home, pages=1, report=report, semantic={1: [blk('p1-b1', text='正文。')]}, status='running')
    client, _jobs = make_client(home)
    assert client.get('/api/jobs/' + 'b' * 32 + '/proof/quality').status_code == 404
    assert client.get(BASE + '/quality').status_code == 409

    # 报告缺失或损坏：返回 422（不返回 409，避免触发校订器版本冲突状态）。
    missing = base_report(2, title='缺报告')
    other = 'c' * 32
    folder = write_book(home, pages=2, report=missing, semantic={1: [blk('p1-b1', text='正文。')]},
                        ident=other, name='缺报告.pdf')
    (folder / 'output' / 'report.json').unlink()
    other_client, _jobs = make_client(home)
    gone = other_client.get(f'/api/jobs/{other}/proof/quality')
    assert gone.status_code == 422 and '报告缺失或损坏' in gone.json()['detail']

    # 报告数组内混入非法条目时忽略坏条目，不产生 500；损坏的语义页标为未知页。
    malformed = modern_report(
        4,
        warnings=[123, None, '有效提示'],
        pages_without_text=['x', True, 0, 99, 2],
        ocr_details=[None, {'page': '2'}, {'page': 1, 'low_confidence': 'many'}, {'page': 2, 'low_confidence': 1, 'min_confidence': 'low'}],
        coverage_pages=[None, {'page': True}, {'page': 1, 'unresolved': 'yes'}, {'page': 2, 'unresolved': True, 'reason': 7}],
        formulas=[None, {'page': '1', 'status': 'review'}, {'page': 1, 'status': 'review', 'block': True, 'reason': '  '}],
        formula_summary={'total': '3', 'review_pages': ['2', 99, 1], 'statuses': None},
        margin_items=[None, {'page': 3, 'hits': 1, 'role': 'header', 'reason': 'x'}],
        epub_regions=[None, {'page': 3, 'kind': 'figure', 'confidence': 0.5, 'format': 'image'}],
    )
    third = 'd' * 32
    folder = write_book(home, pages=4, report=malformed, semantic={
        1: [blk('p1-b1', text='正文。')],
        2: [blk('p2-b1', text='第二页正文。')],
        3: [blk('p3-b1', text='第三页正文。')],
        4: [blk('p4-b1', text='第四页正文。')],
    }, draft={'title': '测试书', 'author': '', 'revision': 0,
              'toc': [[1, '第一章', 1]], 'changes': {}, 'reviewed_pages': []},
        ident=third, name='坏数据.pdf')
    (folder / 'output' / 'semantic' / '3.json').write_text('{broken', 'utf-8')
    malformed_client, _jobs = make_client(home)
    response = malformed_client.get(f'/api/jobs/{third}/proof/quality')
    assert response.status_code == 200, response.text
    data = response.json()
    assert data['unknown_pages'] == [3]
    assert '有效提示' in data['notices']
    assert find(data, page=2, category='missing', block_id=None)  # pages_without_text 2 + coverage unresolved 合并
    assert len(find(data, page=2, category='missing', block_id=None)) == 1
    # 第 1 页公式记录缺少理由与块序号时仍生成项但不崩溃。
    formula = find(data, page=1, category='formula')
    assert len(formula) == 1 and formula[0]['block_id'] is None
    assert '回验未通过或置信度不足' in formula[0]['reason']
    assert find(data, page=2, category='confidence', title='OCR 置信度偏低')
    assert find(data, page=3, category='margin', block_id=None)
    assert find(data, page=3, category='figure', block_id=None)
    # 未核对与已核对都不把未知页误算为未发现异常。
    assert data['summary']['unknown_pages'] == 1
    assert data['summary']['verified_pages'] == 3


def test_table_only_page_and_far_repeated_labels_are_not_flagged(tmp_path):
    """真实表格页与表单重复标签不应被误报为正文缺失或重复识别。"""
    home = make_home(tmp_path)
    report = modern_report(2, title='表单与表格')
    semantic = {
        1: [blk('p1-b1', kind='table', text='', box=(40, 100, 900, 900), source='combined')],
        2: [
            blk('p2-b1', text='年度：第一年度第一季度-第三年度第二季度', box=(40, 100, 600, 120)),
            blk('p2-b2', text='重复段落内容用于验证近距离重复会被标记。', box=(40, 150, 600, 190)),
            blk('p2-b3', text='重复段落内容用于验证近距离重复会被标记。', box=(40, 200, 600, 240)),
            blk('p2-b4', text='年度：第一年度第一季度-第三年度第二季度', box=(40, 500, 600, 520)),
        ],
    }
    write_book(home, pages=2, report=report, semantic=semantic, name='表单.pdf')
    client, _jobs = make_client(home)
    data = client.get(BASE + '/quality').json()
    # 第 1 页只有未排除的表格：给出“表格未保留结构”的低风险提示，但不报正文缺失。
    assert find(data, page=1, category='missing') == []
    assert len(find(data, page=1, category='table')) == 1
    # 第 2 页相距较远的重复表单标签不算重复识别；紧邻的重复段落仍会提示。
    duplicates = find(data, page=2, category='duplicate')
    assert [item['block_id'] for item in duplicates] == ['p2-b3']
    assert '第 3 块与第 2 块' in duplicates[0]['reason']
    assert data['summary']['items'] == 2 and data['summary']['anomaly_pages'] == 2


def test_cache_is_bounded(tmp_path):
    home = make_home(tmp_path)
    for index in range(6):
        ident = f'{index:032x}'
        report = modern_report(1, title=f'书{index}')
        write_book(home, pages=1, report=report, semantic={1: [blk('p1-b1', text=f'第 {index} 本书。')]},
                   ident=ident, name=f'书{index}.pdf')
    client, _jobs = make_client(home)
    from ebkit.web import quality as quality_module
    assert quality_module.CACHE_LIMIT == 4
    # 依次读取 6 本，不会无限增长；最早的书再次访问时重新计算。
    for index in range(6):
        response = client.get(f'/api/jobs/{index:032x}/proof/quality')
        assert response.status_code == 200 and response.json()['title'] == f'书{index}'
    assert client.get('/api/jobs/' + f'{0:032x}' + '/proof/quality').status_code == 200
