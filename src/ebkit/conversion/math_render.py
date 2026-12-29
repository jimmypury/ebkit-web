"""LaTeX 公式的本地受控渲染与渲染结果回验。

只接受受控的 LaTeX 数学子集，不执行外部 TeX、系统命令，也不访问网络。
``render_latex`` 返回可直接嵌入 XHTML 的 Presentation MathML 与白底黑字
PNG；``compare_render`` 对原图和渲染图去白边、归一化后比较实际笔画与
结构，宁可误拒也不误放。
"""

from __future__ import annotations

import copy
import io
import math
import re
import threading
import unicodedata
import xml.etree.ElementTree as ET
from functools import lru_cache
from typing import Any

__all__ = ["MathRenderError", "render_latex", "compare_render"]


class MathRenderError(ValueError):
    """公式渲染或回验失败。消息固定为中文，不回显调用方输入。"""


_MATHML_NS = "http://www.w3.org/1998/Math/MathML"

_MAX_LATEX_CHARS = 2000
_MAX_BRACE_DEPTH = 32
_MAX_ENV_DEPTH = 8
_MAX_TABLE_CELLS = 400
_MAX_XML_NODES = 8000
_MAX_XML_DEPTH = 64
_MAX_MATHML_CHARS = 200_000
_MAX_ATTR_CHARS = 64
_MAX_TEXT_CHARS = 2000

_RENDER_SIZE = 32.0
_RENDER_SCALE = 3.0
_RENDER_MARGIN = 2.0
_MAX_PNG_SIDE = 4096
_MAX_PNG_PIXELS = 12_000_000

_MAX_IMAGE_BYTES = 12_000_000
_MAX_IMAGE_PIXELS = 30_000_000
_MAX_IMAGE_SIDE = 12_000
_NORM_CANVAS = 160
_NORM_CONTENT = 144
_SHIFT = 3
_INK_THRESHOLD = 0.35
_DILATE_KERNEL = 5
_RENDER_LOCK = threading.Lock()

_SCORE_PASS = 0.82
_DICE_PASS = 0.62
_NCC_PASS = 0.55
_CHAMFER_PASS = 0.55
_PROJECTION_PASS = 0.72
_ASPECT_PASS = 0.72
_PATCH_PASS = 0.25
_INK_RATIO_PASS = 0.35

# 局部像素异常保护：仅在本就“整体非常接近”的两图上启用，避免误伤不同字体
# 的正常公式。局部残差过大时只标记异常并判为不通过，保留实际相似度分数。
_LOCAL_RAW_MIN = 0.88
_LOCAL_RAW_STRICT = 0.92
_LOCAL_BLOB_MAX = 0.004
_LOCAL_FAR_STRICT = 0.0015
_LOCAL_FAR_LOOSE = 0.021

_ALLOWED_ASCII = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    " +-*/=<>()[]{}^_&|.,;:!?'~@\\"
)
_ALLOWED_CONTROL_SYMBOLS = frozenset("\\{}_&%$# ,;:!>|[]")
_WHITESPACE = " \t\r\n"

# 输出 MathML 中允许出现的 Presentation MathML 标签。ziamath 不能正确绘制的
# 标签（script、iframe、annotation-xml、maction、mglyph 等）一律拒绝。
_BODY_TAGS = frozenset(
    {
        "mrow",
        "mi",
        "mn",
        "mo",
        "mtext",
        "ms",
        "mfrac",
        "msqrt",
        "mroot",
        "msub",
        "msup",
        "msubsup",
        "mmultiscripts",
        "mprescripts",
        "none",
        "munder",
        "mover",
        "munderover",
        "mtable",
        "mtr",
        "mtd",
        "mstyle",
        "mspace",
        "mphantom",
        "mpadded",
        "menclose",
        "mfenced",
        "merror",
    }
)
_LEAF_TAGS = frozenset({"mi", "mn", "mo", "mtext", "ms", "mspace", "none", "mprescripts"})
_ARITY = {
    "mfrac": 2,
    "mroot": 2,
    "msub": 2,
    "msup": 2,
    "msubsup": 3,
    "munder": 2,
    "mover": 2,
    "munderover": 3,
}
_ALLOWED_ATTRS = frozenset(
    {
        "display",
        "mathvariant",
        "mathsize",
        "stretchy",
        "fence",
        "separator",
        "form",
        "lspace",
        "rspace",
        "accent",
        "accentunder",
        "movablelimits",
        "largeop",
        "symmetric",
        "minsize",
        "maxsize",
        "columnalign",
        "rowalign",
        "columnspacing",
        "rowspacing",
        "columnlines",
        "rowlines",
        "frame",
        "framespacing",
        "equalrows",
        "equalcolumns",
        "rowspan",
        "columnspan",
        "align",
        "side",
        "linethickness",
        "numalign",
        "denomalign",
        "bevelled",
        "notation",
        "open",
        "close",
        "separators",
        "scriptlevel",
        "displaystyle",
        "width",
        "height",
        "depth",
        "voffset",
        "linebreak",
        "indentalign",
        "indentshift",
        "indenttarget",
        "maxwidth",
        "minlabelspacing",
        "columnwidth",
        "scriptminsize",
        "scriptsizemultiplier",
        "voffset",
    }
)
_ATTR_VALUE_RE = re.compile(r"""^[^\x00-\x1f"'<>&\\;]{1,64}$""")
_ATTR_VALUE_BAD_RE = re.compile(r"(?i)(?:url\s*\(|javascript\s*:|data\s*:|expression\s*\()")
_MARKUP_RE = re.compile(
    r"""</?[A-Za-z][A-Za-z0-9:-]*(?:\s[^<>]*)?>|<!--|<![A-Za-z]|<\?|<!\[CDATA\["""
)
_URL_RE = re.compile(r"(?i)\b(?:https?|ftp|file|data|javascript|mailto|tel)\s*:")

