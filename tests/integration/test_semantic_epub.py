"""structured blocks 的 EPUB 语义与导航：标题级别、引文/脚注、列表、图注、锚点。"""

from __future__ import annotations

import posixpath
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import fitz

from ebkit.conversion.epub import write_epub

XHTML = "{http://www.w3.org/1999/xhtml}"
EPUB = "{http://www.idpf.org/2007/ops}"
NCX = "{http://www.daisy.org/z3986/2005/ncx/}"


def _png(path: Path, label: bytes = b"x") -> Path:
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + label)
    return path


def _write(tmp_path: Path, pages: list[dict], toc: list[list], name: str = "book.epub") -> Path:
    target = tmp_path / name
    write_epub(target, title="语义书", author="作者", pages=pages, toc=toc, language="zh-CN")
    return target


def _resolve(base: str, ref: str) -> tuple[str, str]:
    target, _, fragment = ref.partition("#")
    if not target:
        return base, fragment
    return posixpath.normpath(posixpath.join(posixpath.dirname(base), target)), fragment


def _docs(zf: zipfile.ZipFile) -> list[ET.Element]:
    return [
        ET.fromstring(zf.read(name))
        for name in sorted(zf.namelist())
        if name.startswith("OEBPS/text/")
    ]


def _nav_outline(zf: zipfile.ZipFile) -> list[tuple[int, str, str]]:
    root = ET.fromstring(zf.read("OEBPS/nav.xhtml"))
    nav = [
        element
        for element in root.iter(f"{XHTML}nav")
        if element.attrib.get(f"{EPUB}type") == "toc"
    ][0]
    out: list[tuple[int, str, str]] = []

    def walk(ol: ET.Element, level: int) -> None:
        for li in ol.findall(f"{XHTML}li"):
            anchor = li.find(f"{XHTML}a")
            assert anchor is not None
            out.append((level, anchor.text or "", anchor.attrib["href"]))
            child = li.find(f"{XHTML}ol")
            if child is not None:
                walk(child, level + 1)

    top = nav.find(f"{XHTML}ol")
    assert top is not None
    walk(top, 1)
    return out


def _ncx_outline(zf: zipfile.ZipFile) -> list[tuple[int, str, str]]:
    root = ET.fromstring(zf.read("OEBPS/toc.ncx"))
    out: list[tuple[int, str, str]] = []

    def walk(parent: ET.Element, level: int) -> None:
        for point in parent.findall(f"{NCX}navPoint"):
            label = point.find(f"{NCX}navLabel/{NCX}text")
            content = point.find(f"{NCX}content")
            assert label is not None and content is not None
            out.append((level, label.text or "", content.attrib["src"]))
            walk(point, level + 1)

    walk(root.find(f"{NCX}navMap"), 1)
    return out


