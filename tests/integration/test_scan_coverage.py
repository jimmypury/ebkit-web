"""扫描页文字层覆盖分析、补字去重与合成 PDF 回读验证。"""
from __future__ import annotations

import io
import json
import zipfile

import fitz
import numpy as np
import pytest
from PIL import Image

import ebkit.conversion.coverage as cov
from ebkit.conversion import models
from ebkit.conversion.coverage import assess, deduplicate
from ebkit.conversion.pipeline import _native, convert

PAGE = (420, 594)
BODY = [
    "The river flows through the valley and turns east at the old mill.",
    "春天的故事从一条小河开始，河水穿过村庄和田野。",
    "Chapter 3 continues with a careful description of the morning light.",
    "This is the fourth line of the scanned page body text for testing.",
    "第五行正文用于检查文字层覆盖与补字判定是否稳定可靠。",
]
HEADER16 = "ScanHeader16Chrs"
HEADER15 = "ScanHeader15Chr"
SENTENCE = "The river flows through the valley"
CHINESE = "春天的故事"


def _is_cjk(text: str) -> bool:
    return any("\u3400" <= char <= "\u9fff" for char in text)


def _draw_page(lines, header=None, *, width=420, height=594, start=90, gap=24, header_y=30):
    doc = fitz.open()
    page = doc.new_page(width=width, height=height)
    y = start
    for line in lines:
        page.insert_text((40, y), line, fontsize=11, fontname="china-s" if _is_cjk(line) else "helv")
        y += gap
    if header:
        page.insert_text((40, header_y), header, fontsize=10)
    return doc


def _text_png(lines, header=None, *, rotate=False, blank=False, noise=False):
    if blank:
        image = Image.new("RGB", (840, 1188), (250, 250, 245))
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        return buffer.getvalue()
    if noise:
        rng = np.random.default_rng(7)
        data = rng.integers(20, 235, (594, 420, 3), dtype=np.uint8)
        buffer = io.BytesIO()
        Image.fromarray(data).save(buffer, "PNG")
        return buffer.getvalue()
    width, height = (594, 420) if rotate else PAGE
    start, gap, header_y = (80, 22, 25) if rotate else (90, 24, 30)
    doc = _draw_page(lines, header, width=width, height=height, start=start, gap=gap, header_y=header_y)
    data = doc[0].get_pixmap(matrix=fitz.Matrix(2, 2), colorspace=fitz.csRGB, alpha=False).tobytes("png")
    doc.close()
    return data


def _hidden(page, text, x, y, size=11, *, rotate=False):
    font = "china-s" if _is_cjk(text) else "helv"
    if rotate:
        # 显示坐标 (x, y) 映射回未旋转页坐标，使页面旋转 90° 后文字水平。
        pivot = fitz.Point(y, 594 - x)
        page.insert_text((y, 594 - x), text, fontsize=size, fontname=font, render_mode=3,
                         morph=(pivot, fitz.Matrix(0, 1, -1, 0, 0, 0)))
    else:
        page.insert_text((x, y), text, fontsize=size, fontname=font, render_mode=3)


def _header_spec(header, *, rotate=False):
    return (header, 40, 25 if rotate else 30, 10)


def _body_specs(lines=None, *, rotate=False, count=None):
    lines = BODY if lines is None else lines
    if count is not None:
        lines = lines[:count]
    start, gap = (80, 22) if rotate else (90, 24)
    return [(line, 40, start + gap * index, 11) for index, line in enumerate(lines)]


