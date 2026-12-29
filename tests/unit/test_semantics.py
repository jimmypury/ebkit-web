"""语义恢复（semantics.recover_semantics）的合成正反例。"""

from __future__ import annotations

import copy

import fitz

from ebkit.conversion.semantics import recover_semantics

PAGE = fitz.Rect(0, 0, 600, 800)
TOP = (50, 100, 400, 130)
BOTTOM = (50, 700, 400, 730)


def block(kind: str, text: str | None = None, box=TOP, **extra) -> dict:
    item = {"kind": kind, "box": fitz.Rect(box)}
    if text is not None:
        item["text"] = text
    item.update(extra)
    return item


def test_toc_matches_this_page_heading_and_level():
    blocks = [
        block("paragraph", "第1章 绪论"),
        block("paragraph", "1.2 研究背景"),
        block("heading", "SUMMARY", level=4),
        block("paragraph", "未列入目录的段落"),
        block("paragraph", "Overview"),
        block("heading", "Overview", level=3),
    ]
    toc = [
        [1, "第一章  绪论", 3],
        [2, "1.2 研究背景", 3],
        [2, "Summary", 3],
        [1, "其他页标题", 5],
        [1, "Overview", 3],
        [2, "Overview", 3],
        [9, "过深层级", 3],
    ]
    recover_semantics(blocks, toc=toc, page_no=3, page_rect=PAGE)
    assert [(b["kind"], b.get("level")) for b in blocks[:5]] == [
        ("heading", 1),
        ("heading", 2),
        ("heading", 2),
        ("paragraph", None),
        ("paragraph", None),
    ]
    assert blocks[4].get("level") is None  # 同页同名多层级：不猜
    assert blocks[5]["level"] == 3  # 未匹配的标题保持原 level
    assert blocks[1]["text"] == "1.2 研究背景"

    deep = [block("paragraph", "过深层级")]
    recover_semantics(deep, toc=toc, page_no=3, page_rect=PAGE)
    assert deep[0]["kind"] == "heading" and deep[0]["level"] == 6


def test_numbered_headings_levels_and_negative_cases():
    blocks = [
        block("heading", "第2章 方法", level=9),
        block("heading", "第2节 细节"),
        block("heading", "Chapter 4 Results"),
        block("heading", "Section 4.2 Setup"),
        block("heading", "1.2.3.4.5.6.7 Too Deep"),
        block("heading", "1.3 Results"),
        block("heading", "Unnumbered heading", level=2),
        block("paragraph", "1.4 Methods"),
        block("paragraph", "第3节 实验"),
        block("paragraph", "3.14 是圆周率"),
        block("paragraph", "1.2 million people were affected"),
        block("paragraph", "2 Results"),
        block("paragraph", "1. First item"),
        block("paragraph", "2024 年是重要的一年。"),
        block("list", "1.2 列表中的编号"),
    ]
    recover_semantics(blocks, toc=[], page_no=1, page_rect=PAGE)
    got = [(b["kind"], b.get("level")) for b in blocks]
    assert got == [
        ("heading", 1),
        ("heading", 2),
        ("heading", 1),
        ("heading", 2),
        ("heading", 6),
        ("heading", 2),
        ("heading", 2),
        ("heading", 2),
        ("heading", 2),
        ("paragraph", None),
        ("paragraph", None),
        ("paragraph", None),
        ("paragraph", None),
        ("paragraph", None),
        ("list", None),
    ]


def test_toc_wins_over_numbering_and_unnumbered_paragraph_untouched():
    blocks = [block("paragraph", "1. Overview"), block("paragraph", "Overview")]
    toc = [[2, "Overview", 1]]
    recover_semantics(blocks, toc=toc, page_no=1, page_rect=PAGE)
    assert blocks[0]["kind"] == "heading" and blocks[0]["level"] == 2
    assert blocks[1]["kind"] == "heading" and blocks[1]["level"] == 2


def test_inline_mentions_lists_references_and_non_text_blocks_stay():
    blocks = [
        block("paragraph", "As shown in Chapter 3, the method works."),
        block("paragraph", "See Section 3.2 for details."),
        block("list", "1.2 Methods"),
        block("formula", "1.2 x = y"),
        block("paragraph", "参考文献"),
        block("paragraph", "1. Smith, J. (2020). A study. Journal, 12(3), 45-67."),
        block("paragraph", "1.1 张三. 研究[J]. 2020."),
        block("heading", "1. Smith, J. (2020). A study.", level=1),
        block("paragraph", "1.2 参考文献条目"),
        block("heading", "第4章 新章节"),
        block("paragraph", "1.2 New Section"),
    ]
    recover_semantics(blocks, toc=[], page_no=1, page_rect=PAGE)
    got = [(b["kind"], b.get("level")) for b in blocks]
    assert got == [
        ("paragraph", None),
        ("paragraph", None),
        ("list", None),
        ("formula", None),
        ("paragraph", None),
        ("paragraph", None),
        ("paragraph", None),
        ("paragraph", None),
        ("paragraph", None),
        ("heading", 1),
        ("heading", 2),
    ]
    assert "level" not in blocks[7]


