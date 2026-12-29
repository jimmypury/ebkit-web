"""天然图像、表格与独立公式检测的合成样本和反例。"""
from __future__ import annotations

import fitz

from ebkit.conversion.native_regions import detect_native


def _lines(page):
    data = page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES, sort=True)
    lines = []
    for block in data["blocks"]:
        for line in block.get("lines", []):
            text = "".join(span["text"] for span in line["spans"]).strip()
            if text:
                lines.append((text, max(s["size"] for s in line["spans"]), fitz.Rect(line["bbox"])))
    return lines


def _regions(page):
    return detect_native(page, _lines(page))


def _kind(regions, kind):
    return [rect for name, rect in regions if name == kind]


def _contains(outer, inner, tol=0.6):
    return (outer.x0 <= inner.x0 + tol and outer.y0 <= inner.y0 + tol
            and outer.x1 >= inner.x1 - tol and outer.y1 >= inner.y1 - tol)


def _line_rect(page, text):
    for line_text, _, rect in _lines(page):
        if line_text == text:
            return rect
    raise AssertionError(f"missing line: {text!r}")


def _png(width=64, height=40):
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, width, height), False)
    pix.clear_with(120)
    return pix.tobytes("png")


def test_raster_figure_in_text_page_but_not_full_page_scan():
    with fitz.open() as doc:
        page = doc.new_page(width=420, height=620)
        page.insert_text((40, 50), "A native text page with prose above the illustration.", fontsize=11)
        image_rect = fitz.Rect(80, 150, 260, 270)
        page.insert_image(image_rect, stream=_png(), keep_proportion=False)
        page.insert_text((110, 282), "Figure 9. A short caption under the picture.", fontsize=10)
        page.insert_text((40, 420), "More body text below the illustration mentions x = 2 here.", fontsize=11)
        regions = _regions(page)
        figures = _kind(regions, "figure")
        assert len(figures) == 1
        assert _contains(figures[0], image_rect)
        assert not _contains(figures[0], fitz.Rect(40, 420, 420, 440))
        # the caption is not part of the illustration bbox
        assert figures[0].y1 < 280

        scan = doc.new_page(width=420, height=620)
        scan.insert_image(scan.rect, stream=_png(120, 180), keep_proportion=False)
        scan.insert_text((40, 50), "OCR-like overlay text must not turn the scan into a figure.", fontsize=11)
        assert _kind(_regions(scan), "figure") == []


def test_rules_backgrounds_borders_underlines_and_margin_marks_are_not_figures():
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=700)
        page.draw_rect(fitz.Rect(8, 8, 492, 692), color=None, fill=(0.95, 0.97, 1.0), width=0)
        page.draw_rect(fitz.Rect(24, 24, 476, 676), color=(0.4, 0.4, 0.4), width=0.8)
        page.draw_line((48, 70), (452, 70), color=(0, 0, 0), width=0.8)
        page.draw_line((48, 620), (452, 620), color=(0, 0, 0), width=0.8)
        page.insert_text((48, 110), "The river flows through a wide valley and then turns west.", fontsize=12)
        # underline of the sentence and a few bullet-like decorations
        page.draw_line((48, 114), (360, 114), color=(0, 0, 0), width=0.6)
        for i in range(5):
            page.draw_circle((58, 150 + i * 18), 1.2, color=None, fill=(0, 0, 0))
            page.insert_text((72, 154 + i * 18), f"Item {i + 1} with ordinary words only.", fontsize=11)
        page.draw_rect(fitz.Rect(40, 300, 450, 340), color=(0.2, 0.2, 0.2), fill=None, width=0.8)
        page.insert_text((50, 325), "A highlighted callout is still only page decoration.", fontsize=12)
        assert _regions(page) == []


def test_ruled_grid_table_bbox_covers_grid_and_cells_only():
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=700)
        page.insert_text((48, 150), "Table 1. River measurements", fontsize=11)
        xs = [48, 190, 330, 460]
        ys = [180, 220, 260, 300, 340]
        for y in ys:
            page.draw_line((xs[0], y), (xs[-1], y), color=(0, 0, 0), width=0.8)
        for x in xs:
            page.draw_line((x, ys[0]), (x, ys[-1]), color=(0, 0, 0), width=0.8)
        rows = [["Site", "Width", "Depth"],
                ["North", "12", "2.5"],
                ["Middle", "15", "3.0"],
                ["South", "11", "2.1"]]
        for r, row in enumerate(rows):
            for c, text in enumerate(row):
                page.insert_text((xs[c] + 8, ys[r] + 25), text, fontsize=11)
        page.insert_text((48, 390), "This paragraph follows the table and is not part of it.", fontsize=11)
        regions = _regions(page)
        tables = _kind(regions, "table")
        assert len(tables) == 1
        table = tables[0]
        assert _contains(table, fitz.Rect(xs[0], ys[0], xs[-1], ys[-1]))
        for row in rows:
            for text in row:
                assert _contains(table, _line_rect(page, text))
        assert not _contains(table, _line_rect(page, "Table 1. River measurements"))
        assert not _contains(table, fitz.Rect(48, 378, 460, 396))
        assert table.y1 < 380
        assert table.y0 > 160
        assert _kind(regions, "figure") == []
        assert _kind(regions, "formula") == []