def test_heading_levels_quote_and_footnote_with_escaping(tmp_path: Path):
    pages = [
        {
            "text": "第一章 <开始> & \"引号\"",
            "blocks": [
                {"kind": "heading", "text": "第一章 <开始> & \"引号\"", "level": 1},
                {"kind": "heading", "text": "三级标题", "level": 3},
                {"kind": "heading", "text": "默认二级标题"},
                {"kind": "heading", "text": "过大级别", "level": 9},
                {"kind": "heading", "text": "非法级别", "level": "bad"},
                {"kind": "quote", "text": "引文 & <标记>"},
                {"kind": "footnote", "text": "[1] 脚注 & <内容>"},
                {"kind": "paragraph", "text": "正文 & <p>"},
            ],
        }
    ]
    toc = [[1, "第一章 <开始> & \"引号\"", 1]]
    target = _write(tmp_path, pages, toc)
    with zipfile.ZipFile(target) as zf:
        raw = zf.read("OEBPS/text/page-0001.xhtml").decode("utf-8")
        root = ET.fromstring(raw)
        assert root.find(".//{*}h1[@class='heading']") is not None
        assert root.find(".//{*}h1").attrib["id"] == "heading-1-0"
        assert "第一章 <开始> & \"引号\"" == "".join(root.find(".//{*}h1").itertext())
        assert "".join(root.find(".//{*}h3").itertext()) == "三级标题"
        assert root.find(".//{*}h6") is not None  # 越界整数夹到 6
        ha2 = [h for h in root.iter(f"{XHTML}h2") if "".join(h.itertext()) == "默认二级标题"]
        bad2 = [h for h in root.iter(f"{XHTML}h2") if "".join(h.itertext()) == "非法级别"]
        assert len(ha2) == 1 and len(bad2) == 1
        quote = root.find(".//{*}blockquote[@class='quote']")
        assert quote is not None and "".join(quote.itertext()) == "引文 & <标记>"
        foot = root.find(".//{*}aside[@class='footnote']")
        assert foot is not None
        assert foot.attrib.get(f"{EPUB}type") == "footnote"
        assert foot.attrib.get("role") == "doc-footnote"
        assert "".join(foot.itertext()) == "[1] 脚注 & <内容>"
        paragraph = root.find(".//{*}p[@class='paragraph']")
        assert paragraph is not None and "".join(paragraph.itertext()) == "正文 & <p>"
        assert "<script" not in raw.lower()
        assert "&lt;开始&gt;" in raw and "&amp;" in raw


def test_consecutive_lists_use_real_lists_without_duplicate_markers(tmp_path: Path):
    blocks = [
        {"kind": "paragraph", "text": "前文。"},
        {"kind": "list", "text": "1. 第一项 & <A>"},
        {"kind": "list", "text": "2. 第二项"},
        {"kind": "list", "text": "• 项目甲"},
        {"kind": "list", "text": "• 项目乙"},
        {"kind": "list", "text": "3. 第三项"},
        {"kind": "list", "text": "5. 第五项"},
        {"kind": "list", "text": "（一）子项甲"},
        {"kind": "list", "text": "（二）子项乙"},
        {"kind": "list", "text": "a. alpha one"},
        {"kind": "list", "text": "b. alpha two"},
        {"kind": "list", "text": "1) 括号项"},
        {"kind": "list", "text": "2) 另一项"},
        {"kind": "paragraph", "text": "后文。"},
    ]
    target = _write(tmp_path, [{"blocks": blocks, "text": "前文。\n后文。"}], [])
    with zipfile.ZipFile(target) as zf:
        root = ET.fromstring(zf.read("OEBPS/text/page-0001.xhtml"))
        ols = root.findall(".//{*}ol")
        assert len(ols) == 5
        assert len(root.findall(".//{*}ul")) == 1
        assert root.find(".//{*}p[@class='list']") is None

        first = ols[0]
        assert [li.text for li in first.findall("{*}li")] == ["第一项 & <A>", "第二项"]
        assert first.get("start") is None

        second = ols[1]
        assert second.get("start") == "3"
        lis = second.findall("{*}li")
        assert [li.text for li in lis] == ["第三项", "第五项"]
        assert lis[0].get("value") is None and lis[1].get("value") == "5"

        ul = root.find(".//{*}ul")
        assert [li.text for li in ul.findall("{*}li")] == ["项目甲", "项目乙"]

        third = ols[2]
        assert third.get("class") == "list-plain"
        markers = [span.text for span in third.findall(".//{*}span[@class='list-marker']")]
        assert markers == ["（一）", "（二）"]
        assert ["".join(li.itertext()) for li in third.findall("{*}li")] == [
            "（一）子项甲",
            "（二）子项乙",
        ]

        fourth = ols[3]
        assert fourth.get("style") == "list-style-type: lower-alpha"
        assert [li.text for li in fourth.findall("{*}li")] == ["alpha one", "alpha two"]

        fifth = ols[4]
        assert fifth.get("class") == "list-plain"
        assert [span.text for span in fifth.findall(".//{*}span[@class='list-marker']")] == [
            "1)",
            "2)",
        ]
        assert ["".join(li.itertext()) for li in fifth.findall("{*}li")] == [
            "1) 括号项",
            "2) 另一项",
        ]

        body = "".join(root.itertext())
        assert body.count("第一项 & <A>") == 1
        assert body.count("（一）") == 1
        # 原生列表由 CSS 生成标记，条目前不能再带文字标记；list-plain 则保留一次显式标记。
        for parent in [root.find(".//{*}ul"), ols[0], ols[1], ols[3]]:
            for li in parent.findall("{*}li"):
                assert not re.match(r"^(?:[•●]|\d+[.)、．）])", "".join(li.itertext()))
        for parent in (third, fifth):
            for li in parent.findall("{*}li"):
                marker = li.find("{*}span[@class='list-marker']")
                text = "".join(li.itertext())
                assert marker is not None and text.startswith(marker.text)
                assert text.count(marker.text) == 1


