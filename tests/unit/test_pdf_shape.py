"""ALG-06 页级/书级判定与抽样的单元测试（纯领域层，不需要 PyMuPDF）。"""

from __future__ import annotations

import pytest

from ebkit.core.classify.pdf_shape import (
    DEFAULT_THRESHOLDS,
    ShapeThresholds,
    classify_document,
    classify_page,
    is_full_page_image,
    plan_sample_pages,
)
from ebkit.core.enums import BookType, ContentOrigin, PageKind, TextLayerStatus
from ebkit.core.models.pdfstats import PageShapeStats


def stat(
    page: int,
    *,
    readable: bool = True,
    chars: int | None = 0,
    text_ratio: float | None = 0.0,
    img_ratio: float | None = 0.0,
    largest_img: float | None = None,
    garbled: float | None = 0.0,
) -> PageShapeStats:
    return PageShapeStats(
        pdf_page=page,
        readable=readable,
        text_chars=chars,
        text_area_ratio=text_ratio,
        img_cover_ratio=img_ratio,
        largest_image_cover_ratio=largest_img,
        garbled_ratio=garbled,
        page_area=595 * 842,
    )


# ------------------------------------------------------------------ 抽样规划


def test_sample_plan_includes_head_and_tail():
    pages = plan_sample_pages(1000)
    assert pages[0] == 1
    assert pages[-1] == 1000
    assert 1 in pages and 2 in pages and 3 in pages
    assert 999 in pages and 1000 in pages
    # 需求 6.2：不能只看第一页
    assert len(pages) > 10
    # 覆盖中部
    assert any(400 <= p <= 600 for p in pages)


@pytest.mark.parametrize("n", [1, 2, 3, 5, 24, 25, 29, 30, 1000, 5000])
def test_sample_plan_bounds(n: int):
    pages = plan_sample_pages(n)
    assert pages == tuple(sorted(set(pages)))
    assert all(1 <= p <= n for p in pages)
    assert len(pages) <= min(n, DEFAULT_THRESHOLDS.max_uniform_samples + 5)
    if n <= 5:
        assert set(pages) == set(range(1, n + 1))


def test_sample_plan_zero_pages():
    assert plan_sample_pages(0) == ()


# ------------------------------------------------------------------ 页级规则


def test_page_rule_unreadable():
    v = classify_page(stat(3, readable=False))
    assert v.kind is PageKind.UNREADABLE
    assert v.rule_id == "CLS-P0-unreadable"


def test_page_rule_image_only():
    v = classify_page(stat(1, chars=0, img_ratio=0.99, largest_img=0.99))
    assert v.kind is PageKind.IMAGE_ONLY


def test_page_rule_image_with_text_is_ocr_candidate():
    v = classify_page(stat(1, chars=1200, img_ratio=0.98, largest_img=0.98))
    assert v.kind is PageKind.IMAGE_WITH_TEXT


def test_page_rule_text_native():
    v = classify_page(stat(1, chars=2000, text_ratio=0.35))
    assert v.kind is PageKind.TEXT_NATIVE


def test_page_rule_blank():
    v = classify_page(stat(1, chars=0, img_ratio=0.0))
    assert v.kind is PageKind.BLANK


def test_page_rule_mixed_page():
    # 图像不满整页 + 文本面积很小（图注页）
    v = classify_page(stat(1, chars=40, text_ratio=0.005, img_ratio=0.5, largest_img=0.5))
    assert v.kind is PageKind.MIXED_PAGE


def test_page_rule_text_but_garbled_is_not_native():
    v = classify_page(stat(1, chars=3000, text_ratio=0.4, garbled=0.6))
    assert v.kind is not PageKind.TEXT_NATIVE


def test_full_page_image_from_union_of_strips():
    """整页被切成两条图像：并集覆盖也算整页图像。"""
    s = stat(1, chars=0, img_ratio=0.93, largest_img=0.47)
    assert is_full_page_image(s) is True


def test_full_page_image_threshold_is_injectable():
    s = stat(1, chars=0, img_ratio=0.80, largest_img=0.80)
    assert is_full_page_image(s) is False
    loose = ShapeThresholds(full_page_image_cover=0.75)
    assert is_full_page_image(s, loose) is True


# ------------------------------------------------------------------ 书级规则


def scan_pages(n: int, *, start: int = 1, ocr: bool = False) -> list[PageShapeStats]:
    return [
        stat(p, chars=800 if ocr else 0, img_ratio=0.98, largest_img=0.98)
        for p in range(start, start + n)
    ]


def native_pages(n: int, *, start: int = 1) -> list[PageShapeStats]:
    return [stat(p, chars=2000, text_ratio=0.3) for p in range(start, start + n)]


def test_doc_scan_dominant():
    v = classify_document(scan_pages(20, ocr=True), page_count=20)
    assert v.book_type == BookType.SCAN_PDF.value
    assert v.content_origin == ContentOrigin.SCAN.value
    assert v.text_layer_status == TextLayerStatus.OCR.value
    assert v.classification_confidence == pytest.approx(100.0)
    assert v.needs_review is False
    assert v.rule_id == "CLS-D1-scan-dominant"


def test_doc_native_dominant():
    v = classify_document(native_pages(20), page_count=20)
    assert v.book_type == BookType.NATIVE_PDF.value
    assert v.text_layer_status == TextLayerStatus.NATIVE.value
    assert v.needs_review is False


