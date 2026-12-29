"""EPUB 数学语义：可信 MathML 嵌入、LaTeX 注解、原图回退与 OPF properties。"""

from __future__ import annotations

import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import pytest

from ebkit.conversion.epub import write_epub

XHTML = "{http://www.w3.org/1999/xhtml}"
MATHML_NS = "http://www.w3.org/1998/Math/MathML"
MATHML = "{" + MATHML_NS + "}"
LATEX = r"\frac{a}{b}"


def _png(path: Path, label: bytes = b"x") -> Path:
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + label)
    return path


def _mathml(latex: str, display: str = "block", expr: str | None = None) -> str:
    if expr is None:
        expr = "<mrow><mi>a</mi><mo>/</mo><mi>b</mi></mrow>"
    return (
        f'<math xmlns="{MATHML_NS}" display="{display}"><semantics>{expr}'
        f'<annotation encoding="application/x-tex">{escape(latex)}</annotation>'
        "</semantics></math>"
    )


def _formula(latex: str = LATEX, display: str = "block", **overrides) -> dict:
    data = {
        "latex": latex,
        "mathml": _mathml(latex, display),
        "status": "verified",
        "mode": "both",
    }
    data.update(overrides)
    return data


def _write(tmp_path: Path, pages: list[dict], toc: list[list], name: str = "book.epub") -> Path:
    target = tmp_path / name
    write_epub(target, title="公式书", author="作者", pages=pages, toc=toc, language="zh-CN")
    return target


def _manifest_item(zf: zipfile.ZipFile, href: str) -> ET.Element:
    opf = ET.fromstring(zf.read("OEBPS/content.opf"))
    for item in opf.findall(".//{*}manifest/{*}item"):
        if item.get("href") == href:
            return item
    raise AssertionError(f"manifest 缺少 {href}")


def _image_bytes(zf: zipfile.ZipFile, href: str) -> bytes:
    return zf.read("OEBPS/" + href)


def test_display_formula_embeds_mathml_and_keeps_image_caption(tmp_path: Path):
    image = _png(tmp_path / "formula.png", b"formula")
    blocks = [
        {"kind": "heading", "text": "公式章", "level": 2},
        {
            "kind": "formula",
            "image": image,
            "ratio": 0.4,
            "alt": '公式 & "alt"',
            "formula": _formula(mode="text"),
        },
        {"kind": "caption", "text": "（1）公式说明"},
    ]
    target = _write(tmp_path, [{"blocks": blocks, "text": ""}], [])
    with zipfile.ZipFile(target) as zf:
        raw = zf.read("OEBPS/text/page-0001.xhtml").decode("utf-8")
        root = ET.fromstring(raw)
        figure = root.find(".//{*}figure[@class='formula']")
        assert figure is not None
        assert [child.tag for child in figure] == [
            f"{MATHML}math",
            f"{XHTML}img",
            f"{XHTML}figcaption",
        ]
        math = figure.find(f"{MATHML}math")
        assert math is not None
        assert math.get("display") == "block"
        assert math.get("alttext") == '公式 & "alt"'
        assert math.find(f"{MATHML}semantics") is not None
        annotation = math.find(f".//{MATHML}annotation")
        assert annotation is not None
        assert annotation.get("encoding") == "application/x-tex"
        assert annotation.text == LATEX
        assert math.find(f"{MATHML}semantics/{MATHML}mrow/{MATHML}mi") is not None

        img = figure.find(f"{XHTML}img")
        assert img is not None
        assert img.get("alt") == '公式 & "alt"'
        assert img.get("src") == "../images/asset-1-1.png"
        assert "width:50%" in img.get("style")
        assert "".join(figure.find(f"{XHTML}figcaption").itertext()) == "（1）公式说明"

        assert _manifest_item(zf, "text/page-0001.xhtml").get("properties") == "mathml"
        image_item = _manifest_item(zf, "images/asset-1-1.png")
        assert image_item.get("media-type") == "image/png"
        assert _image_bytes(zf, image_item.get("href")) == image.read_bytes()
        assert "<script" not in raw.lower()
        assert "javascript:" not in raw.lower()


