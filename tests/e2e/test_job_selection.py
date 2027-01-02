"""Home-page bulk actions against temporary local tasks and controlled job transitions."""
from zipfile import ZipFile

import pytest

from tests.e2e.test_quality import IDENT, editor, pw  # noqa: F401


def task(index, status='done', **extra):
    return dict(id=f'{index:032x}', name=f'示例 {index}.pdf', status=status,
                report={'pages': 3, 'bookmarks': 1, 'text_pages': 3} if status == 'done' else None,
                progress=20 if status == 'running' else 0, **extra)


@pytest.fixture
def mixed(editor):
    page, host, _ = editor
    jobs = [task(1), task(2, 'running'), task(3, 'failed'), task(4, 'cancelled', local_reflow=True),
            task(5, 'failed', damaged=True), task(6, local_reflow=True)]
    mutations = []
    config = page.request.get(host + '/api/settings').json()
    config['decision'].update(enabled=True, model='sample-model')
    page.route('**/api/settings', lambda route: route.fulfill(json=config))
    page.route('**/api/jobs', lambda route: route.fulfill(json={'jobs': jobs}))

    def change(route):
        req = route.request
        ident, _, action = req.url.split('/api/jobs/')[1].partition('/')
        job = next(j for j in jobs if j['id'] == ident)
        mutations.append((ident, action or 'delete', req.headers, req.post_data_json if req.post_data else {}))
        if req.method == 'DELETE':
            if ident == task(3)['id']:
                return route.fulfill(status=409, json={'detail': '正在导出'})
            jobs.remove(job)
            return route.fulfill(json={'ok': True})
        if action in ('incremental', 'reflow'):
            job = task(100 + len(mutations), 'queued')
            jobs.append(job)
        else:
            job['status'] = 'cancelled' if action == 'cancel' else 'queued'
        route.fulfill(json=job)

    page.route('**/api/jobs/**', change)
    page.goto(host)
    page.wait_for_selector('#mode.ready')
    pw.expect(page.locator('.job-check')).to_have_count(6)
    return page, jobs, mutations


def test_select_range_filter_refresh_and_clear(mixed):
    p, jobs, calls = mixed
    check, all_jobs = p.locator('.job-check'), p.locator('#select-all')
    assert p.is_hidden('#bulk-bar')
    check.first.check()
    assert all_jobs.evaluate('e => e.indeterminate')
    check.nth(3).click(modifiers=['Shift'])
    assert p.inner_text('#selected-count') == '已选 4 项'
    assert p.locator('#jobs li.selected').count() == 4
    jobs[1]['progress'] = 44
    jobs.reverse()
    p.click('#refresh')
    p.wait_for_selector('.meta:has-text("44%")')
    assert p.locator('#jobs li.selected').count() == 4
    assert check.last.is_checked() and not check.first.is_checked()
    p.select_option('#filter', 'done')
    assert p.inner_text('#selected-count') == '已选 1 项'
    all_jobs.check()
    assert p.locator('.job-check:checked').count() == 2 and all_jobs.is_checked()
    p.select_option('#filter', 'all')
    assert p.locator('.job-check:checked').count() == 2 and all_jobs.evaluate('e => e.indeterminate')
    p.click('#clear-selection')
    assert p.is_hidden('#bulk-bar') and not all_jobs.is_checked() and not calls


def test_mixed_delete_partial_failure_and_mobile(mixed):
    p, jobs, calls = mixed
    p.set_viewport_size({'width': 360, 'height': 740})
    p.tap('#select-all')
    assert p.is_visible('[data-bulk=cancel]') and '5' in p.inner_text('[data-bulk=delete]')
    assert p.evaluate('document.documentElement.scrollWidth <= innerWidth')
    p.tap('[data-bulk=delete]')
    assert p.locator('#bulk-names li').count() == 5
    assert '无法撤销' in p.inner_text('#bulk-description') and '示例 2.pdf' not in p.inner_text('#bulk-names')
    p.tap('#bulk-back')
    assert not calls and len(jobs) == 6
    p.evaluate('localStorage.setItem("ebkit.proof.pending.v1:" + "1".padStart(32,"0"), "draft")')
    for number in (1, 3):
        p.evaluate('''id => {
          localStorage.setItem(`ebkit.proof.pending.v2:${id}:1:first`, 'draft');
          localStorage.setItem(`ebkit.proof.pending.v2:${id}:2:second`, 'draft');
        }''', task(number)['id'])
    p.tap('[data-bulk=delete]')
    p.tap('#bulk-confirm')
    pw.expect(p.locator('#bulk-status')).to_contain_text('已删除 4 项')
    assert len(calls) == 5 and all(row[0] != task(2)['id'] for row in calls)
    assert '正在导出' in p.inner_text('#bulk-issues')
    assert p.locator('.job-check:checked').count() == 2
    assert p.evaluate('localStorage.getItem("ebkit.proof.pending.v1:" + "1".padStart(32,"0"))') is None
    assert p.evaluate('id => Object.keys(localStorage).filter(k => k.includes(id)).length', task(1)['id']) == 0
    assert p.evaluate('id => Object.keys(localStorage).filter(k => k.includes(id)).length', task(3)['id']) == 2
    p.tap('[data-bulk=cancel]')
    p.tap('#bulk-confirm')
    pw.expect(p.locator('#bulk-status')).to_contain_text('已请求取消 1 项')
    assert calls[-1][:2] == (task(2)['id'], 'cancel')


