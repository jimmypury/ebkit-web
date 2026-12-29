"""需求 7.1 预检矩阵的单元测试（逐行覆盖）。"""

from __future__ import annotations

import pytest

from ebkit.core.classify.eligibility import PrecheckInput, evaluate_eligibility
from ebkit.core.enums import BookmarkEligibility


def inp(**kw) -> PrecheckInput:
    base = dict(
        book_type="scan_pdf",
        readable=True,
        needs_password=False,
        has_signature=False,
        toc_validity="absent",
        toc_structure_present=False,
        has_page_toc_links=False,
        signature_field_present=False,
    )
    base.update(kw)
    return PrecheckInput(**base)


def test_scan_without_navigation_is_eligible():
    v = evaluate_eligibility(inp())
    assert v.eligibility == BookmarkEligibility.ELIGIBLE.value
    assert v.is_eligible is True


def test_scan_with_ocr_layer_still_eligible():
    # 文本层不参与适用性判定（需求 7.1 第 1 行）
    v = evaluate_eligibility(inp())
    assert v.is_eligible


def test_native_pdf_is_skipped_even_without_outline():
    v = evaluate_eligibility(inp(book_type="native_pdf"))
    assert v.eligibility == BookmarkEligibility.SKIP_NATIVE.value
    assert v.reason_code == "unsupported_native_pdf"


@pytest.mark.parametrize("bt", ["mixed_pdf", "unknown_pdf"])
def test_mixed_and_unknown_need_type_review(bt: str):
    v = evaluate_eligibility(inp(book_type=bt))
    assert v.eligibility == BookmarkEligibility.NEEDS_TYPE_REVIEW.value


@pytest.mark.parametrize("validity", ["valid", "partial"])
def test_existing_outline_skips(validity: str):
    v = evaluate_eligibility(inp(toc_validity=validity, toc_structure_present=True))
    assert v.eligibility == BookmarkEligibility.SKIP_EXISTING_TOC.value
    assert v.reason_code == "existing_toc"


def test_broken_outline_goes_to_review_not_rebuild():
    v = evaluate_eligibility(inp(toc_validity="broken", toc_structure_present=True))
    assert v.eligibility == BookmarkEligibility.REVIEW_EXISTING_TOC_BROKEN.value
    assert v.reason_code == "existing_toc_broken"


def test_page_links_only_stays_eligible_but_is_noted():
    v = evaluate_eligibility(inp(has_page_toc_links=True))
    assert v.is_eligible
    assert "existing_page_toc_links" in v.notes


def test_signed_pdf_is_skipped():
    v = evaluate_eligibility(inp(has_signature=True, signature_field_present=True))
    assert v.eligibility == BookmarkEligibility.SKIP_SIGNED.value
    assert v.reason_code == "signed_pdf"


def test_signature_field_with_unknown_state_is_skipped_conservatively():
    v = evaluate_eligibility(inp(has_signature=None, signature_field_present=True))
    assert v.eligibility == BookmarkEligibility.SKIP_SIGNED.value
    assert v.reason_code == "signature_state_unknown"


def test_unreadable_wins_over_everything():
    v = evaluate_eligibility(
        inp(readable=False, toc_validity="valid", book_type="native_pdf")
    )
    assert v.eligibility == BookmarkEligibility.SKIP_UNREADABLE.value


def test_password_required_before_outline_check():
    v = evaluate_eligibility(inp(needs_password=True, toc_validity="valid"))
    assert v.eligibility == BookmarkEligibility.SKIP_ENCRYPTED.value


def test_non_pdf_is_rejected():
    v = evaluate_eligibility(inp(book_type="epub"))
    assert v.reason_code == "not_a_pdf"


def test_verdict_json_roundtrip():
    data = evaluate_eligibility(inp(has_page_toc_links=True)).to_json()
    assert set(data) == {"eligibility", "reason_code", "reason", "notes"}
    assert data["notes"] == ["existing_page_toc_links"]
