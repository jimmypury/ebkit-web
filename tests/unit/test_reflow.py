"""阅读顺序重排（reflow.compose_blocks / join_text）的单元测试。"""

from __future__ import annotations

import fitz

from ebkit.conversion.reflow import compose_blocks, join_text

PAGE = fitz.Rect(0, 0, 600, 800)


def line(
    text: str,
    y: float,
    *,
    x0: float = 50.0,
    x1: float = 450.0,
    size: float = 10.0,
) -> tuple[str, float, fitz.Rect]:
    return (text, size, fitz.Rect(x0, y, x1, y + size * 1.2))


def texts(blocks: list[dict]) -> list[tuple[str, str]]:
    return [(b["kind"], b["text"]) for b in blocks if "text" in b]


def test_join_text_english_spacing_and_hyphenation():
    assert join_text("hello", "world") == "hello world"
    assert join_text("hello ", " world") == "hello world"
    assert join_text("hello", ",") == "hello,"
    assert join_text("(note", "wrapped)") == "(note wrapped)"
    assert join_text("informa-", "tion") == "information"
    assert join_text("well-", "known") == "wellknown"  # 小写续词按断词处理
    assert join_text("Anglo-", "Saxon") == "Anglo-Saxon"  # 大写开头保留复合词
    assert join_text("COVID-", "19") == "COVID-19"
    assert join_text("well-", "known") == "wellknown"
    assert join_text("soft\u00ad", "break") == "softbreak"
    assert join_text("", "only") == "only"
    assert join_text("only", "  ") == "only"
    assert join_text("", "") == ""


def test_join_text_chinese_and_private_use_preserved():
    assert join_text("这是一段", "中文") == "这是一段中文"
    assert join_text("使用", "Python") == "使用Python"
    assert join_text("Python", "编程") == "Python编程"
    assert join_text("你好", "，世界") == "你好，世界"
    # 私用区行内数学占位符（U+E000–U+F8FF）原样保留，且与相邻文字不加空格
    assert join_text("设\ue000", "为变量") == "设\ue000为变量"
    assert join_text("计算", "\ue001x") == "计算\ue001x"
    assert join_text("结果为", "\uf8ff。") == "结果为\uf8ff。"
    joined = join_text("函数", "\ue123")
    assert joined == "函数\ue123"
    assert "\ue123" in joined


def test_english_paragraph_joined_and_dehyphenated():
    blocks = compose_blocks(
        [
            line("This is a long line that", 100),
            line("continues with informa-", 114),
            line("tion and ends here.", 128, x1=300),
        ],
        [],
        PAGE,
        [],
    )
    assert texts(blocks) == [
        ("paragraph", "This is a long line that continues with information and ends here.")
    ]


def test_chinese_paragraph_no_extra_spaces_and_pua_preserved():
    blocks = compose_blocks(
        [
            line("这是一个中文段落，", 100),
            line("包含\ue000数学占位符", 114),
            line("以及“引号”。", 128, x1=200),
        ],
        [],
        PAGE,
        [],
    )
    assert texts(blocks) == [
        ("paragraph", "这是一个中文段落，包含\ue000数学占位符以及“引号”。")
    ]


def test_private_use_chars_kept_without_unrequested_space_changes():
    blocks = compose_blocks(
        [line("函数 \ue000 的值", 100)], [], PAGE, []
    )
    assert texts(blocks) == [("paragraph", "函数 \ue000 的值")]


def test_heading_by_font_size_stays_separate():
    blocks = compose_blocks(
        [
            line("第一章 山脊", 80, x1=300, size=20),
            line("这是正文第一行，", 120),
            line("这是正文第二行。", 134, x1=200),
        ],
        [],
        PAGE,
        [],
    )
    assert texts(blocks) == [
        ("heading", "第一章 山脊"),
        ("paragraph", "这是正文第一行，这是正文第二行。"),
    ]


def test_full_sentence_with_period_end_is_not_heading_even_if_large_or_hinted():
    blocks = compose_blocks(
        [
            line("山脊在晨雾中缓缓显现。", 80, x1=400, size=20),
            line("这是正文第一行，", 120),
            line("这是正文第二行。", 134, x1=200),
        ],
        [],
        PAGE,
        ["山脊在晨雾中缓缓显现。"],
    )
    assert texts(blocks) == [
        ("paragraph", "山脊在晨雾中缓缓显现。"),
        ("paragraph", "这是正文第一行，这是正文第二行。"),
    ]