def test_captions_alt_and_table_structure(tmp_path: Path):
    figure = _png(tmp_path / "figure.png", b"fig")
    table_image = _png(tmp_path / "table.png", b"tab")
    formula = _png(tmp_path / "formula.png", b"formula")
    blocks = [
        {"kind": "figure", "image": figure, "ratio": 0.8, "alt": '自定义 & "alt"'},
        {"kind": "caption", "text": "图 1 结构 & <说明>"},
        {"kind": "paragraph", "text": "正文。"},
        {"kind": "caption", "text": "表 1 观测 & 记录"},
        {"kind": "table", "image": table_image},
        {"kind": "formula", "image": formula, "ratio": 0.4},
        {"kind": "caption", "text": "（1）公式说明"},
        {"kind": "figure", "image": figure},
        {"kind": "paragraph", "text": "隔开的段落。"},
        {"kind": "caption", "text": "远离的图注 & <保留>"},
    ]
    target = _write(tmp_path, [{"blocks": blocks, "text": "正文。"}], [])
    with zipfile.ZipFile(target) as zf:
        raw = zf.read("OEBPS/text/page-0001.xhtml").decode("utf-8")
        root = ET.fromstring(raw)
        figures = root.findall(".//{*}figure")
        assert [f.get("class") for f in figures] == ["figure", "table", "formula", "figure"]
        first, table, formula_figure, far = figures

        image = first.find("{*}img")
        assert image is not None
        assert image.get("alt") == '自定义 & "alt"'
        assert image.get("src") == "../images/asset-1-0.png"
        caption = first.find("{*}figcaption")
        assert caption is not None
        assert "".join(caption.itertext()) == "图 1 结构 & <说明>"

        table_image_el = table.find("{*}img")
        assert table_image_el is not None
        assert table_image_el.get("alt") == "表 1 观测 & 记录"
        table_caption = table.find("{*}figcaption")
        assert table_caption is not None
        assert "".join(table_caption.itertext()) == "表 1 观测 & 记录"

        formula_image = formula_figure.find("{*}img")
        assert formula_image is not None and "width:50%" in formula_image.get("style")
        formula_caption = formula_figure.find("{*}figcaption")
        assert formula_caption is not None
        assert "".join(formula_caption.itertext()) == "（1）公式说明"

        assert far.find("{*}figcaption") is None
        assert far.find("{*}img").get("alt") == "插图"

        standalone = root.findall(".//{*}p[@class='caption']")
        assert len(standalone) == 1
        assert "".join(standalone[0].itertext()) == "远离的图注 & <保留>"
        assert "&amp;" in raw and "&lt;说明&gt;" in raw
        assert "<script" not in raw.lower()

        opf = ET.fromstring(zf.read("OEBPS/content.opf"))
        manifest = {item.attrib["href"] for item in opf.findall(".//{*}manifest/{*}item")}
        for name in (
            "images/asset-1-0.png",
            "images/asset-1-4.png",
            "images/asset-1-5.png",
            "images/asset-1-7.png",
        ):
            assert name in manifest
            assert "OEBPS/" + name in zf.namelist()


