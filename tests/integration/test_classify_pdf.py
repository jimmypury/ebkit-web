"""集成测试：PyMuPDF 适配器 + 分类用例，跑在合成样本上。"""

from __future__ import annotations

import hashlib
from pathlib import Path

import fitz
import pytest

from ebkit.adapters.pdf_pymupdf.reader import (
    PyMuPdfReader,
    _from_lib,
    _to_lib,
    garbled_ratio,
)
from ebkit.app.classify import ClassifyOptions, classify_pdf
from ebkit.core.errors import EbkitError


def digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def classify(path: Path, **kw) -> dict:
    opts = ClassifyOptions(**kw)
    return classify_pdf(path, opts).to_json()


# ------------------------------------------------------------ 页码基数（R2/11.1）


def test_page_basis_conversions():
    assert _to_lib(1) == 0
    assert _from_lib(0) == 1
    assert _to_lib(1527) == 1526
    with pytest.raises(ValueError):
        _to_lib(0)
    with pytest.raises(ValueError):
        _from_lib(-1)


def test_outline_pages_are_1_based(samples):
    path, _ = samples["native_outline"]
    rdr = PyMuPdfReader()
    with rdr.open(path) as h:
        items = h.outline_items()
        assert items, "应读到导航"
        assert items[0].pdf_page == 1  # 交换层 1-based
        assert all(1 <= i.pdf_page <= h.page_count for i in items if i.pdf_page)
        # 与库内部 0-based 语义交叉校验（R2）
        raw = fitz.open(path).get_toc(simple=False)
        assert raw[0][2] == 1 and raw[0][3]["page"] == 0


def test_page_geometry_is_1_based_and_has_rotation(samples):
    path, _ = samples["native_plain"]
    with PyMuPdfReader().open(path) as h:
        geo = h.page_geometry(1)
        assert geo.pdf_page == 1
        assert geo.rotate in (0, 90, 180, 270)
        assert geo.display_width > 0 and geo.display_height > 0


# ------------------------------------------------------------ 形态分类正确性


def test_native_pdf_classified(samples):
    path, exp = samples["native_plain"]
    rec = classify(path)
    assert rec["book_type"] == exp.book_type
    assert rec["text_layer_status"] == exp.text_layer_status
    assert rec["eligibility"]["eligibility"] == exp.eligibility
    assert rec["classification_confidence"] >= 90
    assert rec["shape"]["rule_id"] == "CLS-D2-native-dominant"


def test_scan_pdf_without_text_classified(samples):
    path, exp = samples["scan_plain"]
    rec = classify(path)
    assert rec["book_type"] == "scan_pdf"
    assert rec["text_layer_status"] == "none"
    assert rec["eligibility"]["eligibility"] == "eligible"
    assert rec["clarity"]["dpi_estimate"] is not None  # CropBox 可得 → 可算 DPI


def test_scan_pdf_with_ocr_layer_is_still_scan(samples):
    """需求 2.2/A-06：带 OCR 层的扫描件仍是扫描件，且文本层为 ocr。"""
    path, _ = samples["scan_ocr"]
    rec = classify(path)
    assert rec["book_type"] == "scan_pdf"
    assert rec["text_layer_status"] == "ocr"
    assert rec["eligibility"]["eligibility"] == "eligible"


def test_mixed_pdf_needs_review(samples):
    path, _ = samples["mixed"]
    rec = classify(path)
    assert rec["book_type"] == "mixed_pdf"
    assert rec["review_status"] == "pending"
    assert rec["eligibility"]["eligibility"] == "needs_type_review"
    assert rec["classification_confidence"] <= 80


def test_native_with_image_cover_stays_native(samples):
    """CLS-D0：整页图像封面不得把原生书拖成弱主导/混合。"""
    path, _ = samples["native_image_cover"]
    rec = classify(path)
    assert rec["book_type"] == "native_pdf"
    assert rec["shape"]["excluded_cover_pages"], "封面页应被记录"
    assert "cover_pages_excluded" in rec["shape"]["flags"]
    assert rec["review_status"] == "not_needed"


def test_blank_pdf_is_unknown_not_guessed(samples):
    path, _ = samples["blank"]
    rec = classify(path)
    assert rec["book_type"] == "unknown_pdf"
    assert rec["classification_confidence"] is None
    assert rec["text_layer_status"] == "none"
    assert rec["review_status"] == "pending"


def test_low_resolution_scan_flagged(samples):
    path, _ = samples["scan_lowres"]
    rec = classify(path)
    assert rec["book_type"] == "scan_pdf"
    assert "low_resolution" in rec["tags_auto"]
    assert rec["clarity"]["verdict"] == "risk"


def test_native_clarity_not_applicable(samples):
    path, _ = samples["native_plain"]
    rec = classify(path)
    assert rec["clarity"]["verdict"] == "not_applicable"
    assert rec["clarity"]["dpi_estimate"] is None


# ------------------------------------------------------------ 导航与适用性


