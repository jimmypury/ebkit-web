"""逐行校验使用校订器现有草稿、撤销和保存链路。"""
import json

import pytest

from .test_quality import IDENT, blk, editor  # noqa: F401


@pytest.fixture
def review(editor):
    page, _, home = editor
    path = home / 'jobs' / IDENT / 'output' / 'semantic' / '1.json'
    original = json.loads(path.read_text('utf-8'))
    blocks = [blk('p1-b1', text='开头。河琉深3米。水温很低。结尾。'),
              blk('p1-b2', text='相同。相同。'), blk('p1-b3', text='原生文字。'),
              dict(blk('p1-b4', text='手动校订。'), text_edited=True),
              dict(blk('p1-b5', text='排除。'), excluded=True)]
    lines = []

    def line(text, block, flags, **kwargs):
        lines.append(dict(id=f'p1-l{len(lines) + 1}', block_id=f'p1-b{block}' if block else None,
                          text=text, original_text=text, flags=flags, box=[70, 75, 740, 120], **kwargs))

    line('河琉深3米。', 1, ['low_character', 'digit_conflict'], confidence=.95, engine='rapidocr',
         candidate='河流深5米。', candidate_engine='test', characters=[
             dict(index=0, text='河', confidence=.99, box=[70, 75, 115, 120]),
             dict(index=1, text='琉', confidence=.42, box=[115, 75, 160, 120])])
    line('水温很低。', 1, ['low_confidence'], confidence=.7)
    line('相同。', 2, ['unmatched'], candidate='另一句。')
    line('原生文字。', 3, [], engine='pdf', confidence=None)
    line('遗漏文字。', None, ['weak_detection'])
    line('手动校订。', 4, ['suspicious'])
    line('排除。', 5, ['suspicious'])
    original.update(schema=2, blocks=blocks, lines=lines)
    path.write_text(json.dumps(original, ensure_ascii=False), 'utf-8')
    page.reload()
    page.wait_for_selector('#paper:not([hidden])')
    page.click('#line-review-open')
    return page


def test_line_review_edit_save_and_undo(review):
    page = review
    assert page.locator('#line-review-dialog').evaluate('el => el.clientWidth >= el.scrollWidth')
    assert page.inner_text('#lr-original .lr-low') == '琉'
    assert '42%' in page.inner_text('#lr-score')
    page.press('#lr-original .lr-low', 'ArrowUp')
    assert '99%' in page.inner_text('#lr-score')
    assert page.locator('#lr-candidate mark').all_text_contents() == ['流', '5']
    assert page.locator('#lr-canvas').evaluate('el => el.width > 0 && el.height > 0')
    page.click('#lr-plus')
    assert page.inner_text('#lr-fit') == '150%'
    page.click('#lr-adopt')
    assert '已修正' in page.inner_text('#lr-summary')
    page.click('#lr-next')
    page.fill('#lr-input', '水温$&低。')
    page.press('#lr-input', 'ArrowLeft')
    assert page.input_value('#lr-line') == 'p1-l2'
    page.press('#lr-input', 'Control+Enter')
    page.click('#lr-close')
    assert page.input_value('#blocks .block:first-child textarea') == '开头。河流深5米。水温$&低。结尾。'
    page.click('#undo')
    assert page.input_value('#blocks .block:first-child textarea') == '开头。河流深5米。水温很低。结尾。'
    page.click('#redo')
    with page.expect_response(lambda r: r.request.method == 'PUT' and r.url.endswith('/proof')) as saved:
        page.click('#save')
    assert saved.value.status == 200
    assert saved.value.json()['line_reviews'] == {'p1-l1': 'corrected', 'p1-l2': 'corrected'}
    page.reload()
    page.click('#line-review-open')
    assert '已修正' in page.inner_text('#lr-summary')
    page.click('#lr-clear')
    assert '未复核' in page.inner_text('#lr-summary')
    assert page.evaluate('proofTools.snapshot().blocks[0].text') == '开头。河流深5米。水温$&低。结尾。'