def test_english_sentence_with_period_end_is_not_heading_even_if_hinted():
    blocks = compose_blocks(
        [
            line("This is a complete English sentence.", 80, x1=450, size=20),
            line("This is the body paragraph that follows.", 120),
        ],
        [],
        PAGE,
        ["This is a complete English sentence."],
    )
    assert texts(blocks) == [
        ("paragraph", "This is a complete English sentence."),
        ("paragraph", "This is the body paragraph that follows."),
    ]


def test_heading_from_hint_when_font_size_is_uniform():
    blocks = compose_blocks(
        [
            line("Abstract", 80, x1=200),
            line("This paragraph follows the heading.", 100),
            line("It continues on a second line.", 114, x1=300),
        ],
        [],
        PAGE,
        ["Abstract"],
    )
    assert texts(blocks) == [
        ("heading", "Abstract"),
        ("paragraph", "This paragraph follows the heading. It continues on a second line."),
    ]


def test_multiline_heading_hint_joins_and_stays_out_of_paragraph():
    blocks = compose_blocks(
        [
            line("Part One", 80, x1=200),
            line("Foundations", 96, x1=250),
            line("Body text starts here and", 120),
            line("wraps to the next line.", 134, x1=300),
        ],
        [],
        PAGE,
        ["Part One Foundations"],
    )
    assert texts(blocks) == [
        ("heading", "Part One Foundations"),
        ("paragraph", "Body text starts here and wraps to the next line."),
    ]


def test_region_preserved_and_figure_text_filtered_caption_kept():
    region = {
        "kind": "figure",
        "box": fitz.Rect(100, 150, 500, 350),
        "src": "fig1.png",
        "index": 7,
    }
    blocks = compose_blocks(
        [
            line("上文正文。", 80, x1=300),
            line("AXIS LABEL INSIDE FIGURE", 200, x0=150, x1=350),
            line("图 1 系统结构", 360, x0=200, x1=400, size=9),
            line("图 1 展示了系统结构。", 390),
        ],
        [region],
        PAGE,
        [],
    )
    assert blocks[0]["kind"] == "paragraph"
    assert blocks[1] is region
    assert blocks[1]["src"] == "fig1.png" and blocks[1]["index"] == 7
    assert texts(blocks[2:]) == [
        ("caption", "图 1 系统结构"),
        ("paragraph", "图 1 展示了系统结构。"),
    ]


def test_table_region_filtering_keeps_partially_overlapped_body_line():
    region = {"kind": "table", "box": fitz.Rect(100, 200, 500, 400)}
    blocks = compose_blocks(
        [
            line("表 1 数据汇总", 410, x0=200, x1=400, size=9),
            line("CELL A", 250, x0=150, x1=300),
            line("ROW 1", 270, x0=150, x1=300),
            # 行框只有少量落在表格内（中心在区域外）：外部正文，必须保留
            line("外部正文从表格左侧伸入一点", 250, x0=20, x1=130),
            line("位于表格下方的正文。", 450),
        ],
        [region],
        PAGE,
        [],
    )
    assert [b["kind"] for b in blocks] == ["paragraph", "table", "caption", "paragraph"]
    assert blocks[1] is region
    assert texts(blocks) == [
        ("paragraph", "外部正文从表格左侧伸入一点"),
        ("caption", "表 1 数据汇总"),
        ("paragraph", "位于表格下方的正文。"),
    ]
    assert all("CELL" not in b.get("text", "") for b in blocks)
    assert all("ROW 1" not in b.get("text", "") for b in blocks)


def test_formula_region_with_long_body_line_centered_over_it_is_kept():
    region = {"kind": "formula", "box": fitz.Rect(250, 280, 350, 320)}
    body = "E = mc^2 这个公式说明质量与能量之间的关系。"
    blocks = compose_blocks(
        [
            line("E = mc^2", 290, x0=260, x1=340, size=12),
            line(body, 300, x0=50, x1=550),
            line("公式下方的说明。", 360),
        ],
        [region],
        PAGE,
        [],
    )
    # 长正文行只有约 20% 面积落在公式区域里，不能因为中心恰在区域内而误删
    assert blocks[0] == {"kind": "paragraph", "text": body}
    assert blocks[1] is region
    assert all(b.get("text") != "E = mc^2" for b in blocks)
    assert blocks[2] == {"kind": "paragraph", "text": "公式下方的说明。"}


