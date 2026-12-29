"""合成 PDF 样本生成器（规格 18.3 的 PDF 子集）。

全部样本由代码生成：无版权风险、可版本控制、每个样本对应一个明确的验收点。
只依赖 PyMuPDF（写入到临时目录，绝不触碰 ./pdfs 下的真实样本）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import fitz

A4 = fitz.paper_rect("a4")  # 595 x 842 pt


@dataclass(frozen=True)
class Expectation:
    """样本的期望分类结果（作为断言依据）。"""

    book_type: str
    text_layer_status: str
    eligibility: str
    notes: str = ""


def _text_page(doc: "fitz.Document", idx: int, *, lines: int = 28) -> None:
    page = doc.new_page(width=A4.width, height=A4.height)
    y = 60.0
    for i in range(lines):
        page.insert_text(
            (60, y),
            f"第 {idx} 页 正文行 {i + 1}：native text line for classification test.",
            fontsize=11,
            fontname="helv",
        )
        y += 22.0


def _raster_bytes(width: int, height: int, label: str) -> bytes:
    """用 PyMuPDF 自己渲染一张位图，避免额外依赖。"""
    tmp = fitz.open()
    page = tmp.new_page(width=width / 4, height=height / 4)
    page.draw_rect(page.rect, color=(0, 0, 0), fill=(1, 1, 1), width=0.5)
    page.insert_text((10, 30), label, fontsize=9, fontname="helv")
    for i in range(12):
        page.insert_text((10, 45 + i * 12), f"scanned pixel line {i}", fontsize=7, fontname="helv")
    pix = page.get_pixmap(matrix=fitz.Matrix(4, 4), colorspace=fitz.csGRAY)
    data = pix.tobytes("png")
    tmp.close()
    return data


def _scan_page(
    doc: "fitz.Document",
    idx: int,
    *,
    px_width: int = 1700,
    px_height: int = 2400,
    invisible_text: str | None = None,
) -> None:
    page = doc.new_page(width=A4.width, height=A4.height)
    img = _raster_bytes(px_width, px_height, f"SCANNED PAGE {idx}")
    page.insert_image(page.rect, stream=img)
    if invisible_text:
        # render_mode=3 → 不可见文本，模拟 OCR 文本层
        page.insert_text(
            (60, 100), invisible_text, fontsize=11, fontname="helv", render_mode=3
        )


def make_native_pdf(
    path: Path, *, pages: int = 12, outline: bool = False, image_cover: bool = False
) -> Expectation:
    doc = fitz.open()
    for i in range(1, pages + 1):
        if image_cover and (i == 1 or i == pages):
            _scan_page(doc, i)  # 整页图像封面/封底
        else:
            _text_page(doc, i)
    if outline:
        doc.set_toc(
            [
                [1, "第一章 起步", 1],
                [2, "1.1 小节", 2],
                [1, "第二章 深入", max(1, pages // 2)],
                [1, "附录 A", pages],
            ]
        )
    doc.save(str(path), garbage=0, deflate=True)
    doc.close()
    return Expectation(
        book_type="native_pdf",
        text_layer_status="native",
        eligibility="skip_existing_toc" if outline else "skip_unsupported_native_pdf",
        notes="image_cover" if image_cover else "",
    )


def make_scan_pdf(
    path: Path,
    *,
    pages: int = 12,
    ocr_layer: bool = False,
    px_width: int = 1700,
    px_height: int = 2400,
    outline: bool = False,
) -> Expectation:
    doc = fitz.open()
    for i in range(1, pages + 1):
        _scan_page(
            doc,
            i,
            px_width=px_width,
            px_height=px_height,
            invisible_text=(
                f"OCR text layer for page {i} " * 4 if ocr_layer else None
            ),
        )
    if outline:
        doc.set_toc([[1, "第一章", 1], [1, "第二章", max(1, pages // 2)]])
    doc.save(str(path), garbage=0, deflate=True)
    doc.close()
    return Expectation(
        book_type="scan_pdf",
        text_layer_status="ocr" if ocr_layer else "none",
        eligibility="skip_existing_toc" if outline else "eligible",
    )


def make_mixed_pdf(path: Path, *, pages: int = 12) -> Expectation:
    doc = fitz.open()
    for i in range(1, pages + 1):
        if i % 2 == 0:
            _scan_page(doc, i, invisible_text=f"ocr text {i} " * 4)
        else:
            _text_page(doc, i)
    doc.save(str(path), garbage=0, deflate=True)
    doc.close()
    return Expectation(
        book_type="mixed_pdf", text_layer_status="mixed", eligibility="needs_type_review"
    )


def make_blank_pdf(path: Path, *, pages: int = 6) -> Expectation:
    doc = fitz.open()
    for _ in range(pages):
        doc.new_page(width=A4.width, height=A4.height)
    doc.save(str(path))
    doc.close()
    return Expectation(
        book_type="unknown_pdf",
        text_layer_status="none",
        eligibility="needs_type_review",
        notes="all_blank",
    )


ALL_PERMS = int(
    fitz.PDF_PERM_ACCESSIBILITY
    | fitz.PDF_PERM_PRINT
    | fitz.PDF_PERM_COPY
    | fitz.PDF_PERM_ANNOTATE
    | fitz.PDF_PERM_FORM
    | fitz.PDF_PERM_MODIFY
    | fitz.PDF_PERM_ASSEMBLE
    | fitz.PDF_PERM_PRINT_HQ
)


def make_encrypted_pdf(
    path: Path,
    *,
    user_pw: str = "secret",
    pages: int = 14,
    restrict_copy: bool = False,
) -> Expectation:
    """加密样本。

    `restrict_copy=True` 时禁止提取文本（只保留可访问性），用于验证
    「权限受限 → 文本状态未知」而不是被误判为「没有文本」。
    """
    doc = fitz.open()
    for i in range(1, pages + 1):
        _text_page(doc, i, lines=10)
    doc.save(
        str(path),
        encryption=fitz.PDF_ENCRYPT_AES_256,
        owner_pw="owner-" + user_pw,
        user_pw=user_pw,
        permissions=int(fitz.PDF_PERM_ACCESSIBILITY) if restrict_copy else ALL_PERMS,
    )
    doc.close()
    return Expectation(
        book_type="unknown_pdf",
        text_layer_status="unknown",
        eligibility="skip_encrypted",
        notes="password_required" + (";restricted_copy" if restrict_copy else ""),
    )


def make_corrupt_pdf(path: Path) -> Expectation:
    path.write_bytes(b"%PDF-1.7\n" + b"\x00\x01broken-xref-and-objects\n" * 200)
    return Expectation(
        book_type="unknown_pdf",
        text_layer_status="unknown",
        eligibility="skip_unreadable",
        notes="unreadable_source",
    )


def make_outline_with_uri(path: Path, *, pages: int = 6) -> Expectation:
    """带页面内链接（内部跳转）但没有 Outline —— 需求 7.1 的「仅有页面内目录链接」。"""
    doc = fitz.open()
    for i in range(1, pages + 1):
        _scan_page(doc, i)
    first = doc.load_page(0)
    first.insert_link(
        {
            "kind": fitz.LINK_GOTO,
            "from": fitz.Rect(60, 60, 300, 80),
            "page": 2,  # 0-based（库内部语义，见规格 11.1）
            "to": fitz.Point(0, 0),
        }
    )
    doc.save(str(path), garbage=0, deflate=True)
    doc.close()
    return Expectation(
        book_type="scan_pdf",
        text_layer_status="none",
        eligibility="eligible",
        notes="page_toc_links_only",
    )


def build_all(target_dir: Path) -> dict[str, tuple[Path, Expectation]]:
    """生成整套样本，返回 {名称: (路径, 期望)}。"""
    target_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, tuple[Path, Expectation]] = {}

    def add(name: str, filename: str, exp: Expectation) -> None:
        out[name] = (target_dir / filename, exp)

    p = target_dir
    add("native_plain", "native_plain.pdf", make_native_pdf(p / "native_plain.pdf"))
    add(
        "native_outline",
        "native_outline.pdf",
        make_native_pdf(p / "native_outline.pdf", outline=True),
    )
    add(
        "native_image_cover",
        "native_image_cover.pdf",
        make_native_pdf(p / "native_image_cover.pdf", image_cover=True),
    )
    add("scan_plain", "scan_plain.pdf", make_scan_pdf(p / "scan_plain.pdf"))
    add("scan_ocr", "scan_ocr.pdf", make_scan_pdf(p / "scan_ocr.pdf", ocr_layer=True))
    add(
        "scan_outline",
        "scan_outline.pdf",
        make_scan_pdf(p / "scan_outline.pdf", outline=True),
    )
    add(
        "scan_lowres",
        "scan_lowres.pdf",
        make_scan_pdf(p / "scan_lowres.pdf", px_width=600, px_height=850),
    )
    add("mixed", "mixed.pdf", make_mixed_pdf(p / "mixed.pdf"))
    add("blank", "blank.pdf", make_blank_pdf(p / "blank.pdf"))
    add("encrypted", "encrypted.pdf", make_encrypted_pdf(p / "encrypted.pdf"))
    add(
        "encrypted_restricted",
        "encrypted_restricted.pdf",
        make_encrypted_pdf(p / "encrypted_restricted.pdf", restrict_copy=True),
    )
    add("corrupt", "corrupt.pdf", make_corrupt_pdf(p / "corrupt.pdf"))
    add("page_links", "page_links.pdf", make_outline_with_uri(p / "page_links.pdf"))
    return out


if __name__ == "__main__":  # pragma: no cover
    import sys

    target = Path(sys.argv[1] if len(sys.argv) > 1 else "./tests/_generated")
    built = build_all(target)
    for name, (path, exp) in built.items():
        print(f"{name:20s} {path}  期望={exp.book_type}/{exp.text_layer_status}/{exp.eligibility}")
