"""Browser checks for idle autosave, crash recovery, redo and version history."""
from urllib.parse import urlsplit

import pytest

pw = pytest.importorskip('playwright.sync_api')
pytest.importorskip('uvicorn')
from tests.e2e.test_proof_regions import editor  # noqa: E402


def set_delay(page, seconds):
    page.fill('#autosave-delay', str(seconds))
    page.press('#autosave-delay', 'Tab')


def proof_url(page, suffix=''):
    base = page.url.split('?')[0]
    return base.replace('/proof/', '/api/jobs/') + '/proof' + suffix


def test_autosave_is_idle_focus_safe_and_history_restores(editor):
    page = editor
    puts = []
    page.on('request', lambda request: puts.append(request.post_data_json)
            if request.method == 'PUT' and request.url.endswith('/proof') else None)
    set_delay(page, 1)
    area = page.locator('#blocks textarea').first
    original = area.input_value()
    area.click()
    area.press('End')
    with page.expect_response(lambda response: response.request.method == 'PUT'
                              and response.url.endswith('/proof'), timeout=15000) as saved:
        page.keyboard.type(' 自动保存校验')
    body = saved.value.json()
    assert body['revision'] == 1 and body['blocks']
    page.wait_for_selector('#state:not(.dirty)')
    # Autosave neither moves focus nor collapses the caret, and does not re-render blocks.
    assert page.evaluate("document.activeElement === document.querySelector('#blocks textarea')")
    assert area.evaluate('el => el.selectionStart === el.value.length')
    assert area.input_value() == original + ' 自动保存校验'
    assert len(puts) == 1 and puts[0]['reason'] == '自动保存'
    page.wait_for_timeout(1600)  # Stable text must not trigger repeated saves.
    assert len(puts) == 1

    page.click('#history-open')
    page.wait_for_selector('#history-dialog[open]')
    pw.expect(page.locator('#history-list .history-item')).to_have_count(2)
    assert '当前版本 1' in page.locator('#history-current').inner_text()
    pw.expect(page.locator('#history-diff')).to_contain_text('版本 0 与当前版本 1')
    pw.expect(page.locator('#history-diff .history-block.modified').first).to_be_visible()

    # Restore page 1 to the baseline -> new revision 2, only that page is affected.
    page.locator('.history-page-head button').click()
    page.wait_for_selector('.history-confirm:not([hidden])')
    page.click('.history-confirm-yes')
    pw.expect(page.locator('#history-list .history-item')).to_have_count(3, timeout=15000)
    pw.expect(page.locator('#history-diff')).to_contain_text('完全相同', timeout=15000)
    assert page.locator('#blocks textarea').first.input_value() == original
    assert page.request.get(proof_url(page, '/pages/1')).json()['blocks'][0]['text'] == original

    # Restore the whole draft to version 1 -> revision 3 brings the autosaved text back.
    page.locator('#history-list .history-item[data-revision="1"]').click()
    pw.expect(page.locator('#history-diff .history-block.modified').first).to_be_visible()
    page.locator('#history-diff-head button').click()
    page.wait_for_selector('.history-confirm:not([hidden])')
    page.click('.history-confirm-yes')
    pw.expect(page.locator('#history-list .history-item')).to_have_count(4, timeout=15000)
    pw.expect(page.locator('#history-status')).to_contain_text('已恢复整稿至版本 1')
    pw.expect(page.locator('#history-diff')).to_contain_text('完全相同', timeout=15000)
    assert page.locator('#blocks textarea').first.input_value() == original + ' 自动保存校验'
    assert page.request.get(proof_url(page)).json()['revision'] == 3
    page.locator('#history-dialog .dialog-head button').click()
    assert not page.locator('#history-dialog').evaluate('el => el.open')

    # Redo is available for editor changes; new edits clear the redo branch.
    page.locator('#autosave').uncheck()
    area = page.locator('#blocks textarea').first
    area.click()
    area.press('End')
    page.keyboard.type(' 撤销重做')
    assert page.locator('#redo').is_disabled()
    page.click('#undo')
    assert page.locator('#blocks textarea').first.input_value() == original + ' 自动保存校验'
    assert page.locator('#redo').is_enabled()
    page.click('#redo')
    assert page.locator('#blocks textarea').first.input_value() == original + ' 自动保存校验 撤销重做'
    page.click('#undo')
    page.keyboard.press('Control+Shift+z')
    assert page.locator('#blocks textarea').first.input_value() == original + ' 自动保存校验 撤销重做'
    area = page.locator('#blocks textarea').first
    area.click()
    area.press('End')
    page.keyboard.type(' 新分支')
    assert page.locator('#redo').is_disabled()
    # A same-page manual save keeps undo/redo branches, matching autosave behaviour.
    page.click('#save')
    page.wait_for_selector('#state:not(.dirty)')
    assert page.locator('#undo').is_enabled()
    page.click('#undo')
    assert page.locator('#blocks textarea').first.input_value() == original + ' 自动保存校验 撤销重做'
    assert page.locator('#redo').is_enabled()
    page.click('#redo')
    assert page.locator('#blocks textarea').first.input_value() == original + ' 自动保存校验 撤销重做 新分支'