def test_table_rows_caption_association_and_escaping(tmp_path: Path):
    figure = _png(tmp_path / "f.png", b"f")
    page1 = {
        "text": "",
        "blocks": [
            {
                "kind": "table",
                "rows": [
                    [{"text": "A & <1>"}, {"text": "2"}],
                    [{"text": "B", "colspan": 2, "rowspan": 1}],
                ],
                "caption": "表 2 语义 & 标题",
            },
            {"kind": "caption", "text": "图 9 单独图注"},
            {"kind": "caption", "text": "图 3 画在图上"},
            {"kind": "figure", "image": figure},
            {"kind": "paragraph", "text": "隔开。"},
            {"kind": "table", "rows": [[{"text": "X"}]]},
        ],
    }
    page2 = {
        "text": "",
        "blocks": [
            {"kind": "caption", "text": "图 4 不属于表"},
            {"kind": "paragraph", "text": "之后。"},
            {"kind": "table", "rows": [[{"text": "Y"}]]},
        ],
    }
    target = _write(tmp_path, [page1, page2], [])
    with zipfile.ZipFile(target) as zf:
        root = ET.fromstring(zf.read("OEBPS/text/page-0001.xhtml"))
        tables = root.findall(".//{*}figure[@class='table']")
        assert len(tables) == 3
        first = tables[0]
        assert first.find("{*}div[@class='table-wrap']/{*}table") is not None
        caption = first.find("{*}figcaption")
        assert caption is not None
        assert "".join(caption.itertext()) == "表 2 语义 & 标题"
        cells = first.findall(".//{*}td")
        assert "".join(cells[0].itertext()) == "A & <1>"
        assert cells[2].get("colspan") == "2"
        assert cells[2].get("rowspan") is None or cells[2].get("rowspan") == "1"
        assert first.find(".//{*}td").get("colspan") is None
        assert tables[1].find("{*}figcaption") is None
        assert tables[2].find("{*}figcaption") is None

        figure_el = root.find(".//{*}figure[@class='figure']")
        assert figure_el is not None
        fig_caption = figure_el.find("{*}figcaption")
        assert fig_caption is not None
        assert "".join(fig_caption.itertext()) == "图 3 画在图上"

        standalone = ["".join(p.itertext()) for p in root.findall(".//{*}p[@class='caption']")]
        assert standalone == ["图 9 单独图注", "图 4 不属于表"]
        raw = zf.read("OEBPS/text/page-0001.xhtml").decode("utf-8")
        assert "&amp; &lt;1&gt;" in raw
        _docs(zf)


def test_cross_page_paragraph_continuation_and_list_safety(tmp_path: Path):
    pages = [
        {
            "text": "",
            "blocks": [
                {"kind": "paragraph", "text": "This paragraph continues across"},
            ],
        },
        {
            "text": "",
            "blocks": [
                {"kind": "paragraph", "text": "the old page boundary."},
                {"kind": "list", "text": "1. 第一项"},
            ],
        },
        {
            "text": "",
            "blocks": [
                {"kind": "list", "text": "2. 第二项"},
                {"kind": "paragraph", "text": "列表后的正文。"},
            ],
        },
        {"text": "", "blocks": [{"kind": "paragraph", "text": "普通新段。"}]},
    ]
    target = _write(tmp_path, pages, [[1, "全书", 1]])
    with zipfile.ZipFile(target) as zf:
        docs = _docs(zf)
        assert len(docs) == 1
        root = docs[0]
        paragraphs = ["".join(p.itertext()) for p in root.findall(".//{*}p[@class='paragraph']")]
        assert any("This paragraph continues across the old page boundary." in p for p in paragraphs)
        assert not any("第一项" in p for p in paragraphs)
        assert ["".join(li.itertext()) for li in root.findall(".//{*}li")] == [
            "第一项",
            "第二项",
        ]
        spans = [
            element
            for element in root.iter(f"{XHTML}span")
            if element.attrib.get("role") == "doc-pagebreak"
        ]
        assert [s.attrib["id"] for s in spans] == [
            "page-0001",
            "page-0002",
            "page-0003",
            "page-0004",
        ]
        merged = [
            p
            for p in root.findall(".//{*}p[@class='paragraph']")
            if "old page boundary" in "".join(p.itertext())
        ]
        assert len(merged) == 1
        assert merged[0].find(".//{*}span[@id='page-0002']") is not None