# 明确拒绝的高风险命令：外链/样式/着色、宏定义与展开、文件与系统命令、
# 任意尺寸/定位、隐藏与原始文本注入。它们不出现在允许命令集中。
_DENIED_COMMANDS = frozenset(
    {
        r"\href",
        r"\url",
        r"\class",
        r"\style",
        r"\cssId",
        r"\htmlClass",
        r"\htmlStyle",
        r"\htmlData",
        r"\htmlId",
        r"\bbox",
        r"\require",
        r"\includegraphics",
        r"\special",
        r"\color",
        r"\textcolor",
        r"\colorbox",
        r"\fcolorbox",
        r"\pagecolor",
        r"\definecolor",
        r"\def",
        r"\gdef",
        r"\edef",
        r"\xdef",
        r"\let",
        r"\futurelet",
        r"\newcommand",
        r"\renewcommand",
        r"\providecommand",
        r"\newenvironment",
        r"\renewenvironment",
        r"\DeclareMathOperator",
        r"\DeclareRobustCommand",
        r"\csname",
        r"\expandafter",
        r"\noexpand",
        r"\unexpanded",
        r"\scantokens",
        r"\catcode",
        r"\makeatletter",
        r"\makeatother",
        r"\afterassignment",
        r"\aftergroup",
        r"\input",
        r"\include",
        r"\openin",
        r"\openout",
        r"\read",
        r"\write",
        r"\immediate",
        r"\closein",
        r"\closeout",
        r"\directlua",
        r"\shellescape",
        r"\write18",
        r"\usepackage",
        r"\RequirePackage",
        r"\documentclass",
        r"\LoadClass",
        r"\AtBeginDocument",
        r"\AtEndDocument",
        r"\rule",
        r"\hspace",
        r"\hskip",
        r"\kern",
        r"\mkern",
        r"\mskip",
        r"\mspace",
        r"\vspace",
        r"\vskip",
        r"\raise",
        r"\lower",
        r"\moveleft",
        r"\moveright",
        r"\vcenter",
        r"\smash",
        r"\label",
        r"\tag",
        r"\ref",
        r"\eqref",
        r"\cite",
        r"\verb",
        r"\unicode",
    }
)


@lru_cache(maxsize=1)
def _supported_commands() -> frozenset[str]:
    """从已安装的 latex2mathml 命令表得到可安全支持的命令集合。"""
    from latex2mathml import commands as l2m_commands
    from latex2mathml.symbols_parser import SYMBOLS

    names: set[str] = set()

    def collect(value: Any) -> None:
        if isinstance(value, str):
            if value.startswith("\\"):
                names.add(value)
        elif isinstance(value, dict):
            for key in value:
                collect(key)
        elif isinstance(value, (tuple, list, set, frozenset)):
            for item in value:
                collect(item)

    for attr in dir(l2m_commands):
        if attr.startswith("_"):
            continue
        collect(getattr(l2m_commands, attr))
    collect(tuple(SYMBOLS))
    return frozenset(names - _DENIED_COMMANDS)


