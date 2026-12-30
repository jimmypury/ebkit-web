"""任务记录校验、备份恢复与损坏隔离的专项测试。

全部数据都在临时目录中即时合成，不读取或复制真实用户任务与书库。
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import fitz
import pytest

from ebkit.web import job_state
from ebkit.web.job_state import SUMMARY_KEYS, load_job, save_job

A, B, C, D = 'a' * 32, 'b' * 32, 'c' * 32, 'd' * 32


# ------------------------------------------------------------------ synthetic fixtures


def _job(ident, **changes):
    job = {'id': ident, 'name': '合成书.pdf', 'status': 'failed', 'stage': '处理失败',
           'local_reflow': False, 'incremental': False, 'refresh_pages': [],
           'created_at': '2026-01-01T00:00:00+00:00', 'progress': 0, 'report': None,
           'error': '转换未通过验证'}
    job.update(changes)
    return job


def _write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def _report(pages=2, title='合成书', outline=None):
    outline = [[1, '第一章', 1]] if outline is None else outline
    return {
        'title': title, 'author': '', 'pages': pages, 'text_pages': pages, 'ocr_pages': 0,
        'bookmarks': len(outline), 'warnings': [], 'vision_calls': 0, 'decision_calls': 0,
        'outline_source': '已有书签', 'outline': outline,
        'epub_layout': {'figure': 0, 'table': 0, 'formula': 0, 'text_tables': 0, 'scripts': 0,
                        'inline_math': 0, 'margins': 0, 'headers': 0, 'footers': 0, 'page_numbers': 0},
        'layout_engine': 'rules', 'layout_model_pages': pages,
        'formula_summary': {'total': 0, 'mathml': 0, 'review_pages': [], 'statuses': {}},
        'ocr_summary': {'engine': 'rapidocr', 'fallback': True, 'attempted': pages,
                        'used': {'rapidocr': pages}, 'fallback_pages': []},
        'checkpoints': {'schema': 1, 'enabled': True,
                        'reused': {'native': 1, 'ocr': 0, 'layout': 0, 'formula': 0, 'decision': 0},
                        'computed': {'native': 1, 'ocr': 0, 'layout': 0, 'formula': 0, 'decision': 0},
                        'invalid': 0},
    }


def _summary(report):
    return {key: report[key] for key in SUMMARY_KEYS if key in report}


def _pdf(path, pages):
    with fitz.open() as doc:
        for index in range(pages):
            doc.new_page(width=200, height=300).insert_text((20, 40), f'Page {index + 1}')
        doc.save(path)


def _epub(path):
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('mimetype', 'application/epub+zip', compress_type=zipfile.ZIP_STORED)
        archive.writestr('META-INF/container.xml', '<container/>')


def _output(folder, *, pages=2, title='合成书', outline=None, pdf_pages=None, pdf=True, epub=True,
            report=True, payload=None):
    output = folder / 'output'
    output.mkdir(parents=True, exist_ok=True)
    if pdf:
        _pdf(output / 'book.pdf', pdf_pages or pages)
    if epub:
        _epub(output / 'book.epub')
    report_data = _report(pages=pages, title=title, outline=outline) if payload is None else payload
    if report:
        if isinstance(report_data, bytes):
            (output / 'report.json').write_bytes(report_data)
        elif isinstance(report_data, str):
            (output / 'report.json').write_text(report_data, encoding='utf-8')
        else:
            _write(output / 'report.json', report_data)
    return report_data


def _folder(root, ident, input_name='input.pdf', input_bytes=b'%PDF-1.4\n', job=None):
    folder = root / ident
    folder.mkdir(parents=True)
    if input_name:
        (folder / input_name).write_bytes(input_bytes)
    if job is not None:
        _write(folder / 'job.json', job)
    return folder


def _assert_damaged(job, ident, code=None):
    assert job['id'] == ident and job['status'] == 'failed' and job['damaged'] is True
    assert job['stage'] and job['error'] and job['created_at'] and job['name'].endswith(('.pdf', '.zip'))
    assert job['report'] is None and job['progress'] == 0
    if code is not None:
        assert job['damage'] == code
    return job


# ------------------------------------------------------------------ 旧任务与原始故障


def test_legacy_records_without_new_fields_still_load(tmp_path):
    ident = A
    folder = _folder(tmp_path, ident, job={
        'id': ident, 'name': '旧书.pdf', 'status': 'done', 'stage': '转换完成',
        'created_at': '2026-01-01T00:00:00Z', 'progress': 100, 'error': None,
        'legacy_marker': {'note': '旧版本附加字段', 'pages': [1, 2]},
        'report': {key: _report()[key] for key in
                   ('pages', 'ocr_pages', 'bookmarks', 'warnings', 'vision_calls', 'decision_calls',
                    'outline_source', 'text_pages')} | {'future_metric': {'nested': [1, 2, 3]}},
    })
    job = load_job(folder)
    assert job['status'] == 'done' and not job.get('damaged')
    assert job['name'] == '旧书.pdf' and job['created_at'] == '2026-01-01T00:00:00Z'
    assert job['local_reflow'] is False and job['incremental'] is False and job['refresh_pages'] == []
    assert job['legacy_marker'] == {'note': '旧版本附加字段', 'pages': [1, 2]}
    assert job['report']['pages'] == 2 and job['report']['bookmarks'] == 1
    assert job['report']['future_metric'] == {'nested': [1, 2, 3]}

    # 缺少新可选字段、甚至缺少 stage/error/progress 的更旧记录也能读取。
    other = B
    old_folder = _folder(tmp_path, other, input_name='input.zip', input_bytes=b'PK\x03\x04', job={
        'id': other, 'name': '旧书.zip', 'status': 'failed',
        'created_at': '2026-01-01T00:00:00+00:00',
    })
    old = load_job(old_folder)
    assert old['status'] == 'failed' and not old.get('damaged')
    assert old['stage'] == '' and old['error'] is None and old['progress'] == 0
    # 未知扩展字段不会被当作损坏原因，也不会导致重写。
    assert (old_folder / 'job.json').exists()


def test_truncated_record_does_not_block_startup(tmp_path):
    root = tmp_path / 'jobs'
    root.mkdir()
    normal_folder = _folder(root, A, input_name=None, job=_job(
        A, status='done', stage='转换完成', progress=100, error=None, report=_summary(_report())))
    broken = _folder(root, B)
    original = json.dumps(_job(B, name='book.pdf')).encode('utf-8')[:43]
    (broken / 'job.json').write_bytes(original)
    (broken / 'proof').mkdir()
    (broken / 'proof' / 'draft.json').write_text('{"revision": 1}', encoding='utf-8')

    # 原始故障：旧启动流程对单条截断记录直接 json.loads，抛错后整个服务无法启动。
    with pytest.raises(json.JSONDecodeError):
        json.loads(original.decode('utf-8'))

    assert load_job(normal_folder)['status'] == 'done'
    damaged = _assert_damaged(load_job(broken), B, 'invalid-json')
    assert 'JSON' in damaged['error']
    assert (broken / 'job.json.damaged').read_bytes() == original
    assert (broken / 'proof' / 'draft.json').read_text(encoding='utf-8') == '{"revision": 1}'
    assert load_job(broken) == damaged
    assert sorted(p.name for p in broken.iterdir()) == ['input.pdf', 'job.json', 'job.json.damaged', 'proof']

    # 通过真实调度器启动：正常任务仍可访问，异常任务不能重试且不会被静默覆盖。
    from ebkit.web.jobs import Jobs

    jobs = Jobs(root)
    try:
        assert {item['id'] for item in jobs.list()} == {A, B}
        assert jobs.get(A)['status'] == 'done'
        entry = jobs.get(B)
        assert entry['status'] == 'failed' and entry['damaged'] is True and entry['error']
        with pytest.raises(ValueError, match='需要修复'):
            jobs.submit(B, 'book.pdf', {})
        assert (broken / 'job.json.damaged').read_bytes() == original
        jobs.delete(B)
        assert not broken.exists()
    finally:
        jobs.close()


def test_malformed_utf8_is_isolated(tmp_path):
    ident = A
    folder = _folder(tmp_path, ident)
    raw = b'\xff\xfe{"id": "not-utf8"}'
    (folder / 'job.json').write_bytes(raw)
    job = _assert_damaged(load_job(folder), ident, 'invalid-json')
    assert (folder / 'job.json.damaged').read_bytes() == raw
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8')) == job


# ------------------------------------------------------------------ 错误类型、标识错配与越界引用


def _without(job, key):
    return {k: v for k, v in job.items() if k != key}


INVALID_CASES = [
    ('array', lambda ident: [], 'invalid-structure'),
    ('scalar', lambda ident: 7, 'invalid-structure'),
    ('null', lambda ident: None, 'invalid-structure'),
    ('missing-id', lambda ident: _without(_job(ident), 'id'), 'invalid-structure'),
    ('id-type', lambda ident: _job(ident, id=[ident]), 'invalid-structure'),
    ('id-mismatch', lambda ident: _job('f' * 32), 'id-mismatch'),
    ('bad-status', lambda ident: _job(ident, status='paused'), 'invalid-structure'),
    ('legacy-incompatible-status', lambda ident: {
        'id': ident, 'name': '旧书.pdf', 'status': 'completed',
        'created_at': '2026-01-01T00:00:00+00:00'}, 'invalid-structure'),
    ('status-type', lambda ident: _job(ident, status=7), 'invalid-structure'),
    ('name-traversal', lambda ident: _job(ident, name='../逃逸.pdf'), 'unsafe-reference'),
    ('name-separator', lambda ident: _job(ident, name='子目录/书.pdf'), 'unsafe-reference'),
    ('name-backslash', lambda ident: _job(ident, name='子目录\\书.pdf'), 'unsafe-reference'),
    ('name-suffix', lambda ident: _job(ident, name='书.txt'), 'invalid-structure'),
    ('name-type', lambda ident: _job(ident, name=['书.pdf']), 'invalid-structure'),
    ('bad-time', lambda ident: _job(ident, created_at='昨天'), 'invalid-structure'),
    ('naive-time', lambda ident: _job(ident, created_at='2026-01-01T00:00:00'), 'invalid-structure'),
    ('progress-type', lambda ident: _job(ident, progress='50'), 'invalid-structure'),
    ('progress-range', lambda ident: _job(ident, progress=101), 'invalid-structure'),
    ('local-reflow-type', lambda ident: _job(ident, local_reflow='yes'), 'invalid-structure'),
    ('incremental-type', lambda ident: _job(ident, incremental=1), 'invalid-structure'),
    ('refresh-zero', lambda ident: _job(ident, refresh_pages=[0]), 'invalid-structure'),
    ('refresh-bool', lambda ident: _job(ident, refresh_pages=[True]), 'invalid-structure'),
    ('refresh-string', lambda ident: _job(ident, refresh_pages='2'), 'invalid-structure'),
    ('done-without-report', lambda ident: _job(ident, status='done', report=None), 'invalid-structure'),
    ('done-report-list', lambda ident: _job(ident, status='done', report=[]), 'invalid-structure'),
    ('done-report-missing-key', lambda ident: _job(
        ident, status='done', report=_without(_report(), 'text_pages')), 'invalid-structure'),
    ('done-report-bad-pages', lambda ident: _job(
        ident, status='done', report={**_report(), 'pages': '2'}), 'invalid-structure'),
    ('done-report-bad-warnings', lambda ident: _job(
        ident, status='done', report={**_report(), 'warnings': 'none'}), 'invalid-structure'),
    ('done-refresh-out-of-range', lambda ident: _job(
        ident, status='done', report=_summary(_report(pages=2)), refresh_pages=[3]), 'invalid-structure'),
    ('formula-list', lambda ident: _job(
        ident, status='done', report={**_report(), 'formula_summary': []}), 'invalid-structure'),
    ('formula-review-bad', lambda ident: _job(ident, status='done', report={
        **_report(), 'formula_summary': {'total': 1, 'mathml': 1, 'review_pages': [9], 'statuses': {}}}),
     'invalid-structure'),
    ('ocr-bad-used', lambda ident: _job(ident, status='done', report={
        **_report(), 'ocr_summary': {**_report()['ocr_summary'], 'used': []}}), 'invalid-structure'),
    ('checkpoints-list', lambda ident: _job(
        ident, status='done', report={**_report(), 'checkpoints': []}), 'invalid-structure'),
    ('checkpoints-reused-str', lambda ident: _job(ident, status='done', report={
        **_report(), 'checkpoints': {'reused': {'ocr': '1'}}}), 'invalid-structure'),
    ('failed-with-report', lambda ident: _job(ident, report=_report()), 'invalid-structure'),
    ('damaged-done', lambda ident: _job(
        ident, status='done', report=_summary(_report()), damaged=True), 'invalid-structure'),
    ('damaged-without-error', lambda ident: {**_job(ident), 'damaged': True, 'error': None},
     'invalid-structure'),
    ('damaged-type', lambda ident: _job(ident, damaged='yes'), 'invalid-structure'),
    ('damage-without-flag', lambda ident: _job(ident, damage='invalid-json'), 'invalid-structure'),
    ('damage-pattern', lambda ident: _job(ident, damaged=True, damage='Bad Code'), 'invalid-structure'),
]


@pytest.mark.parametrize('name,payload,code', INVALID_CASES, ids=[case[0] for case in INVALID_CASES])
def test_invalid_records_are_isolated_without_deleting_outputs(tmp_path, name, payload, code):
    ident = A
    folder = _folder(tmp_path, ident)
    (folder / 'output').mkdir()
    (folder / 'output' / 'partial.bin').write_bytes(b'partial')
    (folder / 'proof').mkdir()
    (folder / 'proof' / 'draft.json').write_text('{"revision": 3}', encoding='utf-8')
    raw = json.dumps(payload(ident), ensure_ascii=False).encode('utf-8')
    (folder / 'job.json').write_bytes(raw)

    job = _assert_damaged(load_job(folder), ident, code)
    assert (folder / 'job.json.damaged').read_bytes() == raw
    assert (folder / 'output' / 'partial.bin').read_bytes() == b'partial'
    assert (folder / 'proof' / 'draft.json').read_text(encoding='utf-8') == '{"revision": 3}'
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8')) == job
    # 隔离结果稳定：再次加载不会继续制造 damaged 副本。
    assert load_job(folder) == job
    assert sorted(p.name for p in folder.iterdir() if p.name.startswith('job.json.damaged')) == [
        'job.json.damaged']


# ------------------------------------------------------------------ 目录外引用与符号链接


def test_outside_references_and_symlinks_are_rejected(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    target_job = _job('x' * 32, name='外部.pdf')
    _write(outside / 'job.json', target_job)
    original_target = (outside / 'job.json').read_bytes()

    # job.json 指向目录外的符号链接：不读取目标，保留链接本身并隔离。
    ident = A
    folder = tmp_path / ident
    folder.mkdir()
    (folder / 'job.json').symlink_to(outside / 'job.json')
    job = _assert_damaged(load_job(folder), ident, 'unsafe-reference')
    assert '符号链接' in job['error']
    assert (outside / 'job.json').read_bytes() == original_target
    assert (folder / 'job.json.damaged').is_symlink()
    assert (folder / 'job.json').is_file() and not (folder / 'job.json').is_symlink()

    # 已完成任务若 output 指向目录外，拒绝使用外部成品。
    outside_output = tmp_path / 'outside-output'
    _output(outside_output.parent / 'holder', title='外部书')
    (outside_output.parent / 'holder' / 'output').rename(outside_output)
    folder = _folder(tmp_path, B, job=_job(B, status='done', stage='转换完成', progress=100,
                                           error=None, report=_summary(_report())))
    (folder / 'output').symlink_to(outside_output)
    job = _assert_damaged(load_job(folder), B, 'unsafe-reference')
    assert 'output' in job['error']
    assert (outside_output / 'report.json').is_file()

    # 恢复时 report.json 是指向外部报告的符号链接：不能证明完整。
    folder = _folder(tmp_path, C)
    output = folder / 'output'
    output.mkdir()
    _pdf(output / 'book.pdf', 2)
    _epub(output / 'book.epub')
    outside_report = tmp_path / 'outside-report.json'
    _write(outside_report, _report())
    (output / 'report.json').symlink_to(outside_report)
    job = _assert_damaged(load_job(folder), C, 'incomplete-output')
    assert outside_report.is_file()

    # 原始上传文件被替换为外部符号链接：按缺失源文件处理，不跟随链接。
    outside_input = tmp_path / 'outside.pdf'
    outside_input.write_bytes(b'%PDF-1.4\nsecret-source')
    folder = _folder(tmp_path, D, input_name=None, job=_job(D))
    (folder / 'input.pdf').symlink_to(outside_input)
    job = _assert_damaged(load_job(folder), D, 'missing-source')
    assert outside_input.read_bytes() == b'%PDF-1.4\nsecret-source'


# ------------------------------------------------------------------ 备份恢复


def test_backup_recovers_previous_valid_state(tmp_path):
    ident = A
    done = _job(ident, status='done', stage='转换完成', progress=100, error=None,
                report=_summary(_report()))
    folder = _folder(tmp_path, ident, job=done)
    _write(folder / 'job.json.bak', done)
    original = b'{"id": "' + ident.encode() + b'", "status": '
    (folder / 'job.json').write_bytes(original)

    job = load_job(folder)
    assert job['status'] == 'done' and not job.get('damaged')
    assert job['report']['pages'] == 2
    assert (folder / 'job.json.damaged').read_bytes() == original
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8'))['status'] == 'done'
    assert json.loads((folder / 'job.json.bak').read_text(encoding='utf-8'))['status'] == 'done'


def test_missing_primary_restored_from_backup_without_damaged_file(tmp_path):
    ident = A
    done = _job(ident, status='done', stage='转换完成', progress=100, error=None,
                report=_summary(_report()))
    folder = _folder(tmp_path, ident)
    _write(folder / 'job.json.bak', done)

    job = load_job(folder)
    assert job['status'] == 'done' and not job.get('damaged')
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8')) == job
    assert not list(folder.glob('*.damaged*'))


def test_backup_active_with_complete_output_is_recovered_as_done(tmp_path):
    ident = A
    folder = _folder(tmp_path, ident)
    _write(folder / 'job.json.bak', _job(ident, status='running', stage='整理图片 1 / 2', progress=40,
                                         error=None))
    (folder / 'job.json').write_text('{broken', encoding='utf-8')
    _output(folder, pages=2, title='合成书')

    job = load_job(folder)
    assert job['status'] == 'done' and not job.get('damaged')
    assert job['stage'] == '转换完成' and job['progress'] == 100 and job['error'] is None
    assert job['report'] == _summary(_report(pages=2, title='合成书'))
    assert (folder / 'job.json.damaged').read_text(encoding='utf-8') == '{broken'
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8'))['status'] == 'done'
    # 备份仍是上一个有效状态（运行中），供再次恢复时使用。
    assert json.loads((folder / 'job.json.bak').read_text(encoding='utf-8'))['status'] == 'running'


def test_backup_active_without_complete_output_stays_active(tmp_path):
    ident = A
    folder = _folder(tmp_path, ident)
    _write(folder / 'job.json.bak', _job(ident, status='running', stage='启动转换', progress=5,
                                         error=None))
    (folder / 'job.json').write_text('{broken', encoding='utf-8')
    (folder / 'output').mkdir()
    (folder / 'output' / 'book.pdf').write_bytes(b'%PDF-1.4 partial')

    job = load_job(folder)
    assert job['status'] == 'running' and not job.get('damaged')
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8'))['status'] == 'running'
    assert (folder / 'output' / 'book.pdf').read_bytes() == b'%PDF-1.4 partial'


def test_corrupt_primary_and_backup_use_report_or_stay_damaged(tmp_path):
    ident = A
    folder = _folder(tmp_path, ident)
    bad_primary = b'{"id": "' + ident.encode() + b'", "status": '
    bad_backup = b'not json at all'
    (folder / 'job.json').write_bytes(bad_primary)
    (folder / 'job.json.bak').write_bytes(bad_backup)

    job = _assert_damaged(load_job(folder), ident, 'invalid-json')
    assert (folder / 'job.json.damaged').read_bytes() == bad_primary
    assert (folder / 'job.json.bak.damaged').read_bytes() == bad_backup
    assert 'job.json.damaged' in job['error'] and 'job.json.bak.damaged' in job['error']
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8')) == job

    # 两份记录都损坏，但报告与成品完整时仍恢复完成态。
    ident2 = B
    folder2 = _folder(tmp_path, ident2)
    _output(folder2, pages=3, title='恢复书')
    (folder2 / 'job.json').write_bytes(bad_primary.replace(ident.encode(), ident2.encode()))
    (folder2 / 'job.json.bak').write_bytes(bad_backup)
    recovered = load_job(folder2)
    assert recovered['status'] == 'done' and not recovered.get('damaged')
    assert recovered['name'] == '恢复书.pdf'
    assert recovered['report'] == _summary(_report(pages=3, title='恢复书'))
    assert (folder2 / 'job.json.damaged').is_file()
    assert (folder2 / 'job.json.bak.damaged').read_bytes() == bad_backup
    assert json.loads((folder2 / 'job.json').read_text(encoding='utf-8')) == recovered


# ------------------------------------------------------------------ 仅剩报告与成品核对


def test_complete_report_and_artifacts_recover_done(tmp_path):
    ident = A
    folder = _folder(tmp_path, ident, input_name='input.zip', input_bytes=b'PK\x03\x04')
    report = _output(folder, pages=3, title='山野/手记', outline=[[1, '第一章', 1], [2, '第一节', 2]])

    job = load_job(folder)
    assert job['status'] == 'done' and not job.get('damaged')
    assert job['name'] == '山野 手记.zip'  # 非法路径字符被替换
    assert job['report'] == _summary(report)
    # 仅凭报告恢复时无法判断旧任务曾被允许远程调用，保守地按本机任务恢复。
    assert job['local_reflow'] is True and job['incremental'] is False and job['refresh_pages'] == []
    assert job['progress'] == 100 and job['error'] is None and job['created_at']
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8')) == job
    assert not list(folder.glob('*.damaged*'))


def test_corrupt_record_with_complete_output_recovers_done(tmp_path):
    ident = A
    folder = _folder(tmp_path, ident)
    _output(folder, pages=3, title='恢复书')
    raw = b'{"id": "' + ident.encode() + b'", "status": "running", '
    (folder / 'job.json').write_bytes(raw)

    job = load_job(folder)
    assert job['status'] == 'done' and not job.get('damaged')
    assert job['name'] == '恢复书.pdf'
    assert job['report'] == _summary(_report(pages=3, title='恢复书'))
    assert (folder / 'job.json.damaged').read_bytes() == raw
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8')) == job


def _missing_epub(folder):
    _output(folder, pages=2, title='合成书', epub=False)


def _pdf_pages_mismatch(folder):
    _output(folder, pages=2, title='合成书', pdf_pages=3)


def _bad_pdf(folder):
    _output(folder, pages=2, title='合成书', pdf=False)
    (folder / 'output' / 'book.pdf').write_bytes(b'not a pdf')


def _bad_epub(folder):
    _output(folder, pages=2, title='合成书', epub=False)
    (folder / 'output' / 'book.epub').write_bytes(b'not a zip')


def _outline_mismatch(folder):
    report = _report(pages=2, outline=[[1, '第一章', 1], [2, '第一节', 2]])
    report['bookmarks'] = 1
    _output(folder, pages=2, payload=report)


def _truncated_report(folder):
    _output(folder, pages=2, report=False)
    (folder / 'output' / 'report.json').write_text('{"title": "合成书"', encoding='utf-8')


def _report_only(folder):
    _output(folder, pages=2, title='合成书', pdf=False, epub=False)


def _non_object_report(folder):
    _output(folder, pages=2, payload=[])


INCOMPLETE_OUTPUT_CASES = [_missing_epub, _pdf_pages_mismatch, _bad_pdf, _bad_epub, _outline_mismatch,
                           _truncated_report, _report_only, _non_object_report]


@pytest.mark.parametrize('builder', INCOMPLETE_OUTPUT_CASES, ids=[case.__name__.strip('_') for case in INCOMPLETE_OUTPUT_CASES])
def test_incomplete_report_or_products_never_recover_done(tmp_path, builder):
    ident = A
    folder = _folder(tmp_path, ident)
    builder(folder)
    outputs_before = sorted(p.name for p in (folder / 'output').iterdir())

    job = _assert_damaged(load_job(folder), ident, 'incomplete-output')
    assert job['name'].endswith('.pdf') and job['stage'] == '任务记录异常'
    assert sorted(p.name for p in (folder / 'output').iterdir()) == outputs_before
    assert (folder / 'job.json').is_file()
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8')) == job


def test_missing_record_with_draft_or_nothing(tmp_path):
    # 只有校订草稿、没有可证明的成品：保留草稿并显示为 damaged。
    draft = _folder(tmp_path, A)
    (draft / 'proof').mkdir()
    (draft / 'proof' / 'draft.json').write_text('{"revision": 2}', encoding='utf-8')
    job = _assert_damaged(load_job(draft), A, 'incomplete-output')
    assert '所有文件均保留' in job['error']
    assert (draft / 'proof' / 'draft.json').read_text(encoding='utf-8') == '{"revision": 2}'

    # 只有原始输入、空 output 或仅检查点：没有成品可恢复，忽略且不改动目录。
    for ident, prepare in (
        (B, lambda folder: None),
        (C, lambda folder: (folder / 'output').mkdir()),
        (D, lambda folder: ((folder / 'checkpoints').mkdir(),
                            (folder / 'checkpoints' / 'native-1.json').write_text('{}'))),
    ):
        folder = _folder(tmp_path, ident)
        prepare(folder)
        before = sorted(p.name for p in folder.iterdir())
        assert load_job(folder) is None
        assert sorted(p.name for p in folder.iterdir()) == before


# ------------------------------------------------------------------ 中断、缺源文件与启动性能


def test_interrupted_job_with_complete_output_becomes_done(tmp_path):
    ident = A
    folder = _folder(tmp_path, ident)
    running = _job(ident, status='running', stage='整理图片 1 / 2', progress=35, error=None)
    original = json.dumps(running, ensure_ascii=False).encode('utf-8')
    (folder / 'job.json').write_bytes(original)
    _output(folder, pages=2, title='合成书')

    job = load_job(folder)
    assert job['status'] == 'done' and not job.get('damaged')
    assert job['stage'] == '转换完成' and job['progress'] == 100 and job['error'] is None
    assert job['report'] == _summary(_report(pages=2, title='合成书'))
    assert (folder / 'job.json.bak').read_bytes() == original
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8'))['status'] == 'done'

    # 成品只在临时目录 converting 中（不是 output）：不算完成，排队任务保持排队。
    queued_folder = _folder(tmp_path, B, job=_job(B, status='queued', stage='等待处理', progress=0,
                                                  error=None))
    _output(queued_folder, pages=2)
    (queued_folder / 'output').rename(queued_folder / 'converting')
    queued_before = (queued_folder / 'job.json').read_bytes()
    queued = load_job(queued_folder)
    assert queued['status'] == 'queued' and not queued.get('damaged')
    assert (queued_folder / 'job.json').read_bytes() == queued_before

    # 只有部分 output（无报告）：不算完成，运行中任务保持运行中供调度器标记中断。
    partial_folder = _folder(tmp_path, C, job=_job(C, status='running', stage='启动转换', progress=5,
                                                  error=None))
    (partial_folder / 'output').mkdir()
    (partial_folder / 'output' / 'book.pdf').write_bytes(b'%PDF-1.4 partial')
    partial_before = (partial_folder / 'job.json').read_bytes()
    partial = load_job(partial_folder)
    assert partial['status'] == 'running' and not partial.get('damaged')
    assert (partial_folder / 'job.json').read_bytes() == partial_before


def test_missing_source_is_marked_damaged_and_keeps_record(tmp_path):
    ident = A
    folder = _folder(tmp_path, ident, input_name=None, job=_job(ident))
    original = (folder / 'job.json').read_bytes()
    job = _assert_damaged(load_job(folder), ident, 'missing-source')
    assert job['stage'] == '原始数据缺失' and '原始上传' in job['error']
    assert (folder / 'job.json.bak').read_bytes() == original
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8')) == job

    # 有原始文件的失败任务保持可继续；完成态不依赖原始上传文件。
    retryable = _folder(tmp_path, B, input_name='input.zip', input_bytes=b'PK\x03\x04',
                        job=_job(B, name='扫描.zip', status='cancelled', stage='已取消', error=None))
    assert load_job(retryable)['status'] == 'cancelled'
    assert not load_job(retryable).get('damaged')

    finished = _folder(tmp_path, C, input_name=None, job=_job(
        C, status='done', stage='转换完成', progress=100, error=None, report=_summary(_report())))
    loaded = load_job(finished)
    assert loaded['status'] == 'done' and not loaded.get('damaged')

    # 运行中的任务缺少原始文件：直接标记损坏，不再作为可续跑的中断任务。
    interrupted = _folder(tmp_path, D, input_name=None, job=_job(
        D, status='running', stage='整理图片', progress=20, error=None))
    job = _assert_damaged(load_job(interrupted), D, 'missing-source')
    assert job['status'] == 'failed'


def test_running_job_restart_via_jobs_marks_interrupted_unless_output_complete(tmp_path):
    root = tmp_path / 'jobs'
    root.mkdir()
    complete, partial = A, B
    for ident, with_output in ((complete, True), (partial, False)):
        folder = _folder(root, ident, job=_job(ident, status='running', stage='转换中', progress=50,
                                               error=None))
        if with_output:
            _output(folder, pages=2, title='合成书')

    from ebkit.web.jobs import Jobs

    jobs = Jobs(root)
    try:
        done = jobs.get(complete)
        assert done['status'] == 'done' and not done.get('damaged')
        assert done['report']['pages'] == 2
        interrupted = jobs.get(partial)
        assert interrupted['status'] == 'failed' and not interrupted.get('damaged')
        assert interrupted['stage'] == '处理已中断' and '继续' in interrupted['error']
        assert json.loads((root / partial / 'job.json.bak').read_text(encoding='utf-8'))['status'] == 'running'
        assert json.loads((root / partial / 'job.json').read_text(encoding='utf-8'))['status'] == 'failed'
    finally:
        jobs.close()


def test_startup_deep_checks_only_recovering_tasks(tmp_path, monkeypatch):
    root = tmp_path / 'jobs'
    root.mkdir()
    done, failed, cancelled, running = A, B, C, D
    for ident, status in ((done, 'done'), (failed, 'failed'), (cancelled, 'cancelled'), (running, 'running')):
        report = _summary(_report()) if status == 'done' else None
        folder = _folder(root, ident, job=_job(
            ident, status=status, stage='转换完成' if status == 'done' else '处理中',
            progress=100 if status == 'done' else 0,
            error=None if status in ('done', 'running') else '已结束', report=report))
        (folder / 'proof').mkdir()
        (folder / 'proof' / 'draft.json').write_text('{"revision": 1}', encoding='utf-8')
    # 给正常任务放入损坏的成品：启动加载不应读取或解压它们。
    (root / done / 'output').mkdir()
    (root / done / 'output' / 'report.json').write_text('{broken', encoding='utf-8')
    (root / done / 'output' / 'book.epub').write_bytes(b'not a zip')
    _output(root / failed, pages=3, title='已失败任务的旧成品')

    calls = []
    original = job_state._proven_done
    monkeypatch.setattr(job_state, '_proven_done',
                        lambda folder: calls.append(folder.name) or original(folder))
    for ident, status in ((done, 'done'), (failed, 'failed'), (cancelled, 'cancelled')):
        before = (root / ident / 'job.json').read_bytes()
        job = load_job(root / ident)
        assert job['status'] == status and not job.get('damaged'), ident
        assert (root / ident / 'job.json').read_bytes() == before
    assert calls == []

    job = load_job(root / running)
    assert calls == [running] and job['status'] == 'running' and not job.get('damaged')
    # 失败的旧任务即使留有完整成品，也不在启动时被提升或改写。
    assert json.loads((root / failed / 'job.json').read_text(encoding='utf-8'))['status'] == 'failed'


# ------------------------------------------------------------------ 写入、备份与字段兼容


def test_save_job_is_atomic_and_keeps_previous_valid_backup(tmp_path):
    ident = A
    folder = _folder(tmp_path, ident)
    queued = _job(ident, status='queued', stage='等待处理', error=None)
    running = {**queued, 'status': 'running', 'stage': '启动转换', 'progress': 10}
    done = _job(ident, status='done', stage='转换完成', progress=100, error=None,
                report=_summary(_report()))
    save_job(folder, queued)
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8')) == load_job(folder)
    assert not (folder / 'job.json.bak').exists()
    save_job(folder, running)
    assert json.loads((folder / 'job.json.bak').read_text(encoding='utf-8'))['status'] == 'queued'
    save_job(folder, running)
    assert json.loads((folder / 'job.json.bak').read_text(encoding='utf-8'))['status'] == 'running'
    save_job(folder, done)
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8'))['status'] == 'done'
    assert json.loads((folder / 'job.json.bak').read_text(encoding='utf-8'))['status'] == 'running'
    assert not list(folder.glob('.tmp-*'))
    assert set(p.name for p in folder.iterdir()) == {'input.pdf', 'job.json', 'job.json.bak'}

    before = ((folder / 'job.json').read_bytes(), (folder / 'job.json.bak').read_bytes())
    for invalid in ({**done, 'status': 'paused'}, {**done, 'id': B}, {**done, 'name': '../逃逸.pdf'}):
        with pytest.raises(ValueError):
            save_job(folder, invalid)
    assert ((folder / 'job.json').read_bytes(), (folder / 'job.json.bak').read_bytes()) == before

    with pytest.raises(ValueError):
        save_job(tmp_path / 'not-a-task', done)
    link = tmp_path / C
    link.symlink_to(folder)
    with pytest.raises(ValueError):
        save_job(link, done)


def test_save_preserves_invalid_primary_and_keeps_valid_backup(tmp_path):
    ident = A
    folder = _folder(tmp_path, ident)
    queued = _job(ident, status='queued', stage='等待处理', error=None)
    save_job(folder, queued)
    running = {**queued, 'status': 'running', 'stage': '启动转换'}
    save_job(folder, running)
    backup_before = (folder / 'job.json.bak').read_bytes()
    bad = b'{"id": "' + ident.encode() + b'", "status": '
    (folder / 'job.json').write_bytes(bad)

    done = _job(ident, status='done', stage='转换完成', progress=100, error=None,
                report=_summary(_report()))
    save_job(folder, done)
    assert (folder / 'job.json.damaged').read_bytes() == bad
    assert (folder / 'job.json.bak').read_bytes() == backup_before
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8'))['status'] == 'done'


def test_save_replaces_corrupt_backup_with_previous_valid_primary(tmp_path):
    ident = A
    folder = _folder(tmp_path, ident)
    queued = _job(ident, status='queued', stage='等待处理', error=None)
    save_job(folder, queued)
    (folder / 'job.json.bak').write_text('{broken', encoding='utf-8')
    running = {**queued, 'status': 'running', 'stage': '启动转换'}
    save_job(folder, running)
    assert json.loads((folder / 'job.json.bak').read_text(encoding='utf-8'))['status'] == 'queued'
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8'))['status'] == 'running'


def test_load_then_save_keeps_extension_fields_and_normalizes(tmp_path):
    ident = A
    legacy = {'id': ident, 'name': '旧书.pdf', 'status': 'failed', 'stage': '处理失败',
              'created_at': '2026-01-01T00:00:00+00:00', 'progress': 0, 'report': None,
              'error': '输入无效', 'legacy_extra': {'a': [1, 2]}, 'schema_hint': 'v1'}
    folder = _folder(tmp_path, ident, job=legacy)
    original = (folder / 'job.json').read_bytes()
    job = load_job(folder)
    assert job['legacy_extra'] == {'a': [1, 2]} and job['schema_hint'] == 'v1'
    assert job['local_reflow'] is False and job['incremental'] is False and job['refresh_pages'] == []
    save_job(folder, {**job, 'status': 'cancelled', 'stage': '已取消', 'error': None})
    saved = json.loads((folder / 'job.json').read_text(encoding='utf-8'))
    assert saved['status'] == 'cancelled' and saved['legacy_extra'] == {'a': [1, 2]}
    assert (folder / 'job.json.bak').read_bytes() == original


def test_incremental_fields_and_checkpoints_roundtrip(tmp_path):
    ident = A
    report = _report(pages=4, title='增量书', outline=[[1, '第一章', 1], [2, '第一节', 2]])
    job = _job(ident, name='增量书.pdf', status='done', stage='转换完成', progress=100, error=None,
               incremental=True, refresh_pages=[2, 4], report=_summary(report))
    folder = _folder(tmp_path, ident, job=job)
    loaded = load_job(folder)
    assert loaded['incremental'] is True and loaded['refresh_pages'] == [2, 4]
    assert loaded['report']['checkpoints'] == job['report']['checkpoints']
    save_job(folder, loaded)
    assert json.loads((folder / 'job.json').read_text(encoding='utf-8'))['incremental'] is True
    # 未完成任务尚未知道总页数，正整数页码列表可直接保存。
    active = _folder(tmp_path, B, job=_job(B, status='queued', stage='等待处理', error=None,
                                           incremental=True, refresh_pages=[1, 3]))
    assert load_job(active)['refresh_pages'] == [1, 3]


def test_non_task_directories_are_ignored(tmp_path):
    weird = tmp_path / 'not-a-task'
    weird.mkdir()
    (weird / 'job.json').write_text('{broken', encoding='utf-8')
    assert load_job(weird) is None
    assert (weird / 'job.json').read_text(encoding='utf-8') == '{broken'
    assert not (weird / 'job.json.damaged').exists()
    assert load_job(tmp_path / A) is None
    real = tmp_path / B
    real.mkdir()
    link = tmp_path / C
    link.symlink_to(real)
    assert load_job(link) is None


def test_damage_state_is_stable_and_does_not_grow_files(tmp_path):
    ident = A
    folder = _folder(tmp_path, ident, job=_job(ident, name='book.pdf'))
    raw = json.dumps(_job(ident, name='book.pdf')).encode('utf-8')[:30]
    (folder / 'job.json').write_bytes(raw)
    first = _assert_damaged(load_job(folder), ident, 'invalid-json')
    files = sorted(p.name for p in folder.iterdir())
    second = load_job(folder)
    assert second == first
    assert sorted(p.name for p in folder.iterdir()) == files
    # 已标记 damaged 的记录再次保存仍被接受，不会丢失隔离标记。
    save_job(folder, second)
    assert load_job(folder)['damaged'] is True