def test_existing_outline_skips_bookmark_flow(samples):
    path, _ = samples["native_outline"]
    rec = classify(path)
    assert rec["outline"]["toc_validity"] == "valid"
    assert rec["outline"]["has_builtin_toc"] is True
    assert rec["eligibility"]["reason_code"] == "existing_toc"


def test_scan_with_outline_is_skipped(samples):
    path, _ = samples["scan_outline"]
    rec = classify(path)
    assert rec["book_type"] == "scan_pdf"
    assert rec["eligibility"]["eligibility"] == "skip_existing_toc"


def test_page_links_only_is_eligible_and_noted(samples):
    path, _ = samples["page_links"]
    rec = classify(path)
    assert rec["has_page_toc_links"] is True
    assert rec["outline"]["toc_validity"] == "absent"
    assert rec["eligibility"]["eligibility"] == "eligible"
    assert "existing_page_toc_links" in rec["eligibility"]["notes"]


def test_no_outline_means_false_not_null(samples):
    path, _ = samples["scan_plain"]
    rec = classify(path)
    assert rec["outline"]["has_builtin_toc"] is False
    assert rec["outline"]["checked"] is True


# ------------------------------------------------------------ 异常与错误码


def test_encrypted_pdf_is_reported_not_crashed(samples):
    path, _ = samples["encrypted"]
    rec = classify(path)
    codes = {e["code"] for e in rec["errors"]}
    assert "password_required" in codes
    assert rec["encryption"]["needs_password"] is True
    assert rec["eligibility"]["eligibility"] == "skip_encrypted"
    assert rec["book_type"] == "unknown_pdf"  # 未执行分类，不猜


def test_encrypted_pdf_with_password_classifies(samples):
    path, _ = samples["encrypted"]
    rec = classify(path, password="secret")
    assert rec["book_type"] == "native_pdf"
    assert rec["encryption"]["is_encrypted"] is True


def test_corrupt_pdf_produces_record_with_error(samples):
    path, _ = samples["corrupt"]
    rec = classify(path)
    codes = {e["code"] for e in rec["errors"]}
    assert codes & {"unreadable_source", "parse_error"}
    assert rec["eligibility"]["eligibility"] == "skip_unreadable"
    assert rec["file_size"] > 0  # 仍保留可获得的信息


def test_missing_file_raises_typed_error(tmp_path: Path):
    with pytest.raises(EbkitError):
        PyMuPdfReader().open(tmp_path / "nope.pdf")


def test_signature_probe_on_unsigned_file(samples):
    path, _ = samples["native_plain"]
    with PyMuPdfReader().open(path) as h:
        info = h.signature_info()
        assert info["has_signature_field"] is False
        assert info["is_signed"] is False
        assert h.has_signature is False


# ------------------------------------------------------------ G-01 源文件保护


def test_source_files_are_never_modified(samples):
    """G-01：分类全过程不得改动源文件（hash + mtime 双重比对）。"""
    before = {
        name: (digest(p), p.stat().st_mtime_ns, p.stat().st_size)
        for name, (p, _) in samples.items()
    }
    for name, (p, _) in samples.items():
        classify(p, password="secret" if name == "encrypted" else None)
    after = {
        name: (digest(p), p.stat().st_mtime_ns, p.stat().st_size)
        for name, (p, _) in samples.items()
    }
    assert before == after


def test_identity_is_content_based(samples, tmp_path: Path):
    """4.4：改名不改变 resource_id。"""
    src, _ = samples["native_plain"]
    copy = tmp_path / "renamed-book.pdf"
    copy.write_bytes(src.read_bytes())
    a = classify(src)
    b = classify(copy)
    assert a["resource_id"] == b["resource_id"]
    assert a["id_short"] == b["id_short"]


def test_no_hash_option_leaves_identity_unset(samples):
    path, _ = samples["native_plain"]
    rec = classify(path, compute_hash=False)
    assert rec["resource_id"] is None
    assert rec["identity_method"] == "not_computed"


# ------------------------------------------------------------ 证据与可解释性


def test_page_stats_evidence_available(samples):
    path, _ = samples["scan_ocr"]
    rec = classify(path, include_page_stats=True)
    assert rec["page_stats"]
    first = rec["page_stats"][0]
    for key in (
        "pdf_page",
        "readable",
        "text_chars",
        "text_area_ratio",
        "img_cover_ratio",
        "largest_image_cover_ratio",
        "garbled_ratio",
    ):
        assert key in first
    assert first["pdf_page"] >= 1


def test_shape_explanation_names_rules(samples):
    path, _ = samples["scan_plain"]
    rec = classify(path)
    expl = rec["shape"]["explanation"]
    assert any(e.startswith("CLS-T") for e in expl)
    assert rec["shape"]["sampled_pages"][0] == 1


def test_garbled_ratio_helper():
    assert garbled_ratio("") is None
    assert garbled_ratio("正常文本 normal") == 0.0
    assert garbled_ratio("\ufffd\ufffd\ufffd") == pytest.approx(1.0)
    assert garbled_ratio("ab\ue000\ue001") == pytest.approx(0.5)