@lru_cache(maxsize=1)
def _allowed_environments() -> frozenset[str]:
    from latex2mathml import commands as l2m_commands

    envs = {name.lstrip("\\") for name in l2m_commands.MATRICES}
    # ziamath 的预处理会把 aligned 改写为 align*。
    envs.add("aligned")
    return frozenset(envs)


def _validate_latex(latex: str) -> None:
    if not isinstance(latex, str):
        raise MathRenderError("公式输入必须是文本")
    if len(latex) > _MAX_LATEX_CHARS:
        raise MathRenderError("公式过长")
    if not latex.strip():
        raise MathRenderError("公式不能为空")

    index = 0
    while index < len(latex):
        ch = latex[index]
        if ch == "\\":
            # 控制符号（如 \%、\#、\$、\,、\!）由后续结构校验逐项检查，
            # 这里不能按普通字符拒绝其转义目标。
            if index + 1 < len(latex) and not (
                latex[index + 1].isascii() and latex[index + 1].isalpha()
            ):
                index += 2
                continue
            index += 1
            continue
        if ch in _WHITESPACE:
            index += 1
            continue
        category = unicodedata.category(ch)
        if category in {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}:
            raise MathRenderError("公式包含控制字符或不可见字符")
        if ord(ch) < 128:
            if ch not in _ALLOWED_ASCII:
                raise MathRenderError("公式包含不允许的字符")
            index += 1
            continue
        if category.startswith("L") or category == "Sm":
            index += 1
            continue
        raise MathRenderError("公式包含不允许的字符")

    if _MARKUP_RE.search(latex):
        raise MathRenderError("公式包含不安全的标记")
    if _URL_RE.search(latex):
        raise MathRenderError("公式包含外部引用")
    _validate_structure(latex)


def _validate_structure(latex: str) -> None:
    supported = _supported_commands()
    allowed_envs = _allowed_environments()
    brace_depth = 0
    env_stack: list[str] = []
    index = 0
    length = len(latex)
    cells = 0
    while index < length:
        char = latex[index]
        if char == "\\":
            if index + 1 >= length:
                raise MathRenderError("公式语法错误")
            nxt = latex[index + 1]
            if nxt.isascii() and nxt.isalpha():
                end = index + 1
                while end < length and latex[end].isascii() and latex[end].isalpha():
                    end += 1
                name = "\\" + latex[index + 1 : end]
                if name in {"\\begin", "\\end"}:
                    cursor = end
                    while cursor < length and latex[cursor] in _WHITESPACE:
                        cursor += 1
                    if cursor >= length or latex[cursor] != "{":
                        raise MathRenderError("公式语法错误")
                    close = latex.find("}", cursor + 1)
                    if close < 0:
                        raise MathRenderError("公式语法错误")
                    env = latex[cursor + 1 : close]
                    if not re.fullmatch(r"[A-Za-z]+\*?", env):
                        raise MathRenderError("公式语法错误")
                    if env not in allowed_envs:
                        raise MathRenderError("公式包含不支持的环境")
                    if name == "\\begin":
                        env_stack.append(env)
                        if len(env_stack) > _MAX_ENV_DEPTH:
                            raise MathRenderError("公式嵌套过深")
                    else:
                        if not env_stack or env_stack[-1] != env:
                            raise MathRenderError("公式语法错误")
                        env_stack.pop()
                    index = close + 1
                    continue
                if name in _DENIED_COMMANDS:
                    raise MathRenderError("公式包含不允许的命令")
                if name not in supported:
                    raise MathRenderError("公式包含不支持的 LaTeX 命令")
                index = end
                continue
            if nxt not in _ALLOWED_CONTROL_SYMBOLS:
                raise MathRenderError("公式包含不允许的命令")
            index += 2
            continue
        if char == "{":
            brace_depth += 1
            if brace_depth > _MAX_BRACE_DEPTH:
                raise MathRenderError("公式嵌套过深")
        elif char == "}":
            brace_depth -= 1
            if brace_depth < 0:
                raise MathRenderError("公式语法错误")
        elif char == "&":
            if not env_stack:
                raise MathRenderError("公式语法错误")
            cells += 1
            if cells > _MAX_TABLE_CELLS:
                raise MathRenderError("公式过大")
        index += 1

    if brace_depth != 0 or env_stack:
        raise MathRenderError("公式语法错误")


def _localname(tag: str) -> str:
    if isinstance(tag, str) and "}" in tag:
        return tag.rsplit("}", 1)[1]
    return str(tag)