def test_region_dicts_keep_order_relative_to_text():
    figures = [
        {"kind": "figure", "box": fitz.Rect(50, 220, 550, 340), "name": "fig-a"},
        {"kind": "table", "box": fitz.Rect(50, 420, 550, 520), "name": "tab-b"},
    ]
    blocks = compose_blocks(
        [
            line("第一段文字。", 100),
            line("第一段第二行。", 114, x1=200),
            line("第二段文字。", 380),
            line("第三段文字。", 560),
        ],
        figures,
        PAGE,
        [],
    )
    kinds = [b["kind"] for b in blocks]
    assert kinds == ["paragraph", "figure", "paragraph", "table", "paragraph"]
    assert blocks[1] is figures[0] and blocks[3] is figures[1]
    assert texts(blocks) == [
        ("paragraph", "第一段文字。第一段第二行。"),
        ("paragraph", "第二段文字。"),
        ("paragraph", "第三段文字。"),
    ]


def test_two_column_order_with_spanning_title_and_spanning_region():
    title = line("Page Title", 40, x1=550, size=18)
    left = [
        line("Left column first line", 100, x0=50, x1=280),
        line("and its second line.", 114, x0=50, x1=280),
    ]
    right = [
        line("Right column first line", 100, x0=320, x1=550),
        line("and its second line.", 114, x0=320, x1=550),
    ]
    region = {"kind": "figure", "box": fitz.Rect(50, 300, 550, 450)}
    blocks = compose_blocks(
        [right[1], left[0], title, right[0], left[1]],
        [region],
        PAGE,
        [],
    )
    kinds = [b["kind"] for b in blocks]
    assert kinds == ["heading", "paragraph", "paragraph", "figure"]
    assert texts(blocks) == [
        ("heading", "Page Title"),
        ("paragraph", "Left column first line and its second line."),
        ("paragraph", "Right column first line and its second line."),
    ]
    assert blocks[-1] is region


def test_clear_two_column_splits_paragraphs_per_column():
    blocks = compose_blocks(
        [
            line("Right top line", 100, x0=320, x1=550),
            line("Right second line", 114, x0=320, x1=550),
            line("Left top line", 100, x0=50, x1=280),
            line("Left second line", 114, x0=50, x1=280),
        ],
        [],
        PAGE,
        [],
    )
    assert texts(blocks) == [
        ("paragraph", "Left top line Left second line"),
        ("paragraph", "Right top line Right second line"),
    ]


def test_toc_like_left_entries_and_right_page_numbers_not_two_column():
    blocks = compose_blocks(
        [
            line("Chapter One Introduction", 100, x0=50, x1=300),
            line("1", 100, x0=520, x1=540),
            line("Chapter Two Methods", 120, x0=50, x1=300),
            line("2", 120, x0=520, x1=540),
            line("Chapter Three Conclusion", 140, x0=50, x1=300),
            line("3", 140, x0=520, x1=540),
        ],
        [],
        PAGE,
        [],
    )
    assert blocks[0]["text"] == "Chapter One Introduction"
    assert blocks[1]["text"] == "1"  # 行内顺序，而不是先读完左列再读页码列
    assert blocks[2]["text"] == "Chapter Two Methods"
    assert blocks[3]["text"] == "2"


def test_lists_are_separate_items_with_wrapped_continuation():
    blocks = compose_blocks(
        [
            line("下面列出要点：", 80, x1=300),
            line("1. 第一项内容", 100, x1=400),
            line("续行内容继续说明。", 114, x0=80, x1=400),
            line("2. 第二项", 128, x1=300),
            line("后续正文。", 150, x1=500),
        ],
        [],
        PAGE,
        [],
    )
    assert texts(blocks) == [
        ("paragraph", "下面列出要点："),
        ("list", "1. 第一项内容续行内容继续说明。"),
        ("list", "2. 第二项"),
        ("paragraph", "后续正文。"),
    ]


def test_bullet_and_paren_lists_detected():
    blocks = compose_blocks(
        [
            line("• 项目甲", 100, x1=300),
            line("（一）项目乙", 114, x1=300),
            line("(a) item gamma", 128, x1=300),
        ],
        [],
        PAGE,
        [],
    )
    assert [b["kind"] for b in blocks] == ["list", "list", "list"]