def test_page_ending_in_list_does_not_splice_next_paragraph(tmp_path: Path):
    pages = [
        {
            "text": "",
            "blocks": [
                {"kind": "paragraph", "text": "前文。"},
                {"kind": "list", "text": "1. 只有列表项"},
            ],
        },
        {"text": "", "blocks": [{"kind": "paragraph", "text": "续文没有句号"}]},
    ]
    target = _write(tmp_path, pages, [])
    with zipfile.ZipFile(target) as zf:
        root = _docs(zf)[0]
        assert ["".join(li.itertext()) for li in root.findall(".//{*}li")] == ["只有列表项"]
        assert [
            "".join(p.itertext()) for p in root.findall(".//{*}p[@class='paragraph']")
        ] == ["前文。", "续文没有句号"]
        assert root.find(".//{*}ol") is not None


def test_quote_and_footnote_do_not_break_cross_page_splicing(tmp_path: Path):
    pages = [
        {
            "text": "",
            "blocks": [
                {"kind": "quote", "text": "未完引文"},
                {"kind": "footnote", "text": "脚注内容"},
            ],
        },
        {"text": "", "blocks": [{"kind": "paragraph", "text": "下一页正文"}]},
    ]
    target = _write(tmp_path, pages, [])
    with zipfile.ZipFile(target) as zf:
        root = _docs(zf)[0]
        assert "".join(root.find(".//{*}blockquote").itertext()) == "未完引文"
        assert "".join(root.find(".//{*}aside").itertext()) == "脚注内容"
        paragraphs = ["".join(p.itertext()) for p in root.findall(".//{*}p[@class='paragraph']")]
        assert paragraphs == ["下一页正文"]


def test_nav_ncx_and_pagebreak_anchors_with_structured_blocks(tmp_path: Path):
    pages = [
        {
            "text": "",
            "blocks": [
                {"kind": "heading", "text": "第一章", "level": 1},
                {"kind": "paragraph", "text": "甲"},
            ],
        },
        {
            "text": "",
            "blocks": [
                {"kind": "heading", "text": "第一节", "level": 2},
                {"kind": "paragraph", "text": "乙"},
            ],
        },
        {
            "text": "",
            "blocks": [
                {"kind": "heading", "text": "第二章", "level": 1},
                {"kind": "paragraph", "text": "丙"},
            ],
        },
    ]
    toc = [[1, "第一章", 1], [2, "第一节", 2], [1, "第二章", 3]]
    target = _write(tmp_path, pages, toc)
    with zipfile.ZipFile(target) as zf:
        nav = _nav_outline(zf)
        ncx = _ncx_outline(zf)
        assert nav == ncx
        assert nav == [
            (1, "第一章", "text/page-0001.xhtml"),
            (2, "第一节", "text/page-0001.xhtml#page-0002"),
            (1, "第二章", "text/page-0003.xhtml"),
        ]
        assert sum(name.startswith("OEBPS/text/") for name in zf.namelist()) == 2
        for _, _, href in nav:
            path, fragment = _resolve("OEBPS/nav.xhtml", href)
            assert path in zf.namelist()
            root = ET.fromstring(zf.read(path))
            if fragment:
                assert any(element.attrib.get("id") == fragment for element in root.iter())
        spans = [
            s
            for name in zf.namelist()
            if name.startswith("OEBPS/text/")
            for s in ET.fromstring(zf.read(name)).iter(f"{XHTML}span")
            if s.attrib.get("role") == "doc-pagebreak"
        ]
        assert [s.attrib["id"] for s in spans] == ["page-0001", "page-0002", "page-0003"]
