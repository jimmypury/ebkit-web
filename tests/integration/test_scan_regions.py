"""扫描页区域检测：自建样张覆盖插图、网格表、分式与纯文字，并回检真实样书。"""

from __future__ import annotations

from pathlib import Path

import fitz
import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from ebkit.conversion.pipeline import _native, _render
from ebkit.conversion.scan_regions import detect_scan

PAPER = (250, 250, 245)
INK = (30, 30, 30)
ROOT = Path(__file__).resolve().parents[2]


def _page(width: int = 1200, height: int = 1600, color=PAPER):
    image = Image.new("RGB", (width, height), color)
    return image, ImageDraw.Draw(image)


def _text(draw, xy, value, size=28, fill=INK):
    font = ImageFont.load_default(size=size)
    draw.text(xy, value, font=font, fill=fill)
    return value, size, fitz.Rect(draw.textbbox(xy, value, font=font))


def _paragraph(draw, top, rows, size=28):
    return [
        _text(draw, (100, top + index * 46), f"The body line number {index + 1} of this paragraph.", size)
        for index in range(rows)
    ]


def _detect(image, lines):
    pix = fitz.Pixmap(fitz.csRGB, image.width, image.height, image.tobytes(), False)
    rect = fitz.Rect(0, 0, image.width, image.height)
    return detect_scan(pix, rect, lines)


def _assert_close(rect, box, tolerance=10.0):
    assert abs(rect.x0 - box[0]) <= tolerance
    assert abs(rect.y0 - box[1]) <= tolerance
    assert abs(rect.x1 - box[2]) <= tolerance
    assert abs(rect.y1 - box[3]) <= tolerance


def _fraction(draw, left=320, top=1270, size=36):
    """画一个带分式的算式；返回的文本行故意漏掉左侧斜体变量和等号。"""
    font = ImageFont.load_default(size=48)
    draw.text((left, top + 30), "v", font=font, fill=INK)
    draw.text((left + 55, top + 30), "=", font=font, fill=INK)
    bar_y = top + 52
    draw.line((left + 150, bar_y, left + 300, bar_y), fill=INK, width=4)
    lines = [
        _text(draw, (left + 180, top), "12 m", size),
        _text(draw, (left + 190, top + 68), "15 s", size),
        _text(draw, (left + 350, top + 20), "= 0.8 m/s", size + 2),
    ]
    return lines


def test_colored_and_grayscale_figures_are_framed():
    image, draw = _page()
    lines = [_text(draw, (100, 140), "Chapter with illustration", size=46)]
    lines += _paragraph(draw, 220, 3)
    box = (120, 420, 1080, 900)
    draw.rectangle(box, fill=(214, 233, 225))
    draw.ellipse((760, 480, 900, 620), fill=(232, 140, 80))
    draw.polygon([(140, 880), (400, 560), (700, 880)], fill=(60, 120, 105))
    lines += [_text(draw, (200, 950), "Caption below the figure.", size=24)]
    lines += _paragraph(draw, 1040, 5)
    regions = _detect(image, lines)
    assert [kind for kind, _ in regions] == ["figure"]
    _assert_close(regions[0][1], box, tolerance=8)

    # 灰度照片没有色相差异，只靠与纸色的亮度差也要成框。
    image, draw = _page()
    rows = np.linspace(60, 200, 440)[:, None] + np.random.default_rng(7).integers(-40, 40, (440, 880))
    tile = np.clip(rows, 20, 235).astype(np.uint8)
    image.paste(Image.fromarray(np.dstack([tile, tile, tile])), (160, 420))
    draw = ImageDraw.Draw(image)
    lines = [_text(draw, (100, 140), "Chapter with grayscale photo", size=46)]
    lines += _paragraph(draw, 240, 3)
    lines += _paragraph(draw, 1000, 5)
    regions = _detect(image, lines)
    assert [kind for kind, _ in regions] == ["figure"]
    _assert_close(regions[0][1], (160, 420, 1040, 860), tolerance=8)


def test_curve_chart_on_white_paper_is_a_figure():
    image, draw = _page()
    lines = [_text(draw, (100, 130), "Chapter with curve chart", size=46)]
    lines += _paragraph(draw, 220, 2)
    x0, y0, x1, y1 = 220, 430, 980, 900
    draw.line((x0, y1, x1, y1), fill=INK, width=4)
    draw.line((x0, y0, x0, y1), fill=INK, width=4)
    points = [
        (x0 + index * (x1 - x0) / 20, y1 - 80 - index * 19 - 90 * abs(np.sin(index / 2.7)))
        for index in range(21)
    ]
    draw.line(points, fill=(30, 90, 160), width=4)
    for index, value in enumerate(["0", "20", "40", "60"]):
        lines.append(_text(draw, (x0 - 40, y0 + index * (y1 - y0) / 3 - 12), value, size=22))
        lines.append(_text(draw, (x0 + index * (x1 - x0) / 3 - 10, y1 + 12), value, size=22))
    lines += [_text(draw, (500, 940), "Figure 2. A curve on white paper.", size=24)]
    lines += _paragraph(draw, 1060, 5)
    regions = _detect(image, lines)
    assert [kind for kind, _ in regions] == ["figure"]
    chart = regions[0][1]
    top = min(point[1] for point in points)
    assert chart.x0 <= x0 + 2 and chart.x1 >= x1 - 2
    assert chart.y0 <= top + 2 and chart.y1 >= y1 - 2
    assert chart.get_area() < 0.25 * image.width * image.height