def test_pending_backup_notice_clean_undo_and_validation_pause(editor):
    page = editor
    page.locator('#autosave').uncheck()
    ident = urlsplit(page.url).path.split('/')[2]
    prefix = f'ebkit.proof.pending.v2:{ident}:1:'

    def local_drafts():
        return page.evaluate('prefix => Object.keys(localStorage).filter(k => k.startsWith(prefix))'
                             '.map(k => JSON.parse(localStorage.getItem(k)))', prefix)
    area = page.locator('#blocks textarea').first
    original = area.input_value()
    area.click()
    area.press('End')
    page.keyboard.type(' 本地未同步')
    page.wait_for_timeout(600)
    assert [item['page'] for item in local_drafts()] == [1]

    # Reloading prefers the server's latest save and clearly reports unsynced local edits.
    page.reload()
    page.wait_for_selector('#paper:not([hidden])')
    page.wait_for_selector('#notice:not([hidden])')
    notice = page.locator('#notice').inner_text()
    assert '未同步' in notice and '版本 0' in notice
    assert page.locator('#notice-action').inner_text() == '载入本地修改'
    assert area.input_value() == original
    page.click('#notice-action')
    assert page.locator('#notice').is_hidden()
    assert area.input_value() == original + ' 本地未同步'
    # Undoing back to the saved baseline drops the stale local copy instead of resurrecting it.
    page.click('#undo')
    page.wait_for_selector('#state:not(.dirty)')
    assert area.input_value() == original
    assert local_drafts() == []
    page.reload()
    page.wait_for_selector('#paper:not([hidden])')
    assert page.locator('#notice').is_hidden()

    # Saving the restored local edit clears the backup and persists it server-side.
    area = page.locator('#blocks textarea').first
    area.click()
    area.press('End')
    page.keyboard.type(' 第二次')
    page.wait_for_timeout(600)
    page.reload()
    page.wait_for_selector('#paper:not([hidden])')
    page.wait_for_selector('#notice:not([hidden])')
    page.click('#notice-action')
    page.click('#save')
    page.wait_for_selector('#state:not(.dirty)')
    assert local_drafts() == []
    page.reload()
    page.wait_for_selector('#paper:not([hidden])')
    assert page.locator('#notice').is_hidden()
    assert page.locator('#blocks textarea').first.input_value() == original + ' 第二次'

    # Invalid empty text pauses autosave with a message while keeping focus and local input.
    page.locator('#autosave').check()
    set_delay(page, 1)
    area = page.locator('#blocks textarea').first
    area.fill('')
    page.wait_for_selector('#error:not([hidden])', timeout=10000)
    pw.expect(page.locator('#error')).to_contain_text('文字为空')
    assert area.evaluate('el => document.activeElement === el')
    assert '未保存' in page.locator('#state').inner_text()
    area.type('修复后的文字')
    page.wait_for_selector('#state:not(.dirty)', timeout=10000)
    pw.expect(page.locator('#error')).to_be_hidden()
    assert page.locator('#blocks textarea').first.input_value() == '修复后的文字'


def test_two_tabs_conflict_preserves_local_edits_and_server_draft(editor):
    page = editor
    page.locator('#autosave').uncheck()
    other = page.context.browser.new_page()
    other.set_default_timeout(12000)
    other.goto(page.url)
    other.wait_for_selector('#paper:not([hidden])')
    other.locator('#autosave').uncheck()
    area_page = page.locator('#blocks textarea').first
    area_other = other.locator('#blocks textarea').first
    area_page.click()
    area_page.press('End')
    page.keyboard.type(' 甲')
    area_other.click()
    area_other.press('End')
    other.keyboard.type(' 乙')
    other.click('#save')
    other.wait_for_selector('#state:not(.dirty)')
    with page.expect_response(lambda response: response.request.method == 'PUT'
                              and response.url.endswith('/proof')) as response:
        page.click('#save')
    assert response.value.status == 409
    page.wait_for_selector('#error:not([hidden])')
    error = page.locator('#error').inner_text()
    assert '版本冲突' in error or '已更新' in error
    assert page.locator('#state').inner_text() == '版本冲突'
    # Local edits stay in the editor; the newer server draft is never overwritten.
    assert area_page.input_value().endswith(' 甲')
    assert page.locator('#history-open').is_disabled()
    blocks = page.request.get(proof_url(page, '/pages/1')).json()['blocks']
    text = '\n'.join(block['text'] for block in blocks)
    assert '乙' in text and '甲' not in text
    assert page.request.get(proof_url(page)).json()['revision'] == 1
    other.close()


def test_phone_layout_keeps_title_save_status_and_actions_readable(editor):
    page = editor
    page.set_viewport_size({'width': 390, 'height': 844})
    page.locator('#autosave').uncheck()
    area = page.locator('#blocks textarea').first
    area.click()
    area.press('End')
    page.keyboard.type(' 未保存')
    page.wait_for_selector('#state.dirty')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    state = page.locator('#state')
    assert state.is_visible() and '未保存' in state.inner_text()
    topbar = page.locator('.topbar').bounding_box()
    status = state.bounding_box()
    metadata = page.locator('#metadata').bounding_box()
    assert status['x'] >= 0 and status['x'] + status['width'] <= topbar['x'] + topbar['width'] + 1
    # The save status keeps its own row above the action buttons on a phone.
    assert status['y'] + status['height'] <= metadata['y'] + 1
    title = page.locator('#title').bounding_box()
    assert title['x'] + title['width'] <= topbar['x'] + topbar['width'] + 1
    for selector in ('#metadata', '#history-open', '#quality-open', '#batch-open', '#save', '#export'):
        box = page.locator(selector).bounding_box()
        assert box['x'] >= 0 and box['x'] + box['width'] <= 390 + 1, selector
    pager = page.locator('#pager').bounding_box()
    review = page.locator('.review').bounding_box()
    assert pager['x'] + pager['width'] <= review['x'] + 1
    assert page.locator('#autosave').is_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