def test_code_block_keeps_line_breaks_and_is_not_merged_with_prose():
    blocks = compose_blocks(
        [
            line("下面是一段代码：", 80, x1=300),
            line("def add(a, b):", 100, x1=300),
            line("    return a + b", 114, x0=70, x1=300),
            line("代码之后的正文。", 150, x1=400),
        ],
        [],
        PAGE,
        [],
    )
    assert texts(blocks) == [
        ("paragraph", "下面是一段代码："),
        ("code", "def add(a, b):\n    return a + b"),
        ("paragraph", "代码之后的正文。"),
    ]


def test_code_block_with_multiline_body_and_comment():
    blocks = compose_blocks(
        [
            line("for item in items:", 100, x1=300),
            line("    total = total + item", 114, x0=70, x1=350),
            line("    # accumulate", 128, x0=70, x1=300),
            line("done.", 160, x1=200),
        ],
        [],
        PAGE,
        [],
    )
    assert texts(blocks) == [
        ("code", "for item in items:\n    total = total + item\n    # accumulate"),
        ("paragraph", "done."),
    ]


def test_caption_wraps_over_two_lines_and_body_follows():
    region = {"kind": "figure", "box": fitz.Rect(50, 150, 550, 350)}
    blocks = compose_blocks(
        [
            line(
                "Figure 1: This is a long caption that",
                360,
                x0=50,
                x1=500,
                size=9,
            ),
            line("continues on a second line.", 374, x0=50, x1=300, size=9),
            line("Body text after the caption.", 400, x1=400),
        ],
        [region],
        PAGE,
        [],
    )
    assert blocks[0] is region
    assert texts(blocks[1:]) == [
        (
            "caption",
            "Figure 1: This is a long caption that continues on a second line.",
        ),
        ("paragraph", "Body text after the caption."),
    ]


def test_paragraph_gap_splits_without_indentation():
    blocks = compose_blocks(
        [
            line("First paragraph line one", 100),
            line("First paragraph line two", 114),
            line("Second paragraph line one", 160),
            line("Second paragraph line two", 174),
        ],
        [],
        PAGE,
        [],
    )
    assert texts(blocks) == [
        ("paragraph", "First paragraph line one First paragraph line two"),
        ("paragraph", "Second paragraph line one Second paragraph line two"),
    ]


def test_chinese_first_line_indent_starts_new_paragraph():
    blocks = compose_blocks(
        [
            line("第一段第一行内容", 100, x1=450),
            line("第一段第二行内容。", 114, x1=200),
            line("第二段首行缩进两字", 130, x0=70, x1=450),
            line("第二段第二行内容。", 144, x1=200),
        ],
        [],
        PAGE,
        [],
    )
    assert texts(blocks) == [
        ("paragraph", "第一段第一行内容第一段第二行内容。"),
        ("paragraph", "第二段首行缩进两字第二段第二行内容。"),
    ]


def test_ocr_lines_unsorted_are_reordered():
    blocks = compose_blocks(
        [
            line("第二行内容。", 114, x1=200),
            line("第一行内容，", 100, x1=450),
        ],
        [],
        PAGE,
        [],
    )
    assert texts(blocks) == [("paragraph", "第一行内容，第二行内容。")]


def test_fragments_on_same_row_are_merged_before_classification():
    blocks = compose_blocks(
        [
            line("第一章", 80, x0=100, x1=160, size=20),
            line("绪论", 80, x0=170, x1=210, size=20),
            line("正文内容。", 120, x0=50, x1=300),
        ],
        [],
        PAGE,
        ["第一章 绪论"],
    )
    assert texts(blocks) == [
        ("heading", "第一章 绪论"),
        ("paragraph", "正文内容。"),
    ]


def test_empty_and_whitespace_inputs():
    region = {"kind": "figure", "box": fitz.Rect(0, 0, 10, 10), "extra": [1, 2]}
    assert compose_blocks([], [], PAGE, []) == []
    assert compose_blocks([], [region], PAGE, [])[0] is region
    blocks = compose_blocks(
        [("   ", 10, fitz.Rect(50, 100, 100, 112)), ("\n", 10, fitz.Rect(50, 120, 100, 132))],
        [],
        PAGE,
        [],
    )
    assert blocks == []