def test_grid_table_is_kept_whole():
    image, draw = _page()
    lines = [_text(draw, (100, 150), "Chapter with grid table", size=46)]
    lines += _paragraph(draw, 240, 2)
    x0, y0, x1, y1 = 140, 430, 1060, 860
    for row in range(5):
        y = y0 + (y1 - y0) * row / 4
        draw.line((x0, y, x1, y), fill=(40, 100, 95), width=4)
    for column in range(4):
        x = x0 + (x1 - x0) * column / 3
        draw.line((x, y0, x, y1), fill=(40, 100, 95), width=4)
    for row in range(4):
        for column in range(3):
            lines.append(_text(
                draw,
                (x0 + (x1 - x0) * column / 3 + 30, y0 + (y1 - y0) * row / 4 + 38),
                f"R{row + 1}C{column + 1}", size=30))
    lines += _paragraph(draw, 960, 5)
    regions = _detect(image, lines)
    assert [kind for kind, _ in regions] == ["table"]
    _assert_close(regions[0][1], (x0, y0, x1, y1), tolerance=16)


def test_formula_keeps_visual_variable_numerator_and_denominator():
    image, draw = _page()
    lines = [_text(draw, (100, 150), "Chapter with formula", size=46)]
    lines += _paragraph(draw, 240, 3)
    equation = _text(draw, (360, 550), "E = m c^2", size=40)
    lines.append(equation)
    lines += _paragraph(draw, 700, 3)
    fraction = _fraction(draw)
    lines += fraction
    top = min(line[2].y0 for line in fraction)
    bottom = max(line[2].y1 for line in fraction)
    left = 320
    right = max(line[2].x1 for line in fraction)
    regions = _detect(image, lines)
    kinds = [kind for kind, _ in regions]
    assert kinds == ["formula", "formula"]
    simple, fraction_box = (region[1] for region in regions)
    _assert_close(simple, equation[2], tolerance=12)
    assert fraction_box.x0 <= left + 8 and fraction_box.y0 <= top
    assert fraction_box.x1 >= right and fraction_box.y1 >= bottom
    assert fraction_box.get_area() < 0.1 * image.width * image.height


def test_plain_text_and_colored_note_box_have_no_regions():
    image, draw = _page()
    lines = [_text(draw, (100, 150), "A plain text page", size=52)]
    lines += _paragraph(draw, 280, 8)
    lines += _paragraph(draw, 700, 6)
    # 普通英文句子里的等号不能触发算式检测。
    lines.append(_text(draw, (100, 1100), "The value x = 5 is used here.", size=28))
    lines.append(_text(draw, (100, 1146), "The formula E = mc^2 is not standalone here either.", size=28))
    assert _detect(image, lines) == []

    image, draw = _page()
    lines = [_text(draw, (100, 150), "Chapter with colored note box", size=46)]
    lines += _paragraph(draw, 240, 2)
    draw.rounded_rectangle((120, 420, 1080, 760), radius=18, fill=(255, 244, 214))
    for index in range(5):
        lines.append(_text(draw, (180, 470 + index * 52),
                           f"Important note line {index + 1} with explanatory words.", size=28))
    lines += _paragraph(draw, 840, 5)
    assert _detect(image, lines) == []


def test_scan_border_grain_and_speckles_are_ignored():
    image, draw = _page()
    pixels = np.asarray(image).astype(np.int16)
    pixels += np.random.default_rng(3).integers(-22, 23, pixels.shape)
    image = Image.fromarray(np.clip(pixels, 0, 255).astype(np.uint8))
    draw = ImageDraw.Draw(image)
    draw.rectangle((10, 10, image.width - 11, image.height - 11), outline=(25, 25, 25), width=3)
    rng = np.random.default_rng(5)
    for _ in range(400):
        x, y = int(rng.integers(20, image.width - 20)), int(rng.integers(20, image.height - 20))
        draw.rectangle((x, y, x + 2, y + 2), fill=(40, 40, 40))
    lines = [_text(draw, (100, 150), "Scanned page with noise", size=48)]
    lines += _paragraph(draw, 280, 9)
    lines += _paragraph(draw, 800, 9)
    assert _detect(image, lines) == []