def test_inline_math_embeds_inline_mathml_before_direct_image(tmp_path: Path):
    image = _png(tmp_path / "inline.png", b"inline")
    formula = _formula(
        "x^2",
        display="inline",
        status="confirmed",
        mode="mathml",
    )
    formula["mathml"] = _mathml(
        "x^2",
        display="inline",
        expr="<msup><mi>x</mi><mn>2</mn></msup>",
    )
    pages = [
        {
            "blocks": [
                {
                    "kind": "paragraph",
                    "text": "设 m\ue000 为质量。",
                    "scripts": {
                        "\ue000": (
                            "math",
                            {"image": image, "em": 1.5, "text": "m", "formula": formula},
                        )
                    },
                }
            ],
            "text": "",
        },
        {"blocks": [{"kind": "paragraph", "text": "普通段落。"}], "text": ""},
    ]
    target = _write(tmp_path, pages, [[1, "第一章", 1], [1, "第二章", 2]])
    with zipfile.ZipFile(target) as zf:
        root = ET.fromstring(zf.read("OEBPS/text/page-0001.xhtml"))
        para = root.find(".//{*}p[@class='paragraph']")
        assert para is not None
        assert para.text == "设 m"
        assert [child.tag for child in para] == [f"{MATHML}math", f"{XHTML}img"]
        math, img = para
        assert math.get("display") == "inline"
        assert math.get("alttext") == "行内公式"
        annotation = math.find(f".//{MATHML}annotation")
        assert annotation is not None and annotation.text == "x^2"
        assert math.find(f"{MATHML}semantics/{MATHML}msup/{MATHML}mi") is not None
        assert img.get("class") == "math-inline"
        assert img.get("src") == "../images/inline.png"
        assert img.get("style") == "width:1.5em"
        assert img.get("alt") == "行内公式"
        assert img.tail == " 为质量。"
        assert "\ue000" not in "".join(para.itertext())

        assert _manifest_item(zf, "text/page-0001.xhtml").get("properties") == "mathml"
        assert _manifest_item(zf, "text/page-0002.xhtml").get("properties") is None
        image_item = _manifest_item(zf, "images/inline.png")
        assert _image_bytes(zf, image_item.get("href")) == image.read_bytes()


def _invalid_formulas():
    base = _formula()
    cases = {
        "status-pending": {**base, "status": "pending"},
        "status-missing": {k: v for k, v in base.items() if k != "status"},
        "mode-image": {**base, "mode": "image"},
        "mode-missing": {k: v for k, v in base.items() if k != "mode"},
        "latex-empty": {**base, "latex": ""},
        "latex-missing": {k: v for k, v in base.items() if k != "latex"},
        "latex-not-string": {**base, "latex": 12},
        "mathml-missing": {k: v for k, v in base.items() if k != "mathml"},
        "mathml-malformed": {**base, "mathml": "<math>"},
        "mathml-wrong-display": {**base, "mathml": _mathml(LATEX, display="inline")},
        "mathml-wrong-namespace": {
            **base,
            "mathml": (
                '<math display="block"><semantics><mi>a</mi>'
                '<annotation encoding="application/x-tex">x</annotation></semantics></math>'
            ),
        },
        "mathml-no-semantics": {
            **base,
            "mathml": f'<math xmlns="{MATHML_NS}" display="block"><mi>a</mi></math>',
        },
        "mathml-no-expression": {
            **base,
            "mathml": (
                f'<math xmlns="{MATHML_NS}" display="block"><semantics>'
                '<annotation encoding="application/x-tex">x</annotation>'
                "</semantics></math>"
            ),
        },
        "mathml-no-annotation": {
            **base,
            "mathml": (
                f'<math xmlns="{MATHML_NS}" display="block">'
                "<semantics><mi>a</mi></semantics></math>"
            ),
        },
        "mathml-wrong-encoding": {
            **base,
            "mathml": (
                f'<math xmlns="{MATHML_NS}" display="block"><semantics><mi>a</mi>'
                '<annotation encoding="text/plain">x</annotation></semantics></math>'
            ),
        },
        "mathml-mismatched-latex": {**base, "mathml": _mathml("other")},
        "mathml-script-child": {
            **base,
            "mathml": (
                f'<math xmlns="{MATHML_NS}" display="block"><semantics><mrow><mi>a</mi>'
                '<script xmlns="http://www.w3.org/1999/xhtml">alert(1)</script></mrow>'
                '<annotation encoding="application/x-tex">x</annotation></semantics></math>'
            ),
        },
        "mathml-event-handler": {
            **base,
            "mathml": (
                f'<math xmlns="{MATHML_NS}" display="block"><semantics>'
                '<mi onclick="alert(1)">a</mi>'
                '<annotation encoding="application/x-tex">x</annotation></semantics></math>'
            ),
        },
        "mathml-external-href": {
            **base,
            "mathml": (
                f'<math xmlns="{MATHML_NS}" display="block"><semantics>'
                '<mi href="https://example.com">a</mi>'
                '<annotation encoding="application/x-tex">x</annotation></semantics></math>'
            ),
        },
        "mathml-root-extra-attr": {
            **base,
            "mathml": _mathml("x").replace(
                'display="block"', 'display="block" onclick="alert(1)"'
            ),
        },
        "mathml-doctype-entity": {
            **base,
            "mathml": (
                '<!DOCTYPE math [<!ENTITY boom "boom">]>'
                f'<math xmlns="{MATHML_NS}" display="block"><semantics><mi>&boom;</mi>'
                '<annotation encoding="application/x-tex">x</annotation></semantics></math>'
            ),
        },
        "formula-not-dict": "verified",
    }
    return cases.items()


