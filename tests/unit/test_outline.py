"""内置导航归纳（三态 has_builtin_toc、toc_validity）的单元测试。"""

from __future__ import annotations

from ebkit.core.enums import TocValidity, Tristate
from ebkit.core.outline import OutlineItem, summarize_outline


def item(page: int | None, *, level: int = 1, title: str = "章", kind: str = "internal_page"):
    return OutlineItem(level=level, title=title, pdf_page=page, target_kind=kind)


def test_no_outline_is_absent_and_false():
    s = summarize_outline([], page_count=100)
    assert s.toc_validity == TocValidity.ABSENT.value
    assert s.has_builtin_toc is Tristate.FALSE
    assert s.structure_present is Tristate.FALSE
    assert s.to_json()["has_builtin_toc"] is False


def test_check_failed_is_unknown_not_false():
    """G-03：检查失败必须是 null，不能写 false。"""
    s = summarize_outline(None, page_count=100, checked=False)
    assert s.toc_validity == TocValidity.UNKNOWN.value
    assert s.has_builtin_toc is Tristate.UNKNOWN
    assert s.to_json()["has_builtin_toc"] is None
    assert s.to_json()["toc_structure_present"] is None


def test_all_valid_targets():
    s = summarize_outline([item(1), item(5), item(99)], page_count=100)
    assert s.toc_validity == TocValidity.VALID.value
    assert s.has_builtin_toc is Tristate.TRUE
    assert (s.valid_targets, s.invalid_targets) == (3, 0)


def test_partial_when_some_targets_broken():
    s = summarize_outline([item(1), item(None), item(5)], page_count=100)
    assert s.toc_validity == TocValidity.PARTIAL.value
    assert s.has_builtin_toc is Tristate.TRUE
    assert s.invalid_targets == 1


def test_broken_when_no_valid_target():
    s = summarize_outline([item(None), item(None)], page_count=100)
    assert s.toc_validity == TocValidity.BROKEN.value
    # 结构存在但没有任何可用目标 → 不算「有有效导航」
    assert s.has_builtin_toc is Tristate.FALSE
    assert s.structure_present is Tristate.TRUE


def test_out_of_range_target_is_invalid():
    s = summarize_outline([item(1), item(500)], page_count=100)
    assert s.out_of_range_targets == 1
    assert s.toc_validity == TocValidity.PARTIAL.value


def test_external_targets_are_not_valid_internal():
    s = summarize_outline(
        [item(None, kind="uri"), item(None, kind="launch"), item(3)], page_count=100
    )
    assert s.external_targets == 2
    assert s.valid_targets == 1
    assert s.toc_validity == TocValidity.PARTIAL.value


def test_empty_titles_counted():
    s = summarize_outline([item(1, title="  "), item(2, title="正文")], page_count=10)
    assert s.empty_titles == 1
    assert s.sample_titles == ("正文",)


def test_max_level_and_json_shape():
    s = summarize_outline([item(1), item(2, level=3)], page_count=10)
    assert s.max_level == 3
    data = s.to_json()
    for key in (
        "checked",
        "items_total",
        "valid_targets",
        "invalid_targets",
        "external_targets",
        "out_of_range_targets",
        "empty_titles",
        "max_level",
        "toc_validity",
        "has_builtin_toc",
        "toc_structure_present",
        "sample_titles",
    ):
        assert key in data