def test_full_bleed_photo_is_not_reported_as_whole_page_figure():
    height, width = 1600, 1200
    yy, xx = np.mgrid[0:height, 0:width]
    noise = np.random.default_rng(5).normal(0, 12, (height, width))
    photo = np.stack([
        80 + xx / width * 100 + noise,
        90 + yy / height * 90 + noise,
        110 + 30 * np.sin(xx / 37) + noise,
    ], axis=-1)
    image = Image.fromarray(np.clip(photo, 0, 255).astype(np.uint8))
    draw = ImageDraw.Draw(image)
    lines = [_text(draw, (100, 150), "Full bleed photo page", size=46, fill=(250, 250, 250))]
    for index in range(6):
        lines.append(_text(draw, (100, 300 + index * 50),
                           f"White caption line {index + 1} over a full-page photo.", size=28,
                           fill=(250, 250, 250)))
    regions = _detect(image, lines)
    assert all(rect.get_area() < 0.5 * width * height for _, rect in regions)


def test_noisy_scan_detects_figure_table_and_formula_together():
    rng = np.random.default_rng(11)
    height, width = 1600, 1200
    shade = np.linspace(1.0, 0.90, height)[:, None, None]
    pixels = np.clip(np.array([247, 241, 228])[None, None, :] * shade
                     + rng.integers(-9, 10, (height, width, 3)), 0, 255).astype(np.uint8)
    image = Image.fromarray(pixels)
    draw = ImageDraw.Draw(image)
    for inset in range(18):
        draw.rectangle((inset, inset, width - 1 - inset, height - 1 - inset), outline=(35, 35, 35))
    for _ in range(600):
        x, y = int(rng.integers(30, width - 30)), int(rng.integers(30, height - 30))
        radius = int(rng.integers(1, 3))
        draw.ellipse((x, y, x + radius, y + radius), fill=(50, 50, 50))
    lines = [_text(draw, (100, 130), "Scanned page with everything", size=46)]
    lines += _paragraph(draw, 210, 2)
    figure_box = (120, 380, 1080, 780)
    draw.rectangle(figure_box, fill=(206, 228, 218))
    draw.ellipse((800, 430, 930, 560), fill=(228, 136, 72))
    draw.polygon([(140, 770), (420, 480), (700, 770)], fill=(52, 112, 98))
    tx0, ty0, tx1, ty1 = 140, 860, 1060, 1160
    for row in range(4):
        y = ty0 + (ty1 - ty0) * row / 3
        draw.line((tx0, y, tx1, y), fill=(40, 100, 95), width=4)
    for column in range(4):
        x = tx0 + (tx1 - tx0) * column / 3
        draw.line((x, ty0, x, ty1), fill=(40, 100, 95), width=4)
    for row in range(3):
        for column in range(3):
            lines.append(_text(
                draw, (tx0 + (tx1 - tx0) * column / 3 + 24, ty0 + (ty1 - ty0) * row / 3 + 28),
                f"{row}{column}", size=26))
    lines += _fraction(draw)
    lines += _paragraph(draw, 1430, 2)
    regions = _detect(image, lines)
    by_kind = {kind: rect for kind, rect in regions}
    assert len(regions) == 3 and set(by_kind) == {"figure", "table", "formula"}
    _assert_close(by_kind["figure"], figure_box, tolerance=10)
    _assert_close(by_kind["table"], (tx0, ty0, tx1, ty1), tolerance=16)
    assert by_kind["formula"].x0 <= 330 and by_kind["formula"].x1 >= 800
    assert by_kind["formula"].y1 >= 1350


@pytest.mark.parametrize("with_lines", [True, False])
def test_sample_book_frames_the_mountain_illustration_on_every_page(with_lines):
    pdf = ROOT / "ebook-output" / "web-demo" / "山野观察手记.pdf"
    if not pdf.exists():
        pytest.skip("样例书不在工作区")
    with fitz.open(pdf) as doc:
        for page in doc:
            pix = _render(page, 1600)
            lines = _native(page) if with_lines else []
            regions = detect_scan(pix, page.rect, lines)
            assert [kind for kind, _ in regions] == ["figure"]
            rect = regions[0][1]
            # 视觉上插画位于页宽 8%~92%、页高 27%~60%，应完整覆盖且不吞掉正文。
            assert rect.x0 <= page.rect.width * 0.085
            assert rect.x1 >= page.rect.width * 0.915
            assert rect.y0 <= page.rect.height * 0.275
            assert rect.y1 >= page.rect.height * 0.595
            assert rect.get_area() < 0.35 * page.rect.get_area()