def _check_text(value: str) -> None:
    if len(value) > _MAX_TEXT_CHARS:
        raise MathRenderError("公式过大")
    if "\\" in value:
        raise MathRenderError("公式包含不支持的 LaTeX 命令")
    for ch in value:
        if ch in "\t\r\n":
            continue
        category = unicodedata.category(ch)
        if category.startswith("C") or category in {"Zl", "Zp"}:
            raise MathRenderError("公式包含控制字符或不可见字符")


def _sanitize_element(element: ET.Element, depth: int, stats: list[int]) -> ET.Element:
    if not isinstance(element.tag, str):
        raise MathRenderError("公式包含不支持的 MathML 结构")
    tag = _localname(element.tag)
    if tag not in _BODY_TAGS:
        raise MathRenderError("公式包含不支持的 MathML 结构")
    if depth > _MAX_XML_DEPTH:
        raise MathRenderError("公式嵌套过深")
    stats[0] += 1
    if stats[0] > _MAX_XML_NODES:
        raise MathRenderError("公式过大")

    children = list(element)
    expected = _ARITY.get(tag)
    if expected is not None and len(children) != expected:
        raise MathRenderError("公式语法不完整")
    if tag in _LEAF_TAGS and children:
        raise MathRenderError("公式包含不支持的 MathML 结构")
    if tag == "msqrt" and not children:
        raise MathRenderError("公式语法不完整")
    if tag == "mtable":
        if not children or any(_localname(child.tag) != "mtr" for child in children):
            raise MathRenderError("公式包含不支持的 MathML 结构")
    if tag == "mtr":
        if not children or any(_localname(child.tag) != "mtd" for child in children):
            raise MathRenderError("公式包含不支持的 MathML 结构")

    result = ET.Element(tag)
    for key, value in element.attrib.items():
        name = _localname(key)
        if name not in _ALLOWED_ATTRS:
            raise MathRenderError("公式包含不支持的 MathML 属性")
        if not isinstance(value, str) or not _ATTR_VALUE_RE.fullmatch(value):
            raise MathRenderError("公式包含不支持的 MathML 属性")
        if _ATTR_VALUE_BAD_RE.search(value):
            raise MathRenderError("公式包含不支持的 MathML 属性")
        result.set(name, value)

    if element.text:
        _check_text(element.text)
        result.text = element.text
    if element.tail and element.tail.strip():
        raise MathRenderError("公式包含不支持的 MathML 结构")

    for child in children:
        result.append(_sanitize_element(child, depth + 1, stats))
    return result


def _convert_to_body(latex: str, inline: bool) -> ET.Element:
    try:
        from ziamath.tex import tex2mml

        xml = tex2mml(latex, inline=inline)
    except MathRenderError:
        raise
    except Exception:
        # 上游库的异常文本可能包含输入片段，统一替换为固定中文消息。
        raise MathRenderError("公式无法解析或渲染") from None

    try:
        root = ET.fromstring(xml)
    except Exception:
        raise MathRenderError("公式语法错误") from None
    if _localname(root.tag) != "math":
        raise MathRenderError("公式生成失败")
    allowed_root_attrs = {"display"}
    if any(_localname(key) not in allowed_root_attrs for key in root.attrib):
        raise MathRenderError("公式包含不支持的 MathML 属性")

    display = "inline" if inline else "block"
    body = ET.Element("math", {"display": display})
    stats = [0]
    for child in list(root):
        body.append(_sanitize_element(child, 1, stats))
    if not any((el.text or "").strip() for el in body.iter()):
        raise MathRenderError("公式内容为空")
    return body


def _check_font_coverage(body: ET.Element) -> None:
    """拒绝默认数学字体没有字形的字符，避免静默渲染成缺字方框。"""
    try:
        from ziamath import zmath

        font = zmath.loadedfonts["default"]
        glyphid = font.cmap.glyphid
    except Exception:
        return
    for element in body.iter():
        text = element.text or ""
        for char in text:
            if char.isspace():
                continue
            try:
                if glyphid(char) == 0:
                    raise MathRenderError("公式包含字体不支持的字符")
            except MathRenderError:
                raise
            except Exception:
                return


def _build_mathml(latex: str, inline: bool, body: ET.Element) -> str:
    root = ET.Element("math", {"xmlns": _MATHML_NS, "display": "inline" if inline else "block"})
    semantics = ET.SubElement(root, "semantics")
    for child in list(body):
        semantics.append(copy.deepcopy(child))
    annotation = ET.SubElement(semantics, "annotation", {"encoding": "application/x-tex"})
    annotation.text = latex
    try:
        xml = ET.tostring(root, encoding="unicode")
    except Exception:
        raise MathRenderError("公式生成失败") from None
    if not xml or len(xml) > _MAX_MATHML_CHARS:
        raise MathRenderError("公式过大")
    try:
        parsed = ET.fromstring(xml)
    except Exception:
        raise MathRenderError("公式生成失败") from None
    if parsed.tag != f"{{{_MATHML_NS}}}math" or parsed.get("display") != root.get("display"):
        raise MathRenderError("公式生成失败")
    return xml