def test_retry_and_incremental_require_remote_consent(mixed):
    p, jobs, calls = mixed
    p.check('#select-all')
    p.click('[data-bulk=retry]')
    assert p.locator('#bulk-names li').count() == 2  # Damaged records cannot be resumed.
    assert 'sample-model' in p.inner_text('#bulk-policy') and '计费' in p.inner_text('#bulk-policy')
    p.keyboard.press('Escape')
    assert not calls
    p.click('[data-bulk=retry]')
    p.click('#bulk-confirm')
    pw.expect(p.locator('#bulk-status')).to_contain_text('已提交 2 项')
    first, local = calls
    assert first[1] == 'retry' and first[2]['x-ebkit-confirm-remote'] == '1'
    assert first[2]['x-ebkit-settings'] and 'x-ebkit-confirm-remote' not in local[2]
    p.select_option('#filter', 'done')
    p.click('[data-bulk=incremental]')
    p.fill('#bulk-pages', '1-4')
    p.click('#bulk-confirm')
    assert len(calls) == 2 and p.is_visible('#bulk-dialog')
    p.fill('#bulk-pages', '2, 3')
    p.click('#bulk-confirm')
    p.wait_for_selector('#bulk-bar', state='hidden')
    assert [entry[3] for entry in calls[2:]] == [{'pages': '2, 3', 'confirm_remote': True},
                                                  {'pages': '2, 3', 'confirm_remote': False}]
    assert [j['status'] for j in jobs[:2]] == ['done', 'running']


def test_stale_confirmation_does_not_delete_changed_or_new_tasks(mixed):
    p, jobs, calls = mixed
    p.locator('.job-check').first.check()
    p.click('[data-bulk=delete]')
    jobs[0] = task(1, 'running')
    jobs.insert(0, task(7))
    p.evaluate('refresh(true)')
    p.click('#bulk-confirm')
    pw.expect(p.locator('#bulk-issues')).to_contain_text('状态已变化')
    assert not calls and len(jobs) == 7


def test_upload_failures_are_removed_only_from_browser(editor):
    page, host, _ = editor
    page.goto(host)
    page.wait_for_selector('#mode.ready')
    page.set_input_files('#files', [dict(name=f'invalid{i}.txt', mimeType='text/plain', buffer=b'bad')
                                    for i in (1, 2)])
    page.select_option('#filter', 'failed')
    page.check('#select-all')
    assert page.is_hidden('[data-bulk=retry]') and page.is_hidden('[data-bulk=download]')
    page.click('[data-bulk=delete]')
    page.click('#bulk-confirm')
    pw.expect(page.locator('#bulk-status')).to_contain_text('已删除 2 项')
    assert page.is_disabled('#select-all') and page.is_hidden('#bulk-bar')
    assert [j['id'] for j in page.request.get(host + '/api/jobs').json()['jobs']] == [IDENT]


def test_real_reflow_archive_and_delete_on_temporary_library(editor):
    page, host, home = editor
    page.goto(host)
    page.wait_for_selector('#mode.ready')
    page.check('#select-all')
    page.click('[data-bulk=reflow]')
    page.click('#bulk-confirm')
    pw.expect(page.locator('.proof-link')).to_have_count(2, timeout=45000)
    page.check('#select-all')
    page.click('[data-bulk=download]')
    page.select_option('#bulk-format', 'pdf')
    with page.expect_download() as downloaded:
        page.click('#bulk-confirm')
    with ZipFile(downloaded.value.path()) as archive:
        assert len(archive.namelist()) == 2
        assert all(name.endswith('.pdf') and archive.read(name).startswith(b'%PDF-') for name in archive.namelist())
    assert page.locator('.job-check:checked').count() == 2
    page.click('[data-bulk=delete]')
    page.click('#bulk-confirm')
    pw.expect(page.locator('#bulk-status')).to_contain_text('已删除 2 项')
    assert page.is_visible('#empty') and not any((home / 'jobs').iterdir())
