"""公式渲染与渲染回验的回归测试。"""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
from functools import lru_cache

import pytest
pytest.importorskip('ziamath')
pytest.importorskip('cv2')
pytest.importorskip('PIL')
from PIL import Image, ImageFilter, ImageOps

from ebkit.conversion.math_render import (
    MathRenderError,
    compare_render,
    render_latex,
)

NS = "http://www.w3.org/1998/Math/MathML"
ANNOTATION = f"{{{NS}}}semantics/{{{NS}}}annotation"
_FORBIDDEN_TAGS = {
    "script",
    "iframe",
    "img",
    "image",
    "a",
    "object",
    "embed",
    "link",
    "style",
    "foreignObject",
    "maction",
    "mglyph",
    "annotation-xml",
}


@lru_cache(maxsize=None)
def _rendered(latex: str) -> tuple[str, bytes]:
    return render_latex(latex)


def _png(latex: str) -> bytes:
    return _rendered(latex)[1]


def _image_bytes(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _tag(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


@pytest.mark.parametrize(
    ("latex", "expected"),
    [
        (r"\frac{a}{b}", {"mfrac"}),
        (r"\sqrt{x}", {"msqrt"}),
        (r"\sqrt[3]{x}", {"mroot"}),
        (r"x_i^2", {"msubsup"}),
        (r"\int_0^1 x\,dx", {"msubsup", "mspace"}),
        (r"\sum_{i=1}^n i", {"munderover"}),
        (r"\begin{pmatrix}1&2\\3&4\end{pmatrix}", {"mtable", "mtr", "mtd"}),
        (r"\begin{cases}x & x\ge 0\\-x & x<0\end{cases}", {"mtable"}),
        (r"\left(\frac{a}{b}\right)", {"mfrac", "mo"}),
        (r"\alpha+\beta", {"mo"}),
        (r"x < y", {"mo"}),
    ],
)
def test_mathml_contract_and_core_constructs(latex: str, expected: set[str]) -> None:
    mathml, _ = _rendered(latex)
    root = ET.fromstring(mathml)
    assert root.tag == f"{{{NS}}}math"
    assert root.get("display") == "block"
    assert root.tag == f"{{{NS}}}math"
    semantics = root.find(f"{{{NS}}}semantics")
    assert semantics is not None
    children = list(semantics)
    assert children and _tag(children[-1]) == "annotation"
    assert len(children) >= 2 and _tag(children[0]) != "annotation"
    annotation = root.find(ANNOTATION)
    assert annotation is not None
    assert annotation.get("encoding") == "application/x-tex"
    assert annotation.text == latex

    tags = {_tag(element) for element in root.iter()}
    assert expected <= tags
    assert not tags & _FORBIDDEN_TAGS
    for element in root.iter():
        for name in element.attrib:
            lowered = name.rsplit("}", 1)[-1].lower()
            assert not lowered.startswith("on")
            assert lowered not in {"href", "src", "style", "class", "mathcolor", "background"}
    assert "<script" not in mathml.lower()


def test_inline_flag_sets_display_attribute() -> None:
    inline_mathml, _ = render_latex(r"\frac{a}{b}", inline=True)
    block_mathml, _ = render_latex(r"\frac{a}{b}", inline=False)
    assert ET.fromstring(inline_mathml).get("display") == "inline"
    assert ET.fromstring(block_mathml).get("display") == "block"
    assert ET.fromstring(inline_mathml).find(ANNOTATION).text == r"\frac{a}{b}"


def test_annotation_escapes_original_latex() -> None:
    latex = r"x < y"
    mathml, _ = render_latex(latex)
    assert "&lt;" in mathml
    assert ET.fromstring(mathml).find(ANNOTATION).text == latex


@pytest.mark.parametrize(
    "latex",
    [
        r"\textrm { m } + x\:y\,z\!w\ q",
        r"a b c",
        r"E = mc^2",
        r"\left\{ x \right.",
        r"\mathrm { d }x",
    ],
)
def test_model_spacing_and_text_formats_are_supported(latex: str) -> None:
    mathml, png = _rendered(latex)
    assert ET.fromstring(mathml).tag == f"{{{NS}}}math"
    assert png.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.parametrize(
    "latex",
    [
        "",
        "   ",
        "{}",
        r"\frac{a}",
        "x^{",
        "{",
        "x_",
        r"\unknowncommand{x}",
        r"\begin{document}x\end{document}",
        r"\begin{gathered}a\\b\end{gathered}",
        r"\href{https://evil.example/SECRET}{x}",
        r"\url{https://evil.example}",
        r"\input{/etc/passwd}",
        r"\includegraphics{x.png}",
        r"\def\foo{bar}\foo",
        r"\newcommand{\foo}{bar}\foo",
        r"\color{red}{x}",
        r"\textcolor{red}{x}",
        r"\style{color:red}{x}",
        r"\class{foo}{x}",
        r"\verb|abc|",
        r"\unicode{1234}",
        r"\rule{1000cm}{1cm}",
        r"\hspace{100cm}",
        r"<script>alert(1)</script>",
        r"\text{<img src=x onerror=alert(1)>}",
        r"\text{中文}",
        "x\x00y",
        "x\u200by",
        "x\x07y",
        r"x & y",
        r"\begin{matrix}a&b\end{array}",
        r"\frac{1}{2}}",
        r"\sqrt",
        r"\phantom{x}",
        r"\frac{}{}",
        "x" * 2001,
        "{" * 40 + "x" + "}" * 40,
    ],
)
def test_dangerous_unsupported_and_malformed_inputs_are_rejected(latex: str) -> None:
    with pytest.raises(MathRenderError) as exc_info:
        render_latex(latex)
    assert isinstance(exc_info.value, ValueError)
    message = str(exc_info.value)
    assert re.search(r"[\u4e00-\u9fff]", message)
    assert "SECRET" not in message
    assert "evil.example" not in message


def test_png_is_white_background_with_black_ink() -> None:
    _, png = _rendered(r"\frac{a}{b}")
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png) < 1_000_000
    with Image.open(io.BytesIO(png)) as image:
        assert image.mode == "RGB"
        assert image.width >= 20 and image.height >= 20
        assert image.getpixel((0, 0)) == (255, 255, 255)
        assert image.getpixel((image.width - 1, image.height - 1)) == (255, 255, 255)
        for channel in image.split():
            low, high = channel.getextrema()
            assert low < 80
            assert high == 255
        red, green, blue = image.split()
        assert red.tobytes() == green.tobytes() == blue.tobytes()


def test_compare_identical_render_passes_with_full_score() -> None:
    png = _png(r"\frac{a}{b}")
    result = compare_render(png, png)
    assert isinstance(result["score"], float)
    assert 0.0 <= result["score"] <= 1.0
    assert result["score"] == 1.0
    assert result["passed"] is True
    assert isinstance(result["metrics"], dict)
    assert result["metrics"]["local_anomaly"] is False


def test_compare_trims_margins_and_normalizes_size() -> None:
    source = Image.open(io.BytesIO(_png(r"\frac{a}{b}"))).convert("RGB")
    variants = [
        ImageOps.expand(source, border=40, fill=(255, 255, 255)),
        source.resize((max(8, source.width * 3 // 4), max(8, source.height * 3 // 4))),
        source.resize((source.width * 3 // 2, source.height * 3 // 2)),
        source.filter(ImageFilter.GaussianBlur(1.0)),
    ]
    for variant in variants:
        result = compare_render(_png(r"\frac{a}{b}"), _image_bytes(variant))
        assert result["passed"] is True, result["metrics"]
        assert result["score"] >= 0.9


def test_compare_rejects_blank_images() -> None:
    blank = _image_bytes(Image.new("RGB", (240, 120), (255, 255, 255)))
    formula = _png(r"\frac{a}{b}")

    source_blank = compare_render(blank, formula)
    assert source_blank["score"] == 0.0
    assert source_blank["passed"] is False
    assert source_blank["metrics"]["blank_source"] is True

    rendered_blank = compare_render(formula, blank)
    assert rendered_blank["score"] == 0.0
    assert rendered_blank["passed"] is False
    assert rendered_blank["metrics"]["blank_rendered"] is True

    both_blank = compare_render(blank, blank)
    assert both_blank["score"] == 0.0
    assert both_blank["passed"] is False
    assert both_blank["metrics"]["blank_source"] is True
    assert both_blank["metrics"]["blank_rendered"] is True


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (r"\frac{a}{b}", r"\sqrt{x}"),
        (r"x", r"y"),
        (r"a+b", r"c+d"),
        (r"\alpha+\beta", r"\alpha+\gamma"),
    ],
)
def test_compare_rejects_obviously_different_formulas(left: str, right: str) -> None:
    result = compare_render(_png(left), _png(right))
    assert result["passed"] is False


@pytest.mark.parametrize(
    ("correct", "wrong"),
    [
        (r"E=mc^2", r"E=mc^3"),
        (r"a+b", r"a-b"),
        (r"\frac{a+b}{c}", r"\frac{a-b}{c}"),
        (
            r"x=\frac{-b\pm\sqrt{b^2-4ac}}{2a}",
            r"x=\frac{-b\pm\sqrt{b^2+4ac}}{2a}",
        ),
        (
            r"\int_0^1 x^2\,dx=\frac{1}{3}",
            r"\int_0^1 x^3\,dx=\frac{1}{3}",
        ),
        (
            r"\sum_{i=1}^n i=\frac{n(n+1)}{2}",
            r"\sum_{i=1}^n i=\frac{n(n-1)}{2}",
        ),
    ],
)
def test_compare_local_anomaly_rejects_wrong_sign_or_exponent(
    correct: str, wrong: str
) -> None:
    result = compare_render(_png(correct), _png(wrong))
    assert result["passed"] is False
    assert isinstance(result["score"], float)
    assert 0.0 <= result["score"] <= 1.0
    metrics = result["metrics"]
    assert metrics["local_ok"] is False
    assert metrics["local_anomaly"] is True


def test_compare_invalid_image_bytes_raise_math_render_error() -> None:
    formula = _png(r"\frac{a}{b}")
    for source, rendered in [
        (b"", formula),
        (formula, b"not an image SECRET"),
        ("text", formula),
        (formula, None),
    ]:
        with pytest.raises(MathRenderError) as exc_info:
            compare_render(source, rendered)  # type: ignore[arg-type]
        message = str(exc_info.value)
        assert isinstance(exc_info.value, ValueError)
        assert re.search(r"[\u4e00-\u9fff]", message)
        assert "SECRET" not in message