def _render_png(body: ET.Element) -> bytes:
    try:
        from ziamath import Math, config
    except Exception:
        raise MathRenderError("缺少公式渲染依赖") from None
    # ziamath 默认输出 SVG2（<use href=...>），MuPDF/fitz 只支持 SVG1.1 的
    # xlink:href；同时保护全局配置，避免并发渲染互相影响。
    with _RENDER_LOCK:
        previous_svg2 = config.svg2
        try:
            config.svg2 = False
            svg = Math(copy.deepcopy(body), size=_RENDER_SIZE, margin=_RENDER_MARGIN).svg()
        except MathRenderError:
            raise
        except Exception:
            raise MathRenderError("公式渲染失败") from None
        finally:
            config.svg2 = previous_svg2
    if not isinstance(svg, str) or not svg or len(svg) > 4_000_000:
        raise MathRenderError("公式渲染失败")

    try:
        import fitz
    except Exception:
        raise MathRenderError("缺少 PDF 渲染依赖") from None
    try:
        doc = fitz.open(stream=svg.encode("utf-8"), filetype="svg")
    except Exception:
        raise MathRenderError("公式渲染失败") from None
    try:
        if doc.page_count != 1:
            raise MathRenderError("公式渲染失败")
        page = doc[0]
        rect = page.rect
        width = float(rect.width)
        height = float(rect.height)
        if not (math.isfinite(width) and math.isfinite(height)) or width <= 0 or height <= 0:
            raise MathRenderError("公式渲染失败")
        scaled_w = math.ceil(width * _RENDER_SCALE)
        scaled_h = math.ceil(height * _RENDER_SCALE)
        if (
            scaled_w <= 0
            or scaled_h <= 0
            or scaled_w > _MAX_PNG_SIDE
            or scaled_h > _MAX_PNG_SIDE
            or scaled_w * scaled_h > _MAX_PNG_PIXELS
        ):
            raise MathRenderError("公式渲染结果过大")
        try:
            pixmap = page.get_pixmap(
                matrix=fitz.Matrix(_RENDER_SCALE, _RENDER_SCALE),
                alpha=False,
                colorspace=fitz.csRGB,
            )
        except Exception:
            raise MathRenderError("公式渲染失败") from None
    finally:
        doc.close()

    if (
        pixmap.width <= 0
        or pixmap.height <= 0
        or pixmap.width > _MAX_PNG_SIDE
        or pixmap.height > _MAX_PNG_SIDE
        or pixmap.width * pixmap.height > _MAX_PNG_PIXELS
    ):
        raise MathRenderError("公式渲染结果过大")
    try:
        from PIL import Image

        with Image.open(io.BytesIO(pixmap.tobytes("png"))) as image:
            image.load()
            gray = image.convert("L")
            # 白底黑字：统一转灰度再写回 RGB，防止上游返回带色或带透明背景的图。
            if gray.getextrema()[0] > 200:
                raise MathRenderError("公式渲染结果为空")
            rgb = Image.merge("RGB", (gray, gray, gray))
            output = io.BytesIO()
            rgb.save(output, format="PNG")
            data = output.getvalue()
    except MathRenderError:
        raise
    except Exception:
        raise MathRenderError("公式渲染失败") from None
    if not data or len(data) > _MAX_IMAGE_BYTES:
        raise MathRenderError("公式渲染失败")
    return data


def render_latex(latex: str, *, inline: bool = False) -> tuple[str, bytes]:
    """把受控 LaTeX 公式渲染为 Presentation MathML 字符串和白底黑字 PNG。"""
    _validate_latex(latex)
    body = _convert_to_body(latex, inline)
    _check_font_coverage(body)
    mathml = _build_mathml(latex, inline, body)
    png = _render_png(body)
    return mathml, png