@pytest.mark.parametrize(
    "label,formula",
    [pytest.param(label, formula, id=label) for label, formula in _invalid_formulas()],
)
def test_untrusted_or_incomplete_formula_falls_back_to_image(
    tmp_path: Path, label: str, formula
):
    image = _png(tmp_path / f"{label}.png", label.encode())
    block = {
        "kind": "formula",
        "image": image,
        "ratio": 0.4,
        "formula": formula,
    }
    target = _write(tmp_path, [{"blocks": [block], "text": ""}], [])
    with zipfile.ZipFile(target) as zf:
        raw = zf.read("OEBPS/text/page-0001.xhtml").decode("utf-8")
        root = ET.fromstring(raw)
        figure = root.find(".//{*}figure[@class='formula']")
        assert figure is not None
        assert figure.find(f"{MATHML}math") is None
        img = figure.find(f"{XHTML}img")
        assert img is not None
        assert img.get("src") == "../images/asset-1-0.png"
        assert "width:50%" in img.get("style")
        assert img.get("alt") == "公式"
        assert "<script" not in raw.lower()
        assert "alert(1)" not in raw
        assert "example.com" not in raw
        assert "&boom;" not in raw and "boom" not in raw
        assert _manifest_item(zf, "text/page-0001.xhtml").get("properties") is None
        assert _image_bytes(zf, "images/asset-1-0.png") == image.read_bytes()


def test_valid_formula_still_escapes_untrusted_latex_annotation(tmp_path: Path):
    image = _png(tmp_path / "escape.png", b"escape")
    latex = "</annotation><script>alert(1)</script>&x"
    block = {
        "kind": "formula",
        "image": image,
        "formula": _formula(latex),
    }
    target = _write(tmp_path, [{"blocks": [block], "text": ""}], [])
    with zipfile.ZipFile(target) as zf:
        raw = zf.read("OEBPS/text/page-0001.xhtml").decode("utf-8")
        assert "<script" not in raw.lower()
        assert "&lt;script&gt;" in raw
        root = ET.fromstring(raw)
        annotation = root.find(f".//{MATHML}annotation")
        assert annotation is not None
        assert annotation.get("encoding") == "application/x-tex"
        assert annotation.text == latex
        assert root.find(".//{*}figure[@class='formula']/{*}img") is not None
        assert _manifest_item(zf, "text/page-0001.xhtml").get("properties") == "mathml"


def test_mathml_properties_only_on_documents_containing_math(tmp_path: Path):
    block_image = _png(tmp_path / "block.png", b"block")
    inline_image = _png(tmp_path / "inline.png", b"inline")
    valid_inline = _formula("y", display="inline")
    valid_block = _formula("z")
    pages = [
        {"blocks": [{"kind": "paragraph", "text": "无公式。"}], "text": ""},
        {
            "blocks": [
                {
                    "kind": "paragraph",
                    "text": "行内 \ue000。",
                    "scripts": {
                        "\ue000": (
                            "math",
                            {"image": inline_image, "formula": valid_inline},
                        )
                    },
                }
            ],
            "text": "",
        },
        {
            "blocks": [
                {
                    "kind": "formula",
                    "image": block_image,
                    "formula": _formula("bad", mode="image"),
                }
            ],
            "text": "",
        },
        {
            "blocks": [
                {
                    "kind": "formula",
                    "image": block_image,
                    "formula": valid_block,
                }
            ],
            "text": "",
        },
    ]
    toc = [[1, "第一章", 1], [1, "第二章", 2], [1, "第三章", 3], [1, "第四章", 4]]
    target = _write(tmp_path, pages, toc)
    with zipfile.ZipFile(target) as zf:
        assert _manifest_item(zf, "text/page-0001.xhtml").get("properties") is None
        assert _manifest_item(zf, "text/page-0002.xhtml").get("properties") == "mathml"
        assert _manifest_item(zf, "text/page-0003.xhtml").get("properties") is None
        assert _manifest_item(zf, "text/page-0004.xhtml").get("properties") == "mathml"
        assert "<math" not in zf.read("OEBPS/text/page-0001.xhtml").decode("utf-8")
        assert "<math" not in zf.read("OEBPS/text/page-0003.xhtml").decode("utf-8")
        assert "<math" in zf.read("OEBPS/text/page-0002.xhtml").decode("utf-8")
        assert "<math" in zf.read("OEBPS/text/page-0004.xhtml").decode("utf-8")