def test_borderless_table_is_detected_but_two_column_prose_and_toc_are_not():
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=700)
        page.insert_text((48, 110), "Table 2. Readings in the channel", fontsize=11)
        rows = [["Date", "Level", "Flow"],
                ["May 01", "1.2", "14"],
                ["May 02", "1.4", "17"],
                ["May 03", "1.1", "12"]]
        for r, row in enumerate(rows):
            for c, text in enumerate(row):
                page.insert_text((48 + c * 150, 160 + r * 26), text, fontsize=11)
        page.insert_text((48, 290), "The paragraph under the table continues the chapter text.", fontsize=11)
        tables = _kind(_regions(page), "table")
        assert len(tables) == 1
        for row in rows:
            for text in row:
                assert _contains(tables[0], _line_rect(page, text))
        assert not _contains(tables[0], _line_rect(page, "Table 2. Readings in the channel"))
        assert not _contains(tables[0], fitz.Rect(48, 276, 460, 294))
        assert tables[0].y1 < 275 and tables[0].y0 > 120

        prose = doc.new_page(width=500, height=700)
        left = ["The river moves slowly through the", "valley and then turns toward the",
                "sea where the tide rises and falls", "every day with the weather."]
        right = ["The water is cold in the morning", "and warmer near the shallow edge",
                 "where stones hold the sunlight for", "a long time after noon."]
        for i, (a, b) in enumerate(zip(left, right)):
            prose.insert_text((48, 120 + i * 22), a, fontsize=11)
            prose.insert_text((268, 120 + i * 22), b, fontsize=11)
        assert _kind(_regions(prose), "table") == []

        toc = doc.new_page(width=500, height=700)
        toc.insert_text((48, 80), "Contents", fontsize=18)
        entries = ["Chapter 1 The River", "Chapter 2 The Valley", "Chapter 3 The Sea", "Chapter 4 The Map"]
        for i, title in enumerate(entries):
            toc.insert_text((60, 130 + i * 26), title, fontsize=11)
            toc.insert_text((440, 130 + i * 26), str(i + 1), fontsize=11)
        assert _kind(_regions(toc), "table") == []

        # numbered section headings in two visual columns are still body text
        headings = doc.new_page(width=500, height=700)
        numbered = [("1", "河道断面测量方法"), ("1.1", "河床泥沙变化规律"),
                    ("1.2", "水位观测与 3 个记录点"), ("2", "河道流速测算")]
        for i, (number, title) in enumerate(numbered):
            headings.insert_text((48, 120 + i * 28), number, fontsize=12)
            headings.insert_text((120, 120 + i * 28), title, fontsize=12, fontname="china-s")
        assert _kind(_regions(headings), "table") == []

        # a two-row key/value alignment is not enough evidence for a native table
        two_rows = doc.new_page(width=500, height=700)
        for i, (left, right) in enumerate([("Width", "12"), ("Depth", "3.5")]):
            two_rows.insert_text((60, 160 + i * 30), left, fontsize=12)
            two_rows.insert_text((280, 160 + i * 30), right, fontsize=12)
        assert _kind(_regions(two_rows), "table") == []


def test_vector_chart_includes_axes_bars_labels_and_legend_but_not_body_text():
    with fitz.open() as doc:
        page = doc.new_page(width=520, height=720)
        page.insert_text((48, 80), "A paragraph before the chart explains the observations.", fontsize=12)
        # axes, bars, and a trend line
        page.draw_line((75, 330), (330, 330), color=(0, 0, 0), width=1)
        page.draw_line((75, 330), (75, 500), color=(0, 0, 0), width=1)
        for i, (x0, top) in enumerate([(95, 450), (150, 420), (205, 390), (260, 370)]):
            page.draw_rect(fitz.Rect(x0, top, x0 + 32, 500), color=(0.2, 0.2, 0.2), fill=(0.75, 0.3, 0.2))
        page.draw_line((90, 470), (300, 360), color=(0.1, 0.2, 0.7), width=1.4)
        # labels, axis title and a legend swatch + text
        for i, label in enumerate(["1", "2", "3", "4"]):
            page.insert_text((108 + i * 55, 517), label, fontsize=10)
        page.insert_text((170, 540), "Time", fontsize=10)
        page.insert_text((35, 410), "Depth", fontsize=10)
        page.draw_rect(fitz.Rect(280, 350, 292, 362), color=None, fill=(0.75, 0.3, 0.2))
        page.insert_text((298, 361), "Series A", fontsize=10)
        page.insert_text((48, 606), "This following paragraph is ordinary body text, not part of the figure.", fontsize=12)
        regions = _regions(page)
        figures = _kind(regions, "figure")
        assert len(figures) == 1
        fig = figures[0]
        labeled = [_line_rect(page, text) for text in
                   ("1", "2", "3", "4", "Time", "Depth", "Series A")]
        for rect in (fitz.Rect(75, 330, 330, 500), fitz.Rect(95, 450, 127, 500),
                     fitz.Rect(260, 370, 292, 500), *labeled):
            assert _contains(fig, rect), (fig, rect)
        body = _line_rect(page, "This following paragraph is ordinary body text, not part of the figure.")
        assert not _contains(fig, body)
        assert fig.y1 < 580
        assert _kind(regions, "table") == []
        assert _kind(regions, "formula") == []


