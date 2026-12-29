"""矩形并集与覆盖比的单元测试。"""

from __future__ import annotations

import pytest

from ebkit.core.classify.rects import coverage_ratio, union_area
from ebkit.core.models.pdfstats import Rect

PAGE = Rect.of(0, 0, 100, 100)


def test_rect_normalizes_corners():
    r = Rect.of(10, 20, 5, 8)
    assert (r.x0, r.y0, r.x1, r.y1) == (5, 8, 10, 20)
    assert r.area == pytest.approx(5 * 12)  # 宽 5 × 高 12


def test_union_disjoint_is_sum():
    res = union_area([Rect.of(0, 0, 10, 10), Rect.of(20, 20, 30, 30)])
    assert res.area == pytest.approx(200.0)


def test_union_overlap_counted_once():
    res = union_area([Rect.of(0, 0, 10, 10), Rect.of(5, 5, 15, 15)])
    # 100 + 100 - 25
    assert res.area == pytest.approx(175.0)


def test_union_nested():
    res = union_area([Rect.of(0, 0, 10, 10), Rect.of(2, 2, 4, 4)])
    assert res.area == pytest.approx(100.0)


def test_union_identical_duplicates():
    r = Rect.of(0, 0, 10, 10)
    assert union_area([r, r, r]).area == pytest.approx(100.0)


def test_union_ignores_zero_area():
    res = union_area([Rect.of(0, 0, 0, 10), Rect.of(0, 0, 10, 10)])
    assert res.area == pytest.approx(100.0)
    assert res.used == 1


def test_union_empty():
    res = union_area([])
    assert res.area == 0.0 and res.used == 0 and res.truncated is False


def test_union_truncates_to_largest():
    rects = [Rect.of(i, 0, i + 1, 1) for i in range(50)] + [Rect.of(0, 10, 100, 60)]
    res = union_area(rects, max_rects=1)
    assert res.truncated is True
    assert res.area == pytest.approx(100 * 50)  # 只保留最大的那个


def test_coverage_ratio_clips_to_page():
    ratio = coverage_ratio([Rect.of(-50, -50, 150, 150)], PAGE)
    assert ratio == pytest.approx(1.0)


def test_coverage_ratio_partial():
    ratio = coverage_ratio([Rect.of(0, 0, 50, 100)], PAGE)
    assert ratio == pytest.approx(0.5)


def test_coverage_ratio_two_half_strips_equals_full():
    ratio = coverage_ratio([Rect.of(0, 0, 100, 50), Rect.of(0, 50, 100, 100)], PAGE)
    assert ratio == pytest.approx(1.0)


def test_coverage_ratio_zero_area_page_is_none():
    assert coverage_ratio([Rect.of(0, 0, 1, 1)], Rect.of(0, 0, 0, 0)) is None


def test_coverage_ratio_no_rects_is_zero():
    assert coverage_ratio([], PAGE) == pytest.approx(0.0)
