"""真实藏书语料的交叉校验（./pdfs 存在时运行，否则跳过）。

这些用例不检验「与人工标注一致」，而是检验分类结论与**独立信号**一致：
* 用与工具不同的抽样页（中部页）直接问 PyMuPDF；
* 用「每页字节数」这一完全独立的物理量做量级校验。

这样可以发现工具的抽样或规则出现系统性偏差，而不是把工具自己的输出当真值。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import fitz
import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
CLI = ROOT / "entrypoints" / "ebook_metadata.py"
PDF_DIR = ROOT / "pdfs"

pytestmark = pytest.mark.skipif(
    not PDF_DIR.is_dir() or not any(PDF_DIR.glob("*.pdf")),
    reason="未提供 ./pdfs 真实语料",
)


@pytest.fixture(scope="module")
def corpus_records() -> list[dict]:
    r = subprocess.run(
        [sys.executable, str(CLI), "classify", "--root", str(PDF_DIR),
         "--format", "json", "--quiet", "--workers", "4"],
        capture_output=True, text=True, timeout=1800, cwd=str(ROOT),
    )
    assert r.returncode in (0, 3), r.stderr[-2000:]
    return json.loads(r.stdout)["records"]


def _independent_signal(path: Path) -> tuple[str, float, int]:
    """独立信号：中部三页的整页图像比例 + 每页字节数。"""
    doc = fitz.open(path)
    try:
        n = doc.page_count
        pages = {max(1, n // 3), max(1, n // 2), max(1, n // 2 + 7)}
        full_img = 0
        for m in sorted(pages):
            pg = doc.load_page(m - 1)
            area = pg.rect.width * pg.rect.height
            cover = 0.0
            for info in pg.get_image_info() or []:
                b = info.get("bbox")
                if not b:
                    continue
                w = max(0.0, min(b[2], pg.rect.width) - max(b[0], 0.0))
                h = max(0.0, min(b[3], pg.rect.height) - max(b[1], 0.0))
                cover = max(cover, (w * h) / area if area else 0.0)
            if cover >= 0.85:
                full_img += 1
        kb_per_page = path.stat().st_size / 1024 / max(1, n)
        verdict = "scan" if full_img >= 2 else ("native" if full_img == 0 else "mixed")
        return verdict, kb_per_page, n
    finally:
        doc.close()


ORIGIN_OF_TYPE = {
    "scan_pdf": "scan",
    "native_pdf": "native",
    "mixed_pdf": "mixed",
    "unknown_pdf": "unknown",
}


def test_every_pdf_produces_a_record(corpus_records):
    files = sorted(p.name for p in PDF_DIR.glob("*.pdf"))
    assert sorted(r["file_name"] for r in corpus_records) == files


def test_no_hard_failures_on_real_corpus(corpus_records):
    hard = [
        r["file_name"]
        for r in corpus_records
        for e in r.get("errors", [])
        if e["code"] in ("unreadable_source", "permission_denied")
    ]
    assert hard == []


def test_classification_matches_independent_signal(corpus_records):
    """与中部页的独立判定逐本比对（允许工具更保守：判为 unknown 不算错）。"""
    mismatches = []
    for rec in corpus_records:
        path = PDF_DIR / rec["file_name"]
        indep, kb, pages = _independent_signal(path)
        tool = ORIGIN_OF_TYPE[rec["book_type"]]
        if tool == "unknown":
            continue
        if tool != indep:
            mismatches.append((rec["file_name"], tool, indep, round(kb, 1)))
    assert mismatches == [], f"与独立信号不一致：{mismatches}"


def test_scan_and_native_byte_density_separate(corpus_records):
    """物理量校验：扫描件的每页字节数中位数应显著高于原生排版件。

    不使用「最小值 > 最大值」这种过强断言：真实语料里含大量截图的原生书
    （如 53 KB/页）可以超过压缩良好的扫描书（如 45 KB/页），两类的极值区间
    本就会重叠。中位数量级差异才是稳定信号。
    """
    from statistics import median

    scan_kb, native_kb = [], []
    for rec in corpus_records:
        kb = (rec["file_size"] or 0) / 1024 / max(1, rec["page_count_local"] or 1)
        if rec["book_type"] == "scan_pdf":
            scan_kb.append(kb)
        elif rec["book_type"] == "native_pdf":
            native_kb.append(kb)
    assert scan_kb and native_kb
    ms, mn = median(scan_kb), median(native_kb)
    assert ms > 3 * mn, (
        f"扫描件中位 {ms:.0f} KB/页 应显著高于原生件中位 {mn:.0f} KB/页"
    )


def test_scan_dpi_is_plausible(corpus_records):
    """扫描件应能从 CropBox 推出合理 DPI（60–1200）。"""
    for rec in corpus_records:
        if rec["book_type"] != "scan_pdf":
            continue
        dpi = (rec.get("clarity") or {}).get("dpi_estimate")
        assert dpi is not None, rec["file_name"]
        assert 60 <= dpi <= 1200, (rec["file_name"], dpi)


def test_native_books_are_skipped_for_bookmarks(corpus_records):
    """需求 7.1：原生 PDF 不进入书签流程。"""
    for rec in corpus_records:
        if rec["book_type"] == "native_pdf" and rec["outline"]["toc_validity"] == "absent":
            assert rec["eligibility"]["reason_code"] == "unsupported_native_pdf"


def test_eligible_books_are_scans_without_navigation(corpus_records):
    eligible = [r for r in corpus_records if r["eligibility"]["eligibility"] == "eligible"]
    assert eligible, "真实语料中应存在可生成书签的扫描书"
    for rec in eligible:
        assert rec["book_type"] == "scan_pdf"
        assert rec["outline"]["has_builtin_toc"] is False


def test_outline_targets_are_in_range(corpus_records):
    """已有导航的书：导航条目不得指向越界页（1-based 校验，ARCH-06）。"""
    checked = 0
    for rec in corpus_records:
        o = rec["outline"]
        if o["items_total"]:
            checked += 1
            assert o["out_of_range_targets"] == 0, rec["file_name"]
    assert checked >= 5


def test_source_corpus_is_untouched(corpus_records):
    """G-01：分类不得改动任何真实藏书文件（用 resource_id 复算比对）。"""
    import hashlib

    for rec in corpus_records:
        path = PDF_DIR / rec["file_name"]
        if (path.stat().st_size or 0) > 64 * 1024 * 1024:
            continue  # 大文件跳过重复 hash，节省时间
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert rec["resource_id"] == f"file:sha256:{digest}"