def test_standalone_fraction_and_superscript_are_formulas_but_inline_math_is_not():
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=700)
        page.insert_text((48, 80), "The paragraph above introduces the average speed calculation.", fontsize=12)
        # stacked fraction with a bar and side terms
        page.insert_text((210, 202), "a + b", fontsize=16)
        bar = fitz.Rect(195, 208, 285, 208)
        page.draw_line((bar.x0, bar.y1), (bar.x1, bar.y1), color=(0, 0, 0), width=0.9)
        page.insert_text((235, 230), "c", fontsize=16)
        page.insert_text((300, 222), "= k", fontsize=16)
        # superscript equation
        base = fitz.Rect()
        page.insert_text((160, 330), "E = mc", fontsize=16)
        width = fitz.Font("helv").text_length("E = mc", fontsize=16)
        page.insert_text((160 + width, 325), "2", fontsize=10)
        base = fitz.Rect(160, 314, 160 + width + 6, 330)
        # prose with inline symbols must stay text
        page.insert_text((48, 420), "The value x = 2 is used in this sentence.", fontsize=12)
        page.insert_text((48, 444), "The formula E = mc2 is famous but is not a display formula.", fontsize=12)
        page.insert_text((48, 500), "Another paragraph below the display equations.", fontsize=12)
        regions = _regions(page)
        formulas = _kind(regions, "formula")
        assert len(formulas) == 2, formulas
        fraction = min(formulas, key=lambda r: r.y0)
        equation = max(formulas, key=lambda r: r.y0)
        assert _contains(fraction, fitz.Rect(bar.x0, bar.y0, bar.x1, bar.y1))
        assert _contains(fraction, _line_rect(page, "a + b"))
        assert _contains(fraction, _line_rect(page, "c"))
        assert _contains(fraction, _line_rect(page, "= k"))
        assert _contains(equation, base)
        assert equation.y1 < 360
        for rect in formulas:
            assert rect.width < 300 and rect.height < 80


def test_inline_math_line_inside_prose_and_ordinary_numbers_are_not_formulas():
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=700)
        page.insert_text((50, 90), "The river moves through the valley and", fontsize=12)
        page.insert_text((50, 112), "x = 2", fontsize=12)
        page.insert_text((50, 134), "the depth changes from bank to bank.", fontsize=12)
        page.insert_text((50, 200), "The formula E = mc2 is famous in this sentence.", fontsize=12)
        page.insert_text((50, 260), "2024", fontsize=12)
        page.insert_text((50, 300), "1.2 ± 0.3", fontsize=12)
        assert _regions(page) == []


def test_math_font_only_line_and_unicode_symbols_are_supported():
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=700)
        page.insert_text((48, 80), "A paragraph that provides a plain text context around the display.", fontsize=12)
        page.insert_text((225, 280), "a b", fontsize=16, fontname="symbol")
        page.insert_text((48, 500), "The paragraph below returns to ordinary sentences.", fontsize=12)
        formulas = _kind(_regions(page), "formula")
        assert len(formulas) == 1
        assert _contains(formulas[0], _line_rect(page, "a b"))

        symbols = doc.new_page(width=500, height=700)
        symbols.insert_text((200, 250), "x² + y² = 1", fontsize=18)
        symbol_formulas = _kind(_regions(symbols), "formula")
        assert len(symbol_formulas) == 1


def test_rotated_page_returns_unrotated_coordinates_without_modifying_page():
    with fitz.open() as doc:
        page = doc.new_page(width=420, height=620)
        page.insert_text((40, 50), "Native text in an unrotated coordinate space.", fontsize=11)
        image_rect = fitz.Rect(80, 140, 250, 250)
        page.insert_image(image_rect, stream=_png(), keep_proportion=False)
        page.set_rotation(90)
        before_contents = page.read_contents()
        before_rotation = page.rotation
        before_rect = fitz.Rect(page.rect)
        regions = _regions(page)
        figures = _kind(regions, "figure")
        assert len(figures) == 1
        assert _contains(figures[0], image_rect)
        assert page.rotation == before_rotation == 90
        assert page.rect == before_rect
        assert page.read_contents() == before_contents
        assert page.mediabox == fitz.Rect(0, 0, 420, 620)