def _scan_document(png, specs=(), *, rotate=False, tiled=False):
    doc = fitz.open()
    page = doc.new_page(width=420, height=594)
    if rotate:
        page.insert_image(page.rect, stream=png, rotate=90)
        page.set_rotation(90)
    elif tiled:
        image = Image.open(io.BytesIO(png))
        width, height = image.size
        for row in range(2):
            for col in range(2):
                tile = image.crop((col * width // 2, row * height // 2,
                                   (col + 1) * width // 2, (row + 1) * height // 2))
                buffer = io.BytesIO()
                tile.save(buffer, "PNG")
                rect = fitz.Rect(col * 210, row * 297, (col + 1) * 210, (row + 1) * 297)
                page.insert_image(rect, stream=buffer.getvalue())
    else:
        page.insert_image(page.rect, stream=png)
    for text, x, y, size in specs:
        _hidden(page, text, x, y, size, rotate=rotate)
    return doc


def _scan_pdf(path, png, specs=(), *, rotate=False, tiled=False):
    with _scan_document(png, specs, rotate=rotate, tiled=tiled) as doc:
        doc.save(path)
    return path


def _assess(path):
    with fitz.open(path) as doc:
        page = doc[0]
        return assess(page, _native(page), page.get_image_info())


class _FakePage:
    def __init__(self, rect=(0, 0, 400, 600)):
        self.rect = fitz.Rect(rect)
        self.rotation_matrix = fitz.Matrix(1, 0, 0, 1, 0, 0)


def _nbox(x0, y0, x1, y1, rect=_FakePage().rect):
    return fitz.Rect(x0 * rect.width / 1000, y0 * rect.height / 1000,
                     x1 * rect.width / 1000, y1 * rect.height / 1000)


def _row(text, x0, y0, x1, y1, **extra):
    return dict(text=text, box=[x0, y0, x1, y1], **extra)


def test_assess_header_only_triggers_for_both_header_lengths(tmp_path):
    assert len(HEADER15) == 15 and len(HEADER16) == 16
    for index, header in enumerate((HEADER15, HEADER16)):
        path = _scan_pdf(tmp_path / f"header{index}.pdf", _text_png(BODY, header),
                         [_header_spec(header)])
        result = _assess(path)
        assert result["supplement"] is True
        assert result["code"] == "header_only"
        assert result["scan"] is True
        assert result["image_ratio"] == 1.0
        assert result["image_count"] == 1
        assert result["text_chars"] == len(header)
        assert result["body_coverage"] == 0.0
        assert result["uncovered_lines"] == len(BODY)
        assert result["ink_evidence"] == 1.0
        boxes = result["uncovered_boxes"]
        assert len(boxes) == len(BODY)
        for box in boxes:
            assert len(box) == 4 and all(isinstance(value, float) for value in box)
            assert 0 <= box[0] < box[2] <= 1000 and 0 <= box[1] < box[3] <= 1000
        assert [box[1] for box in boxes] == sorted(box[1] for box in boxes)
        json.dumps(result, ensure_ascii=False)


def test_assess_reuses_native_and_complete_layers(tmp_path):
    native = tmp_path / "native.pdf"
    with _draw_page(BODY, HEADER16) as doc:
        doc.save(native)
    result = _assess(native)
    assert result["code"] == "native"
    assert result["scan"] is False
    assert result["supplement"] is False
    assert result["body_coverage"] == 1.0
    assert result["uncovered_boxes"] == []

    complete = _scan_pdf(tmp_path / "complete.pdf", _text_png(BODY, HEADER16),
                         [_header_spec(HEADER16)] + _body_specs())
    result = _assess(complete)
    assert result["code"] == "complete"
    assert result["scan"] is True
    assert result["supplement"] is False
    assert result["uncovered_lines"] == 0
    assert result["body_coverage"] >= 0.95
    assert result["ink_evidence"] == 0.0
    assert result["uncovered_boxes"] == []

    partial = _scan_pdf(tmp_path / "partial.pdf", _text_png(BODY, HEADER16),
                        [_header_spec(HEADER16)] + _body_specs(count=2))
    result = _assess(partial)
    assert result["code"] == "partial"
    assert result["supplement"] is True
    assert result["uncovered_lines"] == len(BODY) - 2
    assert 0.0 < result["body_coverage"] < 0.6
    assert result["ink_evidence"] > 0.4
    boxes = result["uncovered_boxes"]
    assert len(boxes) == len(BODY) - 2
    # 前两行已有原文字层，未覆盖行框应落在它们之后。
    assert boxes[0][1] > 200
    assert [box[1] for box in boxes] == sorted(box[1] for box in boxes)

    # 每一行只保留前 70% 字符：墨迹覆盖不低，但原文字符量明显少于可见字形。
    prefixes = [(line[:max(1, int(len(line) * 0.7))], 40, 90 + 24 * i, 11)
                for i, line in enumerate(BODY)]
    stripped = _scan_pdf(tmp_path / "prefix.pdf", _text_png(BODY, HEADER16),
                         [_header_spec(HEADER16)] + prefixes)
    result = _assess(stripped)
    assert result["code"] == "partial"
    assert result["supplement"] is True
    assert result["uncovered_lines"] == len(BODY)
    assert len(result["uncovered_boxes"]) == len(BODY)


def test_assess_rotated_and_tiled_scans(tmp_path):
    rotated = _scan_pdf(tmp_path / "rotated_header.pdf",
                        _text_png(BODY, HEADER16, rotate=True),
                        [_header_spec(HEADER16, rotate=True)], rotate=True)
    result = _assess(rotated)
    assert result["code"] == "header_only"
    assert result["supplement"] is True
    assert result["scan"] is True
    boxes = result["uncovered_boxes"]
    assert len(boxes) == len(BODY)
    # 旋转页的疑似缺字区域必须已换算到显示方向 0..1000。
    assert abs(boxes[0][0] - 67) < 30
    assert 140 < boxes[0][1] < 210
    assert all(0 <= box[0] < box[2] <= 1000 and 0 <= box[1] < box[3] <= 1000 for box in boxes)

    rotated_full = _scan_pdf(tmp_path / "rotated_complete.pdf",
                             _text_png(BODY, HEADER16, rotate=True),
                             [_header_spec(HEADER16, rotate=True)] + _body_specs(rotate=True),
                             rotate=True)
    result = _assess(rotated_full)
    assert result["code"] == "complete"
    assert result["supplement"] is False
    assert result["uncovered_boxes"] == []

    tiled = _scan_pdf(tmp_path / "tiled_header.pdf", _text_png(BODY, HEADER16),
                      [_header_spec(HEADER16)], tiled=True)
    result = _assess(tiled)
    assert result["code"] == "header_only"
    assert result["supplement"] is True
    assert result["scan"] is True
    assert result["image_count"] == 4
    assert result["image_ratio"] == 1.0
    assert len(result["uncovered_boxes"]) == len(BODY)

    tiled_full = _scan_pdf(tmp_path / "tiled_complete.pdf", _text_png(BODY, HEADER16),
                           [_header_spec(HEADER16)] + _body_specs(), tiled=True)
    result = _assess(tiled_full)
    assert result["code"] == "complete"
    assert result["scan"] is True
    assert result["image_count"] == 4
    assert result["uncovered_boxes"] == []


def test_assess_controls_for_figures_blank_and_noise(tmp_path):
    # 纯原生页中嵌入插图：图像占比不足整页，仍按原生页处理。
    figure = tmp_path / "native_figure.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=420, height=594)
        page.insert_image(fitz.Rect(30, 180, 390, 500), stream=_text_png(BODY, blank=True),
                          keep_proportion=False)
        y = 90
        for line in BODY:
            page.insert_text((40, y), line, fontsize=11, fontname="china-s" if _is_cjk(line) else "helv")
            y += 24
        doc.save(figure)
    result = _assess(figure)
    assert result["code"] == "native"
    assert result["scan"] is False
    assert result["supplement"] is False
    assert 0.35 < result["image_ratio"] < 0.7
    assert result["uncovered_boxes"] == []

    # 原生页叠整页背景图：文字层覆盖可见文字，仍判为完整。
    overlay = tmp_path / "native_overlay.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=420, height=594)
        page.insert_image(page.rect, stream=_text_png(BODY, blank=True))
        y = 90
        for line in BODY:
            page.insert_text((40, y), line, fontsize=11, fontname="china-s" if _is_cjk(line) else "helv")
            y += 24
        doc.save(overlay)
    result = _assess(overlay)
    assert result["scan"] is True
    assert result["code"] == "complete"
    assert result["supplement"] is False
    assert result["uncovered_boxes"] == []

    # 空图页、整页噪点图和只有页眉的空白扫描页都不应触发补字。
    blank = _scan_pdf(tmp_path / "blank.pdf", _text_png(BODY, blank=True), [_header_spec(HEADER16)])
    result = _assess(blank)
    assert result["supplement"] is False
    assert result["code"] == "image_only"
    assert result["uncovered_lines"] == 0
    assert result["ink_evidence"] == 0.0
    assert result["uncovered_boxes"] == []

    noise = _scan_pdf(tmp_path / "noise.pdf", _text_png(BODY, noise=True), [_header_spec(HEADER16)])
    result = _assess(noise)
    assert result["supplement"] is False
    assert result["code"] == "image_only"
    assert result["uncovered_boxes"] == []

    full_scan = _scan_pdf(tmp_path / "full_scan.pdf", _text_png(BODY))
    result = _assess(full_scan)
    assert result["code"] == "no_text"
    assert result["scan"] is True
    assert result["supplement"] is False
    assert result["text_chars"] == 0
    assert result["uncovered_boxes"] == []

    empty = tmp_path / "empty.pdf"
    with fitz.open() as doc:
        doc.new_page(width=420, height=594)
        doc.save(empty)
    result = _assess(empty)
    assert result["code"] == "no_text"
    assert result["scan"] is True
    assert result["supplement"] is False
    assert result["uncovered_boxes"] == []


def test_assess_watermark_only_and_garbled_layers(tmp_path):
    watermark = _scan_pdf(tmp_path / "watermark.pdf", _text_png(BODY),
                          [("SAMPLE", 60, 150, 70)])
    result = _assess(watermark)
    assert result["supplement"] is True
    assert result["code"] == "watermark"
    assert result["body_coverage"] == 0.0
    assert result["ink_evidence"] == 1.0
    assert len(result["uncovered_boxes"]) == len(BODY)

    page = _FakePage()
    native = [("A\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffdB", 10, fitz.Rect(40, 40, 120, 55))]
    result = assess(page, native, [])
    assert result["code"] == "bad"
    assert result["supplement"] is False
    assert result["scan"] is False
    assert result["uncovered_boxes"] == []


def test_uncovered_boxes_merge_same_line_and_cap_at_128(monkeypatch):
    page = _FakePage((0, 0, 420, 594))
    page.rotation_matrix = fitz.Matrix(1, 0, 0, 1, 0, 0)

    class _Pix:
        width = 420
        height = 594
        samples = bytes(420 * 594)
        stride = 420

    glyph = np.zeros((594, 420), dtype=bool)

    def line(x0, y0, x1, y1):
        return dict(box=(x0, y0, x1, y1), ink=30, glyphs=5, contrast=100.0)

    monkeypatch.setattr(cov, "_render_gray", lambda page: _Pix())
    native = [("PageHeader", 10, fitz.Rect(40, 18, 110, 32))]
    images = [{"bbox": (0, 0, 420, 594)}]

    # 同一显示行上的两段合并成一个区域。
    same_row = [line(50, 100, 150, 120), line(160, 100, 300, 120)]
    monkeypatch.setattr(cov, "_visual_lines", lambda pix: (same_row, glyph, None))
    result = assess(page, native, images)
    assert len(result["uncovered_boxes"]) == 1
    x0, y0, x1, y1 = result["uncovered_boxes"][0]
    assert x0 <= 50 / 420 * 1000 + 1 and x1 >= 300 / 420 * 1000 - 1
    assert abs(y0 - 100 / 594 * 1000) < 2 and abs(y1 - 120 / 594 * 1000) < 2

    # 超过 128 行时只返回阅读顺序靠前的 128 个行框。
    many = [line(60, 60 + index * 3, 300, 60 + index * 3 + 2) for index in range(140)]
    monkeypatch.setattr(cov, "_visual_lines", lambda pix: (many, glyph, None))
    result = assess(page, native, images)
    assert result["uncovered_lines"] == 140
    assert len(result["uncovered_boxes"]) == 128
    assert [box[1] for box in result["uncovered_boxes"]] == sorted(
        box[1] for box in result["uncovered_boxes"])


def test_deduplicate_removes_duplicates_and_keeps_missing_text():
    page = _FakePage()
    # 同内容同位置只保留原生一份；不相干的行保留。
    rows = [_row("The river flows", 100, 200, 500, 240), _row("Another line", 100, 300, 400, 340)]
    native = [("The river flows", 10, _nbox(100, 200, 500, 240))]
    assert deduplicate(page, rows, native) == [rows[1]]

    # 原文字层只覆盖行首：保留缺失的尾部并收窄框。
    trimmed = deduplicate(page, [_row("The river flows east", 100, 200, 600, 240)],
                          [("The river flows", 10, _nbox(100, 200, 350, 240))])
    assert [item["text"] for item in trimmed] == ["east"]
    assert trimmed[0]["box"][0] >= 350 - 1e-6
    assert trimmed[0]["box"][2] == 600

    # 原文字层只覆盖行尾：保留缺失的头部。
    trimmed = deduplicate(page, [_row("The river flows east", 100, 200, 600, 240)],
                          [("east", 10, _nbox(450, 200, 600, 240))])
    assert [item["text"] for item in trimmed] == ["The river flows"]
    assert trimmed[0]["box"][2] <= 450 + 1e-6

    # 原文字层覆盖行首与行尾：只补中间片段。
    trimmed = deduplicate(page, [_row("The river flows east", 100, 200, 600, 240)],
                          [("The river", 10, _nbox(100, 200, 220, 240)),
                           ("east", 10, _nbox(500, 200, 600, 240))])
    assert [item["text"] for item in trimmed] == ["flows"]
    assert trimmed[0]["box"][0] == pytest.approx(220)
    assert trimmed[0]["box"][2] == pytest.approx(500)

    # 原文字层只覆盖中间片段：前后两段都保留。
    pieces = deduplicate(page, [_row("abcdefgh", 100, 200, 600, 240)],
                         [("cd", 10, _nbox(200, 200, 300, 240))])
    assert [item["text"] for item in pieces] == ["ab", "efgh"]
    assert pieces[0]["box"][2] == pytest.approx(200)
    assert pieces[1]["box"][0] == pytest.approx(300)

    # OCR 行只是原文字层的一部分：丢弃，不重复补字。
    assert deduplicate(page, [_row("body", 100, 200, 300, 240)],
                       [("body text line", 10, _nbox(100, 200, 600, 240))]) == []

    # 输入行与原生行不被修改。
    original = [_row("The river flows east", 100, 200, 600, 240, confidence=0.8)]
    before = [dict(original[0])]
    deduplicate(page, original, [("The river flows", 10, _nbox(100, 200, 350, 240))])
    assert original == before


def test_deduplicate_does_not_swallow_body_for_watermarks_or_conflicts():
    page = _FakePage()
    body = _row("Body text line here", 100, 200, 600, 240)
    # 宽水印、大字号水印与正文行仅几何相交：正文行必须保留。
    assert deduplicate(page, [body], [("CONFIDENTIAL COPY DO NOT DISTRIBUTE CONFIDENTIAL COPY",
                                       10, _nbox(20, 200, 980, 240))]) == [body]
    assert deduplicate(page, [body], [("SAMPLE", 80, _nbox(100, 150, 500, 500))]) == [body]
    assert deduplicate(page, [body], [("BODY TEXT CONFIDENTIAL", 10,
                                       _nbox(20, 200, 980, 240))]) == [body]
    assert deduplicate(page, [_row("Body text line here", 100, 200, 600, 240)],
                       [("Body text", 10, _nbox(20, 200, 980, 240))])[0]["text"] == "Body text line here"

    # 同一行、几何相近但内容仅是识别差异：保留可靠原文字层，丢弃新行。
    assert deduplicate(page, [_row("The river flows east", 100, 200, 600, 240)],
                       [("The river flows eost", 10, _nbox(100, 200, 600, 240))]) == []

    # 双栏与同词异地不算重复。
    assert deduplicate(page, [_row("Right column text", 550, 200, 950, 240)],
                       [("Left column text", 10, _nbox(50, 200, 450, 240))]) == [
        _row("Right column text", 550, 200, 950, 240)]
    assert deduplicate(page, [_row("Conclusion", 600, 500, 800, 540)],
                       [("Conclusion", 10, _nbox(100, 200, 300, 240))]) == [
        _row("Conclusion", 600, 500, 800, 540)]


def test_deduplicate_ocr_rows_against_each_other_and_rotated_native():
    page = _FakePage()
    duplicates = [_row("Duplicate line", 100, 200, 500, 240, confidence=0.8),
                  _row("Duplicate line", 102, 201, 500, 240, confidence=0.9)]
    assert deduplicate(page, duplicates, []) == [duplicates[1]]

    contained = [_row("Body text", 100, 200, 300, 240),
                 _row("Body text line here", 100, 200, 500, 240)]
    assert deduplicate(page, contained, []) == [contained[1]]

    assert deduplicate(page, [_row("Keep me", 100, 200, 300, 240)], []) == [
        _row("Keep me", 100, 200, 300, 240)]

    # 旋转页的原生行框（未旋转页坐标）由 deduplicate 换算到显示坐标后判重。
    doc = fitz.open()
    try:
        rotated = doc.new_page(width=420, height=594)
        rotated.set_rotation(90)
        _hidden(rotated, "Rotated line", 40, 30, 10, rotate=True)
        native = _native(rotated)
        box = native[0][2] * rotated.rotation_matrix
        row = _row("Rotated line",
                   (box.x0 - rotated.rect.x0) * 1000 / rotated.rect.width,
                   (box.y0 - rotated.rect.y0) * 1000 / rotated.rect.height,
                   (box.x1 - rotated.rect.x0) * 1000 / rotated.rect.width,
                   (box.y1 - rotated.rect.y0) * 1000 / rotated.rect.height)
        other = _row("Other line", 100, 500, 600, 560)
        assert deduplicate(rotated, [row, other], native) == [other]
    finally:
        doc.close()


def test_convert_supplements_incomplete_scans_and_preserves_complete_layers(tmp_path):
    pytest.importorskip("rapidocr_onnxruntime")
    out = tmp_path / "out"
    out.mkdir()
    source = tmp_path / "mixed.pdf"
    with fitz.open() as doc:
        def append(png, specs, *, rotate=False, tiled=False):
            built = _scan_document(png, specs, rotate=rotate, tiled=tiled)
            try:
                doc.insert_pdf(built)
            finally:
                built.close()

        # 1: 16 字符页眉；2: 15 字符页眉；3: 完整已有 OCR 层；4: 旋转 16 字符页眉；
        # 5: 分片扫描 16 字符页眉；6: 纯原生页；7: 空白扫描图 + 页眉；8: 局部残缺层。
        append(_text_png(BODY, HEADER16), [_header_spec(HEADER16)])
        append(_text_png(BODY, HEADER15), [_header_spec(HEADER15)])
        append(_text_png(BODY, HEADER16), [_header_spec(HEADER16)] + _body_specs())
        append(_text_png(BODY, HEADER16, rotate=True), [_header_spec(HEADER16, rotate=True)],
               rotate=True)
        append(_text_png(BODY, HEADER16), [_header_spec(HEADER16)], tiled=True)
        native_png = _text_png(BODY, HEADER16)
        doc.insert_pdf(_draw_page(BODY, HEADER16))
        append(_text_png(BODY, blank=True), [_header_spec(HEADER16)])
        append(_text_png(BODY, HEADER16), [_header_spec(HEADER16)] + _body_specs(count=2))
        assert native_png  # 原生页不使用扫描图
        doc.save(source)

    stages = []
    report = convert(source, out, source.name, {}, lambda pct, msg: stages.append(pct))
    assert stages == sorted(stages)
    assert report["pages"] == 8
    assert report["vision_calls"] == 0
    assert report["decision_calls"] == 0
    coverage = report["coverage_pages"]
    assert [item["page"] for item in coverage] == list(range(1, 9))
    assert [item["code"] for item in coverage] == [
        "header_only", "header_only", "complete", "header_only", "header_only",
        "native", "image_only", "partial"]
    assert [item["supplement"] for item in coverage] == [True, True, False, True, True, False, False, True]
    assert [item["scan"] for item in coverage] == [True, True, True, True, True, False, True, True]
    assert [item["unresolved"] for item in coverage] == [False] * 8
    assert [item["forced"] for item in coverage] == [False] * 8
    assert coverage[2]["added"] == 0 and coverage[5]["added"] == 0 and coverage[6]["added"] == 0
    assert coverage[7]["added"] == len(BODY) - 2
    for item in (coverage[0], coverage[1], coverage[3], coverage[4]):
        assert item["added"] == len(BODY)
    assert report["ocr_page_numbers"] == [1, 2, 4, 5, 8]
    assert [event["page"] for event in report["ocr_details"]] == [1, 2, 4, 5, 8]
    assert report["ocr_summary"]["engine"] == "rapidocr"
    # 第 7 页只有页眉被识别为页边文字，正文为空，不计入 text_pages。
    assert report["text_pages"] == 7

    with fitz.open(out / "book.pdf") as pdf:
        assert pdf.page_count == 8
        for page_no in (1, 2, 3, 4, 5, 6, 8):
            text = pdf[page_no - 1].get_text()
            assert text.count(SENTENCE) == 1, page_no
            assert text.count(CHINESE) == 1, page_no
        assert pdf[6].get_text().count(SENTENCE) == 0
        for page_no, header in ((1, HEADER16), (2, HEADER15), (3, HEADER16), (4, HEADER16),
                                (5, HEADER16), (6, HEADER16), (7, HEADER16), (8, HEADER16)):
            assert pdf[page_no - 1].get_text().count(header) == 1, page_no
        # 隐藏补字层只写入不可见文字；原生页保持可见文字不变。
        for page_no in (1, 2, 3, 4, 5, 7, 8):
            assert all(item["type"] == 3 for item in pdf[page_no - 1].get_texttrace()), page_no
        assert any(item["type"] == 0 for item in pdf[5].get_texttrace())

    with zipfile.ZipFile(out / "book.epub") as archive:
        content = "".join(archive.read(name).decode("utf-8", "ignore")
                          for name in archive.namelist() if name.endswith(".xhtml"))
    # 7 个含正文的页面各出现一次，完整层与补字层都不重复。
    assert content.count(SENTENCE) == 7
    assert content.count(CHINESE) == 7


def test_convert_supplement_never_uses_remote_model(tmp_path, monkeypatch):
    pytest.importorskip("rapidocr_onnxruntime")
    out = tmp_path / "remote_out"
    out.mkdir()
    source = tmp_path / "remote.pdf"
    with fitz.open() as doc:
        built = _scan_document(_text_png(BODY, HEADER16), [_header_spec(HEADER16)])
        doc.insert_pdf(built)
        built.close()
        built = _scan_document(_text_png(BODY, HEADER16),
                               [_header_spec(HEADER16)] + _body_specs())
        doc.insert_pdf(built)
        built.close()
        doc.save(source)

    def unexpected(*args, **kwargs):
        raise AssertionError("补字不应调用远程识别模型")

    monkeypatch.setattr(models, "recognize", unexpected)
    config = {"vision": {"model": "never-called"}}
    report = convert(source, out, source.name, config, lambda *_: None)
    assert report["vision_calls"] == 0
    assert report["vision_attempted_pages"] == []
    assert report["ocr_page_numbers"] == [1]
    assert report["coverage_pages"][0]["code"] == "header_only"
    assert report["coverage_pages"][0]["added"] == len(BODY)
    assert report["coverage_pages"][1]["code"] == "complete"
    assert report["coverage_pages"][1]["added"] == 0
    assert [event["page"] for event in report["ocr_details"]] == [1]
    event = report["ocr_details"][0]
    assert event["requested"] == event["engine"] == "rapidocr"
    assert event["supplement"] is True and event["attempted"] is True
    assert report["ocr_summary"]["used"] == {"rapidocr": 1}
    with fitz.open(out / "book.pdf") as pdf:
        for page_no in (1, 2):
            text = pdf[page_no - 1].get_text()
            assert text.count(SENTENCE) == 1 and text.count(CHINESE) == 1
            assert text.count(HEADER16) == 1
    with zipfile.ZipFile(out / "book.epub") as archive:
        content = "".join(archive.read(name).decode("utf-8", "ignore")
                          for name in archive.namelist() if name.endswith(".xhtml"))
    assert content.count(SENTENCE) == 2 and content.count(CHINESE) == 2