def test_css_defaults_to_image_and_switches_to_mathml_without_double_display(
    tmp_path: Path,
):
    image = _png(tmp_path / "css.png", b"css")
    pages = [
        {
            "blocks": [
                {"kind": "formula", "image": image, "formula": _formula()},
            ],
            "text": "",
        }
    ]
    target = _write(tmp_path, pages, [])
    with zipfile.ZipFile(target) as zf:
        css = zf.read("OEBPS/styles/style.css").decode("utf-8")
        assert ".flow math { display: none; }" in css
        assert "@supports (math-style: normal)" in css
        assert "display: inline math" in css
        assert "display: block math" in css
        assert ".flow math + img { display: none; }" in css
        assert "@import" not in css and "url(" not in css
        raw = zf.read("OEBPS/text/page-0001.xhtml").decode("utf-8")
        root = ET.fromstring(raw)
        figure = root.find(".//{*}figure[@class='formula']")
        assert [child.tag for child in figure][:2] == [f"{MATHML}math", f"{XHTML}img"]
        assert "<script" not in raw.lower()
        assert "javascript:" not in raw.lower()
        for name in zf.namelist():
            if name.endswith(".xhtml"):
                assert "<script" not in zf.read(name).decode("utf-8").lower()


def test_formula_context_preserves_anchors_lists_footnotes_and_captions(tmp_path: Path):
    inline_image = _png(tmp_path / "inline.png", b"inline")
    formula_image = _png(tmp_path / "formula.png", b"formula")
    inline = _formula("x", display="inline")

    def math_script(marker: str):
        return {
            marker: ("math", {"image": inline_image, "text": "x", "formula": inline})
        }

    blocks = [
        {"kind": "heading", "text": "第一章 公式", "level": 1},
        {
            "kind": "paragraph",
            "text": "段落 \ue000。",
            "scripts": math_script("\ue000"),
        },
        {
            "kind": "list",
            "text": "1. 第一项 \ue001",
            "scripts": math_script("\ue001"),
        },
        {"kind": "list", "text": "2. 第二项"},
        {
            "kind": "footnote",
            "text": "脚注 \ue002。",
            "scripts": math_script("\ue002"),
        },
        {
            "kind": "formula",
            "image": formula_image,
            "formula": _formula(),
        },
        {
            "kind": "caption",
            "text": "（1）公式 \ue003",
            "scripts": math_script("\ue003"),
        },
    ]
    target = _write(tmp_path, [{"blocks": blocks, "text": ""}], [[1, "第一章 公式", 1]])
    with zipfile.ZipFile(target) as zf:
        raw = zf.read("OEBPS/text/page-0001.xhtml").decode("utf-8")
        root = ET.fromstring(raw)
        assert root.find(f".//{XHTML}span[@id='page-0001']") is not None
        assert root.find(f".//{XHTML}h1[@id='heading-1-0']") is not None
        for marker in "\ue000\ue001\ue002\ue003":
            assert marker not in raw

        paragraph = root.find(".//{*}p[@class='paragraph']")
        assert paragraph is not None
        assert paragraph.find(f"{MATHML}math") is not None
        assert paragraph.find(f"{XHTML}img") is not None

        ordered = root.find(".//{*}ol")
        assert ordered is not None
        items = ordered.findall(f"{XHTML}li")
        assert len(items) == 2
        assert items[0].find(f"{MATHML}math") is not None
        assert items[0].find(f"{XHTML}img") is not None
        assert items[1].text == "第二项"

        footnote = root.find(".//{*}aside[@class='footnote']")
        assert footnote is not None
        assert footnote.get("{http://www.idpf.org/2007/ops}type") == "footnote"
        assert footnote.find(f"{MATHML}math") is not None

        figure = root.find(".//{*}figure[@class='formula']")
        assert figure is not None
        assert figure.find(f"{MATHML}math") is not None
        assert figure.find(f"{XHTML}img") is not None
        caption = figure.find(f"{XHTML}figcaption")
        assert caption is not None
        assert caption.find(f"{MATHML}math") is not None
        assert caption.find(f".//{XHTML}img") is not None
        assert "（1）公式" in "".join(caption.itertext())

        assert _manifest_item(zf, "text/page-0001.xhtml").get("properties") == "mathml"
        # 行内公式图与独立公式图都保留为资源。
        image_hrefs = {
            item.get("href")
            for item in ET.fromstring(zf.read("OEBPS/content.opf")).findall(
                ".//{*}manifest/{*}item"
            )
            if (item.get("href") or "").startswith("images/")
        }
        assert "images/inline.png" in image_hrefs
        assert "images/asset-1-5.png" in image_hrefs