def test_line_review_navigation_guards_and_phone(review):
    page = review
    page.keyboard.press('ArrowRight')
    assert page.input_value('#lr-line') == 'p1-l2'
    page.fill('#lr-threshold', '65')
    page.press('#lr-threshold', 'Tab')
    assert 'p1-l2' not in page.locator('#lr-line option').evaluate_all('items => items.map(i => i.value)')
    page.select_option('#lr-line', 'p1-l3')
    assert page.locator('#lr-adopt').is_hidden()
    assert '多处' in page.inner_text('#lr-help')
    for line in ('p1-l6', 'p1-l7'):
        page.select_option('#lr-line', line)
        assert page.locator('#lr-input').get_attribute('readonly') is not None
    page.click('#lr-locate')
    assert page.evaluate('proofTools.snapshot().current') == 'p1-b5'
    page.set_viewport_size({'width': 360, 'height': 740})
    page.evaluate("ebkitLineReview.open('p1-l4')")
    assert '未提供分数' in page.inner_text('#lr-source')
    assert page.locator('#line-review-dialog .dialog-content').evaluate('el => el.clientWidth >= el.scrollWidth')
    page.click('#lr-confirm')
    assert '已确认' in page.inner_text('#lr-summary')
    page.click('#line-review-dialog [data-view=pending]')
    page.select_option('#lr-line', 'p1-l5')
    page.click('#lr-apply')
    assert page.evaluate("proofTools.snapshot().blocks.filter(b => b.text === '遗漏文字。').length") == 1
    page.click('#line-review-dialog [data-view=all]')
    page.select_option('#lr-line', 'p1-l5')
    assert page.locator('#lr-apply').is_hidden()
    page.select_option('#lr-line', 'p1-l1')
    page.click('#lr-ignore')
    assert page.evaluate("proofTools.snapshot().line_reviews['p1-l1']") == 'ignored'


def test_line_review_protects_input_and_stale_blocks(review):
    page = review
    page.fill('#lr-input', '改字⟦公式1⟧')
    page.click('#lr-apply')
    assert '行内标记' in page.inner_text('#lr-error')
    page.fill('#lr-input', '我的改字')
    page.once('dialog', lambda d: d.dismiss())
    page.click('#lr-next')
    assert page.input_value('#lr-input') == '我的改字'
    page.evaluate('''() => {
        const {page, blocks} = proofTools.snapshot();
        const expected = blocks[0];
        proofTools.edit({page, blockId: expected.id, expected, patch: {text: expected.text + '⟦公式1⟧'}});
    }''')
    page.click('#lr-apply')
    assert '变化' in page.inner_text('#lr-error')
    assert page.input_value('#lr-input') == '我的改字'
    page.once('dialog', lambda d: d.accept())
    page.click('#lr-close')
    page.click('#line-review-open')
    assert '行内标记' in page.inner_text('#lr-help')
    assert page.locator('#lr-adopt').is_hidden()
    assert page.evaluate('proofTools.snapshot().blocks[0].text') == '开头。河琉深3米。水温很低。结尾。⟦公式1⟧'


def test_quality_jump_to_specific_line_and_pending_filter(review):
    page = review
    page.click('#lr-close')
    page.click('#quality-open')
    item = page.locator('#quality-list [data-line-id="p1-l2"]')
    assert '第 2 行' in item.inner_text()
    item.locator('.quality-jump').click()
    assert page.input_value('#lr-line') == 'p1-l2'
    page.click('#lr-confirm')
    page.click('#lr-close')
    page.click('#save')
    page.click('#quality-open')
    page.wait_for_selector('#quality-list [data-line-id="p1-l2"][data-review-status="confirmed"]')
    page.check('#quality-unreviewed')
    assert item.count() == 0
    assert page.locator('#quality-list [data-line-id="p1-l1"]').count() == 1


def test_line_review_legacy(editor):
    page, _, _ = editor
    page.click('#line-review-open')
    assert '重新转换' in page.inner_text('#lr-empty')
    assert page.locator('#lr-actions').is_hidden()


def test_quality_window_crosses_hundreds_of_issues(editor):
    page, _, home = editor
    path = home / 'jobs' / IDENT / 'output' / 'semantic' / '1.json'
    original = json.loads(path.read_bytes())
    original['schema'] = 2
    original['lines'] = [dict(id=f'p1-l{i}', text='校验', confidence=.6, flags=['low_confidence'],
                              box=[50, 60, 680, 110]) for i in range(1, 250)]
    path.write_text(json.dumps(original), 'utf-8')
    page.reload()  # The fixture had already opened the old page before we supplied these lines.
    page.wait_for_selector('#paper:not([hidden])')
    page.click('#quality-open')
    page.wait_for_selector('#quality-window:visible')
    assert page.locator('.quality-row').count() == 100
    page.locator('.quality-item').last.press('ArrowDown')
    assert page.input_value('#quality-window') == '100'
    page.click('#quality-prev')
    assert page.input_value('#quality-window') == '0'
    page.select_option('#quality-window', '200')
    assert 49 <= page.locator('.quality-row').count() < 100
    page.locator('[data-line-id="p1-l249"] .quality-jump').click()
    assert page.input_value('#lr-line') == 'p1-l249'