def _decode_gray(data: bytes, label: str) -> Any:
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise MathRenderError(f"{label}必须是 PNG 字节")
    raw = bytes(data)
    if not raw:
        raise MathRenderError(f"{label}为空")
    if len(raw) > _MAX_IMAGE_BYTES:
        raise MathRenderError(f"{label}过大")
    try:
        import numpy as np
        from PIL import Image
    except Exception:
        raise MathRenderError("缺少图像处理依赖") from None
    try:
        with Image.open(io.BytesIO(raw)) as image:
            width, height = image.size
            if (
                width <= 0
                or height <= 0
                or width > _MAX_IMAGE_SIDE
                or height > _MAX_IMAGE_SIDE
                or width * height > _MAX_IMAGE_PIXELS
            ):
                raise MathRenderError(f"{label}尺寸过大")
            image.load()
            if image.mode in {"RGBA", "LA", "PA"} or "transparency" in image.info:
                rgba = image.convert("RGBA")
                background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                gray = Image.alpha_composite(background, rgba).convert("L")
            else:
                gray = image.convert("L")
            return np.asarray(gray, dtype=np.uint8).copy()
    except MathRenderError:
        raise
    except Exception:
        raise MathRenderError(f"{label}不是有效的图像") from None


def _prepare_ink(gray: Any) -> tuple[Any, Any, dict[str, Any]] | None:
    import numpy as np

    arr = gray.astype(np.float32)
    background = float(np.percentile(arr, 95))
    if background < 128.0:
        return None
    strength = np.clip((background - arr) / max(background - 15.0, 1.0), 0.0, 1.0)
    mask = strength >= _INK_THRESHOLD
    ink_pixels = int(mask.sum())
    if ink_pixels < 6:
        return None
    ys, xs = np.where(mask)
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    info = {
        "bbox": [x0, y0, x1, y1],
        "width": x1 - x0,
        "height": y1 - y0,
        "aspect": (x1 - x0) / max(1.0, float(y1 - y0)),
        "ink_pixels": ink_pixels,
    }
    return strength[y0:y1, x0:x1], mask[y0:y1, x0:x1], info


def _normalize(strength: Any, mask: Any) -> tuple[Any, Any]:
    import cv2
    import numpy as np

    height, width = mask.shape
    scale = min(_NORM_CONTENT / float(height), _NORM_CONTENT / float(width))
    new_w = max(1, int(round(width * scale)))
    new_h = max(1, int(round(height * scale)))
    interpolation = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
    resized = cv2.resize(strength.astype(np.float32), (new_w, new_h), interpolation=interpolation)
    resized = np.clip(resized, 0.0, 1.0)
    resized_mask = resized >= _INK_THRESHOLD
    canvas_strength = np.zeros((_NORM_CANVAS, _NORM_CANVAS), dtype=np.float32)
    canvas_mask = np.zeros((_NORM_CANVAS, _NORM_CANVAS), dtype=bool)
    top = (_NORM_CANVAS - new_h) // 2
    left = (_NORM_CANVAS - new_w) // 2
    canvas_strength[top : top + new_h, left : left + new_w] = resized
    canvas_mask[top : top + new_h, left : left + new_w] = resized_mask
    return canvas_strength, canvas_mask


def _shift(array: Any, dy: int, dx: int) -> Any:
    import numpy as np

    result = np.zeros_like(array)
    height, width = array.shape[:2]
    ys = max(0, -dy)
    ye = min(height, height - dy)
    xs = max(0, -dx)
    xe = min(width, width - dx)
    if ys < ye and xs < xe:
        result[ys + dy : ye + dy, xs + dx : xe + dx] = array[ys:ye, xs:xe]
    return result


def _tolerant_f1(a: Any, b: Any, a_dilated: Any, b_dilated: Any) -> float:
    a_total = int(a.sum())
    b_total = int(b.sum())
    if a_total == 0 or b_total == 0:
        return 0.0
    precision = float((a & b_dilated).sum()) / a_total
    recall = float((b & a_dilated).sum()) / b_total
    if precision + recall <= 0.0:
        return 0.0
    return 2.0 * precision * recall / (precision + recall)