def test_same_page_bookmarks_prefer_matching_heading_positions(tmp_path: Path):
    pages = [
        {
            "text": "",
            "blocks": [
                {"kind": "heading", "text": "第一章 开始", "level": 1},
                {"kind": "paragraph", "text": "内容一。"},
                {"kind": "heading", "text": "第一节 细节", "level": 2},
                {"kind": "paragraph", "text": "内容二。"},
            ],
        },
        {
            "text": "",
            "blocks": [
                {"kind": "heading", "text": "第二章 结束", "level": 1},
                {"kind": "paragraph", "text": "内容三。"},
            ],
        },
        {
            "text": "",
            "blocks": [
                {"kind": "heading", "text": "无关标题", "level": 2},
                {"kind": "paragraph", "text": "内容四。"},
            ],
        },
    ]
    toc = [
        [1, "第一章 开始", 1],
        [2, "第一节 细节", 1],
        [1, "第二章 结束", 2],
        [2, "未匹配甲", 3],
        [2, "未匹配乙", 3],
    ]
    target = _write(tmp_path, pages, toc)
    with zipfile.ZipFile(target) as zf:
        nav = _nav_outline(zf)
        assert nav == _ncx_outline(zf)
        assert nav == [
            (1, "第一章 开始", "text/page-0001.xhtml#heading-1-0"),
            (2, "第一节 细节", "text/page-0001.xhtml#heading-1-2"),
            (1, "第二章 结束", "text/page-0002.xhtml"),
            (2, "未匹配甲", "text/page-0002.xhtml#page-0003"),
            (2, "未匹配乙", "text/page-0002.xhtml#page-0003"),
        ]
        first = ET.fromstring(zf.read("OEBPS/text/page-0001.xhtml"))
        ids = {element.attrib["id"] for element in first.iter() if element.attrib.get("id")}
        assert {"heading-1-0", "heading-1-2"} <= ids
        for element in first.iter():
            if element.attrib.get("class") == "heading":
                assert re.fullmatch(r"heading-1-\d+", element.attrib["id"])
        # 同页多条书签不改变章节分包与物理页锚点
        assert sum(name.startswith("OEBPS/text/") for name in zf.namelist()) == 2
        spans = [
            s
            for name in zf.namelist()
            if name.startswith("OEBPS/text/")
            for s in ET.fromstring(zf.read(name)).iter(f"{XHTML}span")
            if s.attrib.get("role") == "doc-pagebreak"
        ]
        assert [s.attrib["id"] for s in spans] == ["page-0001", "page-0002", "page-0003"]
    with fitz.open(target) as doc:
        # NCX 回读的层级与标题不受片段锚点影响（页码按 XHTML 分包计，非物理页）
        assert [(level, title) for level, title, _ in doc.get_toc()] == [
            (level, title) for level, title, _ in toc
        ]


