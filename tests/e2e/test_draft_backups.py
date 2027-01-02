"""Two real tabs in one Chromium context share the origin's localStorage."""
import json

import pytest

from tests.e2e.test_quality import IDENT, editor, pw  # noqa: F401

PREFIX = f'ebkit.proof.pending.v2:{IDENT}:'
LEGACY = f'ebkit.proof.pending.v1:{IDENT}'


def open_page(context, host, n):
    page = context.new_page()
    page.goto(f'{host}/proof/{IDENT}?page={n}')
    page.wait_for_selector('#paper:not([hidden])')
    page.uncheck('#autosave')
    return page


def draft_text(page):
    return page.locator('#blocks textarea').first


def backups(page):
    return page.evaluate('''prefix => Object.keys(localStorage).filter(k => k.startsWith(prefix))
                          .map(k => JSON.parse(localStorage.getItem(k)))''', PREFIX)


def wait_backup(page, content):
    page.wait_for_function('''([prefix, value]) => Object.keys(localStorage).some(k =>
      k.startsWith(prefix) && JSON.parse(localStorage.getItem(k)).draft.blocks[0].text === value)''',
                           arg=[PREFIX, content])


def save(page):
    with page.expect_response(lambda r: r.request.method == 'PUT' and r.url.endswith('/proof')) as response:
        page.click('#save')
    assert response.value.status == 200
    page.wait_for_selector('#state:not(.dirty)')


@pytest.fixture
def tabs(editor):
    example, host, _ = editor
    context = example.context.browser.new_context()
    context.set_default_timeout(10000)
    try:
        yield context, host
    finally:
        context.close()


def test_other_page_save_does_not_drop_local_changes_or_revert_book_metadata(tabs):
    context, host = tabs
    a, b = open_page(context, host, 1), open_page(context, host, 3)
    draft_text(a).fill('第 1 页待同步')
    wait_backup(a, '第 1 页待同步')
    draft_text(b).fill('第 3 页已修改')
    b.click('#metadata')
    b.fill('#book-name', '来自另一页的新书名')
    b.click('#book-form .dialog-foot .primary')
    save(b)
    assert [entry['page'] for entry in backups(a)] == [1]
    a.reload()
    a.click('#notice-action')
    assert draft_text(a).input_value() == '第 1 页待同步'
    assert a.inner_text('#title') == '来自另一页的新书名'
    save(a)
    assert backups(a) == []
    base = f'{host}/api/jobs/{IDENT}/proof'
    assert a.request.get(base + '/pages/3').json()['blocks'][0]['text'] == '第 3 页已修改'
    assert a.request.get(base).json()['title'] == '来自另一页的新书名'


def test_same_page_conflict_keeps_both_copies_and_only_offers_readonly_recovery(tabs):
    context, host = tabs
    a, b = open_page(context, host, 1), open_page(context, host, 1)
    draft_text(a).fill('甲的未保存文字')
    draft_text(b).fill('乙的校文')
    wait_backup(b, '乙的校文')
    wait_backup(a, '甲的未保存文字')
    assert len(backups(a)) == 2
    b.click('#undo')
    assert [s['draft']['blocks'][0]['text'] for s in backups(b)] == ['甲的未保存文字']
    draft_text(b).fill('乙的校文')
    save(b)
    with a.expect_response(lambda r: r.request.method == 'PUT') as response:
        a.click('#save')
    assert response.value.status == 409
    a.reload()
    a.wait_for_selector('#notice:not([hidden])')
    assert draft_text(a).input_value() == '乙的校文' and a.is_hidden('#notice-action')
    assert '冲突' in a.inner_text('#notice')
    a.click('#notice-view')
    assert '甲的未保存文字' in a.input_value('#backup-text')
    with a.expect_download() as downloaded:
        a.click('#backup-export')
    data = json.loads(downloaded.value.path().read_bytes())
    assert data['draft']['blocks'][0]['text'] == '甲的未保存文字'
    assert a.request.get(f'{host}/api/jobs/{IDENT}/proof').json()['revision'] == 5


def test_multiple_copies_discard_only_confirmed_unchanged_copy(tabs):
    context, host = tabs
    a, b = open_page(context, host, 1), open_page(context, host, 1)
    draft_text(a).fill('保存甲')
    wait_backup(a, '保存甲')
    draft_text(b).fill('保存乙')
    wait_backup(b, '保存乙')
    other = open_page(context, host, 1)
    assert other.locator('#notice-copies option').count() == 2
    other.click('#notice-dismiss')
    draft_text(b).fill('乙继续修改')
    wait_backup(b, '乙继续修改')
    other.click('#accept')
    pw.expect(other.locator('#error')).to_contain_text('未删除')
    assert len(backups(other)) == 2
    other.click('#notice-dismiss')
    other.click('#accept')
    pw.expect(other.locator('#notice-copies option')).to_have_count(1)
    assert [s['draft']['blocks'][0]['text'] for s in backups(other)] == ['保存甲']


@pytest.mark.parametrize('autosave', [True, False])
def test_no_false_backup_claim_when_storage_and_server_both_fail(editor, autosave):
    page, host, _ = editor
    if autosave:
        page.check('#autosave')
        page.fill('#autosave-delay', '1')
        page.press('#autosave-delay', 'Tab')
    page.evaluate('''() => {Storage.prototype.setItem = () => {
        throw new DOMException('Storage is full', 'QuotaExceededError');
    }}''')
    page.route('**/proof', lambda route: route.abort() if route.request.method == 'PUT' else route.continue_())
    draft_text(page).fill('仅在当前页面')
    if not autosave:
        page.click('#save')
    page.wait_for_selector('#error:not([hidden])')
    assert '本地备份失败' in page.inner_text('#error') and '已保留在本地' not in page.inner_text('#error')
    assert '仅在当前页面' in page.inner_text('#backup-warning') and backups(page) == []
    with page.expect_download() as downloaded:
        page.click('#backup-download')
    assert json.loads(downloaded.value.path().read_bytes())['draft']['blocks'][0]['text'] == '仅在当前页面'
    assert page.request.get(f'{host}/api/jobs/{IDENT}/proof').json()['revision'] == 4
    page.unroute('**/proof')
    save(page)
    assert page.is_hidden('#backup-warning') and page.is_hidden('#error')


def test_legacy_copy_after_reload_and_verified_offline_backup(editor):
    page, _, _ = editor
    page.evaluate('''key => {
      const copy = structuredClone(draft);
      copy.blocks[0].text = '旧版本的副本';
      delete copy.line_reviews;
      localStorage.setItem(key, JSON.stringify({page:1, revision:book.revision, draft:copy}));
    }''', LEGACY)
    page.reload()
    page.click('#notice-action')
    assert draft_text(page).input_value() == '旧版本的副本'
    wait_backup(page, '旧版本的副本')
    assert page.evaluate('key => localStorage.getItem(key)', LEGACY) is None
    page.route('**/proof', lambda r: r.abort())
    page.click('#save')
    pw.expect(page.locator('#error')).to_contain_text('已备份到此浏览器')
    assert page.is_hidden('#backup-warning')
    # A later write can silently fail even when the previous save was backed up.
    page.evaluate('() => {Storage.prototype.setItem = () => {}}')
    draft_text(page).fill('后续修改没有备份')
    page.wait_for_selector('#backup-warning:not([hidden])')
    assert '已备份到此浏览器' not in page.inner_text('#error')
    assert backups(page)[0]['draft']['blocks'][0]['text'] == '旧版本的副本'