def _metrics(source_strength: Any, source_mask: Any, rendered_strength: Any, rendered_mask: Any) -> dict[str, Any]:
    import cv2
    import numpy as np

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (_DILATE_KERNEL, _DILATE_KERNEL))
    source_dilated = cv2.dilate(source_mask.astype(np.uint8), kernel).astype(bool)
    rendered_dilated = cv2.dilate(rendered_mask.astype(np.uint8), kernel).astype(bool)

    shifts = sorted(
        ((dy, dx) for dy in range(-_SHIFT, _SHIFT + 1) for dx in range(-_SHIFT, _SHIFT + 1)),
        key=lambda item: (abs(item[0]) + abs(item[1]), item),
    )
    best = (-1.0, 0.0, 0, 0)
    for dy, dx in shifts:
        shifted_mask = _shift(rendered_mask, dy, dx) if (dx or dy) else rendered_mask
        shifted_dilated = _shift(rendered_dilated, dy, dx) if (dx or dy) else rendered_dilated
        tolerant_score = _tolerant_f1(
            source_mask, shifted_mask, source_dilated, shifted_dilated
        )
        raw_score = (
            2.0 * float((source_mask & shifted_mask).sum())
            / (int(source_mask.sum()) + int(shifted_mask.sum()))
            if int(source_mask.sum()) + int(shifted_mask.sum())
            else 0.0
        )
        # 同时兼顾严格重叠，避免用 2px 容差掩盖一像素错位或局部异常。
        score = tolerant_score + 0.25 * raw_score
        if score > best[0] + 1e-9:
            best = (score, tolerant_score, dy, dx)
    _, tolerant, dy, dx = best
    if dx or dy:
        rendered_mask = _shift(rendered_mask, dy, dx)
        rendered_strength = _shift(rendered_strength, dy, dx)
        rendered_dilated = _shift(rendered_dilated, dy, dx)

    source_total = int(source_mask.sum())
    rendered_total = int(rendered_mask.sum())
    raw_dice = (
        2.0 * float((source_mask & rendered_mask).sum()) / (source_total + rendered_total)
        if source_total + rendered_total
        else 0.0
    )

    dist_to_source = cv2.distanceTransform((~source_mask).astype(np.uint8), cv2.DIST_L2, 3)
    dist_to_rendered = cv2.distanceTransform((~rendered_mask).astype(np.uint8), cv2.DIST_L2, 3)
    mean_sr = float(dist_to_rendered[source_mask].mean()) if source_total else 0.0
    mean_rs = float(dist_to_source[rendered_mask].mean()) if rendered_total else 0.0
    chamfer_distance = 0.5 * (mean_sr + mean_rs)
    chamfer = float(math.exp(-chamfer_distance / 5.0))
    far_source = float((dist_to_rendered[source_mask] > 1.5).mean()) if source_total else 0.0
    far_rendered = float((dist_to_source[rendered_mask] > 1.5).mean()) if rendered_total else 0.0
    far_1_5 = max(far_source, far_rendered)

    residual = (source_mask ^ rendered_mask).astype(np.uint8)
    residual_blob = 0.0
    try:
        opened = cv2.morphologyEx(residual, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        count, _, blob_stats, _ = cv2.connectedComponentsWithStats(opened, connectivity=8)
        if count > 1:
            residual_blob = float(blob_stats[1:, cv2.CC_STAT_AREA].max()) / max(
                1, source_total + rendered_total
            )
    except Exception:
        residual_blob = 0.0

    blurred_source = cv2.GaussianBlur(source_strength, (5, 5), 1.2)
    blurred_rendered = cv2.GaussianBlur(rendered_strength, (5, 5), 1.2)
    x = blurred_source.ravel() - float(blurred_source.mean())
    y = blurred_rendered.ravel() - float(blurred_rendered.mean())
    denominator = float(np.sqrt(float((x * x).sum()) * float((y * y).sum())))
    ncc = float((x * y).sum() / denominator) if denominator > 1e-12 else 0.0
    ncc = max(0.0, min(1.0, ncc))

    def cosine(u: Any, v: Any) -> float:
        denom = float(np.linalg.norm(u) * np.linalg.norm(v))
        if denom <= 1e-12:
            return 0.0
        return max(0.0, min(1.0, float(np.dot(u, v) / denom)))

    columns = 0.5 * (
        cosine(source_mask.sum(axis=0).astype(np.float64), rendered_mask.sum(axis=0).astype(np.float64))
    )
    rows = 0.5 * (
        cosine(source_mask.sum(axis=1).astype(np.float64), rendered_mask.sum(axis=1).astype(np.float64))
    )
    projection = columns + rows

    patch_size = 20
    patch_scores: list[float] = []
    for top in range(0, _NORM_CANVAS, patch_size):
        for left in range(0, _NORM_CANVAS, patch_size):
            a = source_mask[top : top + patch_size, left : left + patch_size]
            b = rendered_mask[top : top + patch_size, left : left + patch_size]
            if int(a.sum()) + int(b.sum()) < 4:
                continue
            a_d = source_dilated[top : top + patch_size, left : left + patch_size]
            b_d = rendered_dilated[top : top + patch_size, left : left + patch_size]
            patch_scores.append(_tolerant_f1(a, b, a_d, b_d))
    patch_min = min(patch_scores) if patch_scores else 0.0
    patch_p20 = float(np.percentile(patch_scores, 20)) if patch_scores else 0.0

    ink_ratio = (
        min(source_total, rendered_total) / max(source_total, rendered_total)
        if max(source_total, rendered_total)
        else 0.0
    )

    return {
        "dice": float(raw_dice),
        "tolerant_dice": float(tolerant),
        "chamfer": float(chamfer),
        "chamfer_distance": float(chamfer_distance),
        "far_1_5": float(far_1_5),
        "residual_blob": float(residual_blob),
        "ncc": float(ncc),
        "projection": float(projection),
        "patch_min": float(patch_min),
        "patch_p20": float(patch_p20),
        "ink_ratio": float(ink_ratio),
        "shift": [int(dy), int(dx)],
    }


def _degree(score: float) -> float:
    return round(max(0.0, min(1.0, float(score))), 6)


def compare_render(source_png: bytes, rendered_png: bytes) -> dict[str, Any]:
    """比较原图与渲染图，返回 ``score``、``passed`` 和 ``metrics``。

    两图都会先裁去白边，再按最长边等比归一化到同一画布，随后比较实际
    笔画与结构。任一图为空白、背景过暗或没有足够笔画时直接判为不通过。
    """
    source_gray = _decode_gray(source_png, "原图")
    rendered_gray = _decode_gray(rendered_png, "渲染图")
    source_prepared = _prepare_ink(source_gray)
    rendered_prepared = _prepare_ink(rendered_gray)
    blank_source = source_prepared is None
    blank_rendered = rendered_prepared is None
    if blank_source or blank_rendered:
        metrics: dict[str, Any] = {
            "blank_source": blank_source,
            "blank_rendered": blank_rendered,
        }
        if not blank_source:
            metrics["source_bbox"] = source_prepared[2]["bbox"]
        if not blank_rendered:
            metrics["rendered_bbox"] = rendered_prepared[2]["bbox"]
        return {"score": 0.0, "passed": False, "metrics": metrics}

    source_strength, source_mask, source_info = source_prepared
    rendered_strength, rendered_mask, rendered_info = rendered_prepared
    source_aspect = float(source_info["aspect"])
    rendered_aspect = float(rendered_info["aspect"])
    aspect_similarity = min(source_aspect / rendered_aspect, rendered_aspect / source_aspect)

    source_norm_strength, source_norm_mask = _normalize(source_strength, source_mask)
    rendered_norm_strength, rendered_norm_mask = _normalize(rendered_strength, rendered_mask)
    metrics = _metrics(
        source_norm_strength,
        source_norm_mask,
        rendered_norm_strength,
        rendered_norm_mask,
    )
    metrics["aspect_similarity"] = float(aspect_similarity)
    metrics["source_bbox"] = source_info["bbox"]
    metrics["rendered_bbox"] = rendered_info["bbox"]
    metrics["source_size"] = [source_info["width"], source_info["height"]]
    metrics["rendered_size"] = [rendered_info["width"], rendered_info["height"]]

    base_score = (
        0.32 * metrics["tolerant_dice"]
        + 0.22 * metrics["ncc"]
        + 0.20 * metrics["chamfer"]
        + 0.16 * metrics["projection"]
        + 0.10 * aspect_similarity
    )
    raw_dice = metrics["dice"]
    local_ok = True
    if raw_dice >= _LOCAL_RAW_MIN:
        blob_anomaly = metrics["residual_blob"] > _LOCAL_BLOB_MAX
        far_limit = _LOCAL_FAR_STRICT if raw_dice >= _LOCAL_RAW_STRICT else _LOCAL_FAR_LOOSE
        far_anomaly = metrics["far_1_5"] > far_limit
        local_ok = not (blob_anomaly or far_anomaly)
    metrics["local_ok"] = local_ok
    if not local_ok:
        metrics["local_anomaly"] = True
    else:
        metrics["local_anomaly"] = False
    score = base_score
    passed = bool(
        score >= _SCORE_PASS
        and metrics["tolerant_dice"] >= _DICE_PASS
        and metrics["ncc"] >= _NCC_PASS
        and metrics["chamfer"] >= _CHAMFER_PASS
        and metrics["projection"] >= _PROJECTION_PASS
        and aspect_similarity >= _ASPECT_PASS
        and metrics["patch_p20"] >= _PATCH_PASS
        and metrics["ink_ratio"] >= _INK_RATIO_PASS
        and local_ok
    )
    metrics["score"] = _degree(score)
    metrics["passed"] = passed
    return {"score": _degree(score), "passed": passed, "metrics": metrics}