def test_inline_math_and_scripts_preserved_in_semantic_blocks(tmp_path: Path):
    math = _png(tmp_path / "math.png", b"math")
    math2 = _png(tmp_path / "math2.png", b"math2")
    blocks = [
        {
            "kind": "heading",
            "level": 2,
            "text": "函数 F\ue000 与 x\ue001",
            "scripts": {
                "\ue000": ("math", {"image": math, "em": 1.5, "text": "F(x)"}),
                "\ue001": ("sup", "2"),
            },
        },
        {
            "kind": "paragraph",
            "text": "段落 m\ue002",
            "scripts": {"\ue002": ("sub", "2")},
        },
        {
            "kind": "quote",
            "text": "引文 \ue003",
            "scripts": {"\ue003": ("sup", "3")},
        },
        {
            "kind": "footnote",
            "text": "脚注 H\ue004O",
            "scripts": {"\ue004": ("sub", "2")},
        },
        {
            "kind": "list",
            "text": "1. 公式 \ue005",
            "scripts": {"\ue005": ("math", {"image": math2, "em": 1.1, "text": "a+b"})},
        },
        {
            "kind": "caption",
            "text": "图 1 含 \ue006",
            "scripts": {"\ue006": ("sup", "2")},
        },
        {"kind": "figure", "image": math},
    ]
    target = _write(tmp_path, [{"blocks": blocks, "text": ""}], [])
    with zipfile.ZipFile(target) as zf:
        raw = zf.read("OEBPS/text/page-0001.xhtml").decode("utf-8")
        for marker in "\ue000\ue001\ue002\ue003\ue004\ue005\ue006":
            assert marker not in raw
        root = ET.fromstring(raw)
        heading = root.find(".//{*}h2")
        assert heading is not None
        assert heading.find("{*}sup").text == "2"
        image = heading.find("{*}img")
        assert image is not None and image.get("class") == "math-inline"
        assert "width:1.5em" in image.get("style")
        assert image.get("src") == "../images/math.png"
        assert image.get("alt") == "行内公式"
        paragraph = root.find(".//{*}p[@class='paragraph']")
        assert paragraph.find("{*}sub").text == "2"
        assert root.find(".//{*}blockquote").find("{*}sup").text == "3"
        assert root.find(".//{*}aside").find("{*}sub").text == "2"
        item = root.find(".//{*}li")
        assert item.find("{*}img").get("src") == "../images/math2.png"
        figure = root.find(".//{*}figure[@class='figure']")
        caption = figure.find("{*}figcaption")
        assert caption is not None and caption.find("{*}sup").text == "2"
        opf = ET.fromstring(zf.read("OEBPS/content.opf"))
        manifest = {item.attrib["href"] for item in opf.findall(".//{*}manifest/{*}item")}
        assert {"images/math.png", "images/math2.png"} <= manifest
        assert {"OEBPS/images/math.png", "OEBPS/images/math2.png"} <= set(zf.namelist())


def test_all_text_and_attributes_are_escaped(tmp_path: Path):
    image = _png(tmp_path / "x.png", b"x")
    blocks = [
        {"kind": "heading", "text": "<script>alert(\"x\")</script> & \"引号\"", "level": 1},
        {"kind": "figure", "image": image, "alt": 'a"b & <c>'},
        {"kind": "caption", "text": "图 1 </figcaption><script>alert(1)</script> & \"说明\""},
        {"kind": "list", "text": "1. <script>list</script> & \"项\""},
        {"kind": "footnote", "text": "脚注 <b>&</b>"},
        {"kind": "quote", "text": "引文 </blockquote><img src=x> <script>q</script>"},
        {
            "kind": "table",
            "rows": [[{"text": "<td>&\""}]],
            "caption": "表 1 <script>cap</script> & \"题\"",
        },
    ]
    target = _write(tmp_path, [{"blocks": blocks, "text": ""}], [])
    with zipfile.ZipFile(target) as zf:
        raw = zf.read("OEBPS/text/page-0001.xhtml").decode("utf-8")
        assert "<script" not in raw.lower()
        root = ET.fromstring(raw)
        assert root.find(".//{*}h1").text == "<script>alert(\"x\")</script> & \"引号\""
        assert root.find(".//{*}img").get("alt") == 'a"b & <c>'
        assert (
            root.find(".//{*}blockquote").text
            == "引文 </blockquote><img src=x> <script>q</script>"
        )
        assert root.find(".//{*}aside").text == "脚注 <b>&</b>"
        assert root.find(".//{*}li").text == '<script>list</script> & "项"'
        assert root.find(".//{*}td").text == '<td>&"'
        captions = ["".join(c.itertext()) for c in root.findall(".//{*}figcaption")]
        assert '图 1 </figcaption><script>alert(1)</script> & "说明"' in captions
        assert "表 1 <script>cap</script> & \"题\"" in captions