def test_captions_require_standalone_label_and_title_like_rest():
    blocks = [
        block("paragraph", "图 1 系统结构"),
        block("paragraph", "Figure 2. Architecture"),
        block("paragraph", "表 3：参数"),
        block("paragraph", "Table 4 Results"),
        block("paragraph", "Table 5. Results."),
        block("paragraph", "图一 系统结构"),
        block("paragraph", "图 1 显示了系统结构。"),
        block("paragraph", "图 1 中给出了参数。"),
        block("paragraph", "Figure 1 shows the results."),
        block("paragraph", "As shown in Figure 4, the result holds."),
        block("paragraph", "图1所示"),
        block("paragraph", "图书馆 3 号"),
        block("list", "图 5 列表中的图注"),
    ]
    recover_semantics(blocks, toc=[], page_no=1, page_rect=PAGE)
    assert [b["kind"] for b in blocks] == [
        "caption",
        "caption",
        "caption",
        "caption",
        "caption",
        "caption",
        "paragraph",
        "paragraph",
        "paragraph",
        "paragraph",
        "paragraph",
        "paragraph",
        "list",
    ]


def test_footnotes_need_bottom_position_and_marker():
    blocks = [
        block("paragraph", "1. See note.", BOTTOM),
        block("paragraph", "[2] A second note.", BOTTOM),
        block("paragraph", "注：补充说明。", BOTTOM),
        block("paragraph", "1. 这不是脚注因为不在页底。", TOP),
        block("paragraph", "页底普通正文没有标记。", BOTTOM),
        block("list", "1. 页底普通列表", BOTTOM),
        block("list", "[3] 强标记列表项", BOTTOM),
        block("heading", "1.3 页底小标题", BOTTOM),
        block("paragraph", "1. “引文在脚注里。”", BOTTOM),
        block("paragraph", "“上方的引文。”", TOP),
    ]
    recover_semantics(blocks, toc=[], page_no=1, page_rect=PAGE)
    assert [b["kind"] for b in blocks] == [
        "footnote",
        "footnote",
        "footnote",
        "paragraph",
        "paragraph",
        "list",
        "footnote",
        "heading",
        "footnote",
        "quote",
    ]
    assert blocks[7]["level"] == 2


def test_reference_entries_at_page_bottom_are_not_footnotes():
    blocks = [
        block("heading", "References"),
        block("paragraph", "[1] Smith, J. (2020). A study.", BOTTOM),
        block("paragraph", "1. 张三. 书名[M]. 2020.", BOTTOM),
        block("list", "[2] Brown, A. (2019). Another study.", BOTTOM),
        block("heading", "第5章 新章节"),
        block("paragraph", "[3] 页底的真正脚注。", BOTTOM),
    ]
    recover_semantics(blocks, toc=[], page_no=1, page_rect=PAGE)
    assert [b["kind"] for b in blocks] == [
        "heading",
        "paragraph",
        "paragraph",
        "list",
        "heading",
        "footnote",
    ]


def test_quotes_only_when_whole_block_is_quoted():
    blocks = [
        block("paragraph", "“这是一段完整的引用文字。”"),
        block("paragraph", '"A complete English quotation."'),
        block("paragraph", "「引用」"),
        block("paragraph", "> 缩进引用"),
        block("paragraph", "He said “hello” and left."),
        block("paragraph", "“前半句” 还有后文"),
        block("paragraph", "“未闭合的引用"),
        block("paragraph", '""'),
        block("heading", "“引号标题”", level=2),
        block("list", "“列表中的引号”"),
        block("code", "x = “...”"),
    ]
    recover_semantics(blocks, toc=[], page_no=1, page_rect=PAGE)
    assert [b["kind"] for b in blocks] == [
        "quote",
        "quote",
        "quote",
        "quote",
        "paragraph",
        "paragraph",
        "paragraph",
        "paragraph",
        "heading",
        "list",
        "code",
    ]
    assert blocks[8]["level"] == 2


def test_only_kind_and_level_change_and_block_order_is_preserved():
    blocks = [
        block("paragraph", "第1章 绪论", (50, 80, 300, 110),
              scripts={"\ue000": ("math", {"text": "x", "size": 10.0})}),
        block("paragraph", "图 1 系统结构", (50, 200, 300, 230)),
        block("paragraph", "1. See note.", (50, 720, 300, 745)),
        block("paragraph", "“引用。”", (50, 300, 300, 330)),
        block("figure", box=(50, 400, 300, 500)),
    ]
    before = copy.deepcopy(blocks)
    recover_semantics(blocks, toc=[], page_no=2, page_rect=PAGE)
    assert len(blocks) == len(before)
    for old, new in zip(before, blocks):
        assert new.get("text") == old.get("text")
        assert new["box"] == old["box"]
        assert new.get("scripts") == old.get("scripts")
        assert set(new) - set(old) <= {"level"}
        assert {k: new[k] for k in new if k not in ("kind", "level")} == {
            k: old[k] for k in old if k not in ("kind", "level")
        }
    assert [b["kind"] for b in blocks] == ["heading", "caption", "footnote", "quote", "figure"]
    assert blocks[0]["level"] == 1
    assert blocks[0]["scripts"] == before[0]["scripts"]


def test_blocks_without_text_and_malformed_inputs_are_untouched():
    blocks = [
        block("figure", box=(50, 100, 400, 300)),
        block("table", "Table grid", box=(50, 320, 400, 500)),
        {"kind": "paragraph", "box": fitz.Rect(50, 520, 400, 550)},
        {"kind": "paragraph", "text": "   ", "box": fitz.Rect(50, 560, 400, 590)},
    ]
    before = copy.deepcopy(blocks)
    recover_semantics(blocks, toc=[None, ["bad"], [1, "x", "not-a-page"]], page_no=1,
                      page_rect=PAGE)
    assert blocks == before
