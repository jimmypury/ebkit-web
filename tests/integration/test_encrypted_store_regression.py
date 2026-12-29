"""回归测试：加密 PDF 被误判为「空白页 / unknown_pdf」的库陷阱。

根因（PyMuPDF 1.24.14 / MuPDF 1.24.11 实测）：
`Document.needs_pass` 对应 MuPDF 的 `pdf_needs_password()`，其实现会用**空口令**
调用 `pdf_authenticate_password()`。因此在 `authenticate(pw)` 成功之后再读取
`needs_pass`，会把文档的解密密钥重置掉；随后所有内容流解压失败
（MuPDF error: zlib error），每页 text_chars=0 → 判为 blank → unknown_pdf。

修复：`needs_pass` 只在打开时读取一次并缓存，认证后一律使用缓存值。
"""

from __future__ import annotations

import fitz

from ebkit.adapters.pdf_pymupdf.reader import PyMuPdfReader
from ebkit.app.classify import ClassifyOptions, classify_pdf


def _open_locked_then_close(path) -> None:
    """模拟第一步：无口令打开并读取可获得的信息。"""
    h = PyMuPdfReader().open(path)
    assert h.needs_password is True
    _ = h.page_count
    _ = h.info_dict()
    _ = h.signature_info()
    h.close()


def test_encrypted_classified_correctly_after_locked_open(samples):
    path, _ = samples["encrypted"]
    _open_locked_then_close(path)
    rec = classify_pdf(path, ClassifyOptions(password="secret")).to_json()
    assert rec["encryption"]["authenticated"] is True
    assert rec["encryption"]["needs_pass_at_open"] is True
    assert rec["encryption"]["needs_password"] is False
    assert rec["book_type"] == "native_pdf", rec["shape"]
    assert rec["text_layer_status"] == "native"
    assert rec["shape"]["kind_counts_all"].get("blank", 0) == 0


def test_repeated_locked_and_unlocked_cycles_are_stable(samples):
    """多轮交替不得出现偶发的空白页误判。"""
    path, _ = samples["encrypted"]
    for _ in range(4):
        no_pw = classify_pdf(path, ClassifyOptions()).to_json()
        assert "password_required" in {e["code"] for e in no_pw["errors"]}
        with_pw = classify_pdf(path, ClassifyOptions(password="secret")).to_json()
        assert with_pw["book_type"] == "native_pdf", with_pw["shape"]


def test_plain_pdf_reports_no_password(samples):
    path, _ = samples["native_plain"]
    with PyMuPdfReader().open(path) as h:
        assert h.needs_pass_at_open is False
        assert h.needs_password is False
        assert h.is_encrypted is False


def test_mupdf_needs_pass_trap_is_real(samples):
    """固定这个库行为：一旦在认证后读取 needs_pass，文本抽取即失效。

    该用例直接操作 fitz，用于证明适配器里的缓存不是多余的防御。
    """
    path, _ = samples["encrypted"]
    doc = fitz.open(path)
    assert doc.authenticate("secret")
    assert len(doc.load_page(0).get_text("text")) > 100
    _ = doc.needs_pass  # 触发 pdf_authenticate_password(doc, "")
    broken = len(doc.load_page(0).get_text("text"))
    doc.close()
    assert broken == 0, (
        "若此断言失败，说明上游已修复该缺陷，适配器中的 needs_pass 缓存可以简化"
    )


def test_handle_never_touches_needs_pass_after_auth(samples):
    """读取全部报告字段后，内容仍可抽取（防止未来再引入 needs_pass 访问）。"""
    path, _ = samples["encrypted"]
    with PyMuPdfReader().open(path, "secret") as h:
        _ = (
            h.is_encrypted,
            h.needs_password,
            h.has_signature,
            h.permissions,
            h.text_extraction_allowed,
            h.authenticated,
            h.is_repaired,
            h.page_count,
            h.info_dict(),
            h.signature_info(),
        )
        assert h.page_shape_stats(1).text_chars > 100


def test_raw_pymupdf_still_reads_text(samples):
    """确认样本本身确实含可抽取文本（排除样本问题）。"""
    path, _ = samples["encrypted"]
    doc = fitz.open(path)
    assert doc.authenticate("secret")
    assert len(doc.load_page(0).get_text("text")) > 100
    doc.close()