def test_missing_size_falls_back_to_line_height():
    blocks = compose_blocks(
        [("正文内容。", 0, fitz.Rect(50, 100, 300, 112))],
        [],
        PAGE,
        [],
    )
    assert texts(blocks) == [("paragraph", "正文内容。")]


def test_large_font_split_body_sentence_with_internal_punctuation_not_heading():
    body1 = (
        "推理大模型： 推理大模型是指能够在传统的大语言模型基础上，强化推理、"
        "逻辑分析和决策能力的模型。它"
    )
    body2 = (
        "们通常具备额外的技术，比如强化学习、神经符号推理、元学习等，"
        "来增强其推理和问题解决能力。"
    )
    blocks = compose_blocks(
        [
            line("推理模型", 60, x1=200, size=40),
            line(body1, 100, x1=450, size=18),
            line(body2, 122, x1=450, size=18),
            line("普通正文行，用来说明问题。", 150, x0=68, x1=450, size=18),
        ],
        [],
        PAGE,
        ["推理模型", body1],
    )
    assert texts(blocks) == [
        ("heading", "推理模型"),
        ("paragraph", body1 + body2),
        ("paragraph", "普通正文行，用来说明问题。"),
    ]


def test_small_font_lines_do_not_lower_body_size_and_make_body_headings():
    lines = [
        line("Reasoning Models", 60, x1=250, size=40),
        line(
            "Large language models can reason through a problem step by step",
            120,
            x1=450,
            size=18,
        ),
        line(
            "and they combine planning with search to improve accuracy on tasks.",
            145,
            x1=450,
            size=18,
        ),
    ]
    lines += [
        line(f"cell {i}", 600 + i * 20, x1=150, size=14.1) for i in range(8)
    ]
    blocks = compose_blocks(lines, [], PAGE, [])
    assert blocks[0] == {"kind": "heading", "text": "Reasoning Models"}
    assert all(block["kind"] != "heading" for block in blocks[1:])
    joined = "".join(block["text"] for block in blocks[1:])
    assert "Large language models can reason through a problem step by step" in joined
    assert "improve accuracy on tasks." in joined


def test_large_font_body_line_with_internal_comma_not_heading():
    blocks = compose_blocks(
        [
            line("这是正文的第一行，", 80, size=20),
            line("接着继续写下去。", 100, x1=300, size=20),
        ],
        [],
        PAGE,
        ["这是正文的第一行，"],
    )
    assert texts(blocks) == [
        ("paragraph", "这是正文的第一行，接着继续写下去。"),
    ]


def test_code_method_chain_lines_stay_in_one_block():
    blocks = compose_blocks(
        [
            line("io::stdin()", 100, x1=200),
            line(".read_line(&mut guess)", 114, x1=250),
            line('.expect("Failed to read line");', 128, x1=350),
            line('println!("You guessed: {}", guess);', 142, x1=350),
            line("下面的正文。", 170, x1=300),
        ],
        [],
        PAGE,
        [],
    )
    assert texts(blocks) == [
        (
            "code",
            "io::stdin()\n.read_line(&mut guess)\n"
            '.expect("Failed to read line");\n'
            'println!("You guessed: {}", guess);',
        ),
        ("paragraph", "下面的正文。"),
    ]


def test_code_block_keeps_simple_statements_and_stops_at_prose():
    blocks = compose_blocks(
        [
            line("def f():", 100, x1=200),
            line("    pass", 114, x0=70, x1=150),
            line("注意下面的说明：", 140, x1=300),
            line("正文继续。", 154, x0=68, x1=232),
        ],
        [],
        PAGE,
        [],
    )
    assert texts(blocks) == [
        ("code", "def f():\n    pass"),
        ("paragraph", "注意下面的说明："),
        ("paragraph", "正文继续。"),
    ]