def test_doc_mixed_requires_review():
    stats = scan_pages(10, ocr=True) + native_pages(10, start=11)
    v = classify_document(stats, page_count=20)
    assert v.book_type == BookType.MIXED_PDF.value
    assert v.content_origin == ContentOrigin.MIXED.value
    assert v.needs_review is True
    assert v.classification_confidence <= DEFAULT_THRESHOLDS.mixed_confidence_cap
    assert "mixed_content" in v.flags


def test_doc_insufficient_samples_is_unknown_not_guess():
    v = classify_document([stat(1, readable=False), stat(2, readable=False)], page_count=2)
    assert v.book_type == BookType.UNKNOWN_PDF.value
    assert v.classification_confidence is None  # G-03：不猜、不写 0
    assert v.needs_review is True


def test_doc_all_blank_is_unknown():
    stats = [stat(p, chars=0, img_ratio=0.0) for p in range(1, 9)]
    v = classify_document(stats, page_count=8)
    assert v.book_type == BookType.UNKNOWN_PDF.value
    assert v.classification_confidence is None
    assert v.text_layer_status == TextLayerStatus.NONE.value


def test_doc_weak_dominant_flags_uncertainty():
    stats = native_pages(14) + [
        stat(p, chars=40, text_ratio=0.005, img_ratio=0.5, largest_img=0.5)
        for p in range(15, 21)
    ]
    v = classify_document(stats, page_count=20)
    assert v.rule_id == "CLS-D5-weak-dominant"
    assert v.book_type == BookType.NATIVE_PDF.value
    assert v.needs_review is True
    assert "classification_uncertain" in v.flags
    assert v.classification_confidence is not None


def test_doc_no_dominant_is_unknown():
    stats = [
        stat(p, chars=40, text_ratio=0.005, img_ratio=0.5, largest_img=0.5)
        for p in range(1, 21)
    ]
    v = classify_document(stats, page_count=20)
    assert v.rule_id == "CLS-D6-no-dominant"
    assert v.book_type == BookType.UNKNOWN_PDF.value
    assert v.classification_confidence is None


# --------------------------------------------------- CLS-D0 封面排除（真实校准）


def test_cover_images_do_not_downgrade_native_book():
    """原生书的整页图像封面/封底不得把全书拖成「弱主导」。"""
    stats = scan_pages(1) + native_pages(18, start=2) + scan_pages(1, start=20)
    v = classify_document(stats, page_count=20)
    assert v.book_type == BookType.NATIVE_PDF.value
    assert v.rule_id == "CLS-D2-native-dominant"
    assert v.excluded_cover_pages == (1, 20)
    assert "cover_pages_excluded" in v.flags
    assert v.needs_review is False
    # 证据保留：全量计数里仍能看到两页整页图像
    assert v.kind_counts_all.get("image_only") == 2


def test_body_image_pages_are_not_excluded():
    """正文中的整页图像必须留在分母内（不能被当作封面忽略）。"""
    stats = native_pages(10) + scan_pages(10, start=11)
    v = classify_document(stats, page_count=30)
    assert v.book_type == BookType.MIXED_PDF.value
    assert v.excluded_cover_pages == ()


def test_cover_exclusion_reverts_when_samples_too_few():
    stats = scan_pages(3)
    v = classify_document(stats, page_count=3)
    assert v.book_type == BookType.SCAN_PDF.value
    assert "cover_exclusion_reverted" in v.flags


def test_scan_book_stays_scan_after_cover_exclusion():
    v = classify_document(scan_pages(25, ocr=True), page_count=25)
    assert v.book_type == BookType.SCAN_PDF.value
    assert v.classification_confidence == pytest.approx(100.0)


# ------------------------------------------------------------------ 文本层规则


def test_text_layer_sparse_text_is_mixed_not_native():
    """28 页无文本 + 1 页原生文本 → 不能声称全书是原生文本层。"""
    stats = scan_pages(28) + native_pages(1, start=29)
    v = classify_document(stats, page_count=400)
    assert v.book_type == BookType.SCAN_PDF.value
    assert v.text_layer_status == TextLayerStatus.MIXED.value
    assert "CLS-T9-sparse-text" in v.explanation


def test_text_layer_none_when_no_text_at_all():
    v = classify_document(scan_pages(20), page_count=20)
    assert v.text_layer_status == TextLayerStatus.NONE.value


def test_text_layer_unusable_when_garbled():
    stats = [
        stat(p, chars=2000, text_ratio=0.3, garbled=0.5) for p in range(1, 21)
    ]
    v = classify_document(stats, page_count=20)
    assert v.text_layer_status == TextLayerStatus.UNUSABLE.value


def test_text_layer_unknown_when_all_unreadable():
    stats = [stat(p, readable=False) for p in range(1, 6)]
    v = classify_document(stats, page_count=5)
    assert v.text_layer_status == TextLayerStatus.UNKNOWN.value


def test_scan_pdf_can_have_ocr_layer_independent_of_type():
    """需求 2.2：形态与文本层是独立维度。"""
    v = classify_document(scan_pages(20, ocr=True), page_count=20)
    assert (v.book_type, v.text_layer_status) == (
        BookType.SCAN_PDF.value,
        TextLayerStatus.OCR.value,
    )


def test_explanation_and_counts_are_serializable():
    v = classify_document(scan_pages(20, ocr=True), page_count=20)
    data = v.to_json()
    assert data["rule_id"] == "CLS-D1-scan-dominant"
    assert data["explanation"]
    assert data["kind_ratios"]["image_with_text"] == 1.0
    # 首/末各 2 页整页图像被当作封面移出分母（CLS-D0），全量计数仍保留 20 页证据
    assert data["excluded_cover_pages"] == [1, 2, 19, 20]
    assert data["effective_samples"] == 16
    assert data["kind_counts_all"]["image_with_text"] == 20