def test_generous_uniform_line_spacing_does_not_split_every_line():
    def glyph(text: str, y: float) -> tuple[str, float, fitz.Rect]:
        return (text, 13.0, fitz.Rect(60, y, 420, y + 13.0))

    blocks = compose_blocks(
        [
            glyph("这是行距宽松的正文第一行，", 100),
            glyph("第二行继续说明同一个段落", 130),
            glyph("第三行接着说下去，", 160),
            glyph("第四行结束这一段。", 190),
            glyph("另一段从较大的段间距开始，", 245),
            glyph("并在下一行结束。", 275),
        ],
        [],
        PAGE,
        [],
    )
    # 行间空隙 17pt 大于 1.2 倍字高（15.6pt），但这是本文档的均匀行距，
    # 只有 42pt 的段间距才应分段。
    assert texts(blocks) == [
        (
            "paragraph",
            "这是行距宽松的正文第一行，第二行继续说明同一个段落第三行接着说下去，"
            "第四行结束这一段。",
        ),
        ("paragraph", "另一段从较大的段间距开始，并在下一行结束。"),
    ]


def test_numbered_item_with_closing_paren_keeps_continuation_at_margin():
    blocks = compose_blocks(
        [
            line("3）编号条目的第一行内容", 100, x0=80, x1=400),
            line("续行回到页面左边界继续。", 114, x0=50, x1=400),
            line("4）下一条目。", 128, x0=80, x1=250),
        ],
        [],
        PAGE,
        [],
    )
    assert texts(blocks) == [
        ("list", "3）编号条目的第一行内容续行回到页面左边界继续。"),
        ("list", "4）下一条目。"),
    ]


def test_text_regions_merge_lines_of_same_paragraph():
    region = fitz.Rect(40, 90, 460, 175)
    blocks = compose_blocks(
        [
            line("段落第一行，", 100, x1=300),
            line("间隔较大仍然属于同一段。", 150, x1=200),
        ],
        [],
        PAGE,
        [],
        text_regions=[region],
    )
    assert texts(blocks) == [
        ("paragraph", "段落第一行，间隔较大仍然属于同一段。"),
    ]


def test_text_regions_keep_adjacent_paragraphs_separate():
    blocks = compose_blocks(
        [
            line("第一段第一行", 100),
            line("第一段第二行", 114),
            line("第二段第一行", 128),
            line("第二段第二行", 142),
        ],
        [],
        PAGE,
        [],
        text_regions=[
            fitz.Rect(40, 95, 460, 126),
            fitz.Rect(40, 121, 460, 156),
        ],
    )
    # 行距、字号、左边界都相同，单靠几何会合成一段；模型的两个段落框
    # 必须让它们保持为两段。
    assert texts(blocks) == [
        ("paragraph", "第一段第一行第一段第二行"),
        ("paragraph", "第二段第一行第二段第二行"),
    ]


def test_text_regions_ignore_invalid_boxes_and_uncovered_lines():
    blocks = compose_blocks(
        [
            line("框外上一段。", 80, x1=300),
            line("框内第一行，", 110, x1=300),
            line("框内第二行。", 124, x1=200),
            line("框外下一段。", 170, x1=300),
        ],
        [],
        PAGE,
        [],
        text_regions=["bad", fitz.Rect(40, 105, 460, 132)],
    )
    assert texts(blocks) == [
        ("paragraph", "框外上一段。"),
        ("paragraph", "框内第一行，框内第二行。"),
        ("paragraph", "框外下一段。"),
    ]


def test_numbered_prose_inside_model_block_is_not_a_heading():
    blocks = compose_blocks([
        line('第一章 实验', 60, size=20),
        line('2.1 这是一行带有章节编号的长段落开头', 100, x0=74),
        line('下一行仍是这个段落的内容。', 131),
        line('这是有明确首行缩进的新段落。', 162, x0=74),
    ], [], PAGE, ['第一章 实验'], text_regions=[fitz.Rect(42, 90, 465, 183)])
    assert texts(blocks) == [
        ('heading', '第一章 实验'),
        ('paragraph', '2.1 这是一行带有章节编号的长段落开头下一行仍是这个段落的内容。'),
        ('paragraph', '这是有明确首行缩进的新段落。'),
    ]


def test_tabbed_list_marker_attaches_to_body_in_same_region():
    blocks = compose_blocks([
        line('1）', 100, x0=50, x1=62),
        line('编号之后是较宽的空隙', 100, x0=92, x1=420),
        line('并且本行延续上行。', 126, x0=72, x1=245),
    ], [], PAGE, [], text_regions=[fitz.Rect(45, 90, 450, 145)])
    assert texts(blocks) == [('list', '1） 编号之后是较宽的空隙并且本行延续上行。')]
